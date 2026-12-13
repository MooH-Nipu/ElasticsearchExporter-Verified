"""Validated file paths, writer locks and verified web export artifacts."""

import hashlib
import json
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from elasticsearch import NotFoundError

import ElasticExporter as engine
import FilterExport


class InputError(ValueError):
    pass


def filename(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[\w-][\w. -]{0,95}", value)
        or value.endswith((".", " "))
        or value.split(".")[0].upper()
        in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10)),
        }
    ):
        raise InputError(
            "Use a short file name without directory separators or reserved names."
        )
    return value


def inside(root, *parts):
    path = root.joinpath(*parts)
    if (
        root not in path.parents
        or path.resolve() != path
        or any(p in (".", "..") for p in parts)
    ):
        raise InputError("Output is not a regular path beneath the export folder.")
    return path


def count(es, index, query):
    answer = es.count(index=index, query=query)
    shards = answer.get("_shards", {})
    if shards.get("failed"):
        raise RuntimeError("Partial count")
    return int(answer["count"])


@contextmanager
def output_lock(directory):
    # SQLite releases the OS lock after crashes on Windows too; no stale lock file can block resume.
    if any(
        p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1
        for p in directory.iterdir()
    ):
        raise InputError("Unsafe entry in output folder.")
    with closing(sqlite3.connect(directory / ".writer.sqlite", timeout=0)) as guard:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise InputError("Output folder is busy or not writable.") from exc
        yield


def finish_export(settings, directory, matched):
    name = settings["FileNameOther"]
    raw = directory / (name + ".ndjson")
    output = directory / (name + ".csv") if settings["export-csv"] else raw
    check, manifest = directory / (name + ".checksums"), directory / "all.checksums"
    cached = manifest.is_file()
    if not cached:
        if (
            count(settings["es"], settings["index_name"], settings["query_filter"])
            != matched
        ):
            raise InputError("Match count changed. Count again before exporting.")
        # Convert only after export completes and its NDJSON checksum has been written.
        engine.ExportIndex(
            settings["es"], dict(settings, **{"export-csv": False}), "none"
        )
    if not check.is_file():
        raise InputError(
            "Export did not finish. Retry with the same options to resume."
        )
    try:
        meta = json.loads(check.read_text(encoding="utf-8"))
        if cached and json.loads(manifest.read_text(encoding="utf-8")) != meta:
            raise ValueError("manifest mismatch")
        saved = output if output.name in meta else raw
        record = meta[saved.name]
        exported = record["events"]
        if (
            cached
            and saved != output
            or type(exported) is not int
            or exported < 0
            or not saved.is_file()
            or (record["sha1"], record["size"]) != engine.CalcChecksum(str(saved))
        ):
            raise ValueError("invalid artifact")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise InputError(
            "Saved export failed its checksum check. Preserve it and choose a new output name."
        ) from exc
    if (
        cached
        and record.get("matched", exported) != matched
        or exported > matched
        or exported != matched
        and not settings.get("output_filter_field")
    ):
        return exported, "mismatch", []
    if not cached:
        if saved != output:
            if settings.get("before_conversion"):
                settings["before_conversion"](directory, 2 * raw.stat().st_size)
            fields = settings["export_fields"]
            if exported:
                engine.convertCSV(
                    str(raw), event_keys=fields if isinstance(fields, list) else None
                )
            else:
                output.write_text("", encoding="utf-8")
            digest, size = engine.CalcChecksum(str(output))
            record = {"sha1": digest, "size": size, "events": exported}
        record["matched"] = matched
        encoded = json.dumps({output.name: record})
        for target in (check, manifest):
            stage = target.with_suffix(".checksums.tmp")
            stage.write_text(encoded, encoding="utf-8")
            stage.replace(target)
        if output != raw and raw.is_file():
            raw.unlink()  # Both checksum files describe the finished CSV, not staging NDJSON.
    state = (
        "skipped"
        if cached
        else "source-filtered"
        if exported != matched
        else "verified"
    )
    return exported, state, [output, check, manifest]


def index_name(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[\w@.*?][\w@.*?+-]{0,252}", value)
        or value in (".", "..")
    ):
        raise InputError("Enter an index name or wildcard, not a path or URL.")
    return value


def short(value, limit=1024):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise InputError("Invalid text input.")
    return value.strip()


def lines(values):
    if not isinstance(values, list) or len(values) > 100:
        raise InputError("Use at most 100 filter lines.")
    return [short(v) for v in values]


def concrete_indices(es, index):
    try:
        return sorted(index_name(n) for n in es.indices.get(index=index).keys())
    except NotFoundError as exc:
        raise InputError("No index matches %s." % index) from exc


def number_of(es, index, query):
    try:
        return count(es, index, query)
    except NotFoundError as exc:
        raise InputError("No index matches %s." % index) from exc


def save_upload(path, stream, length):
    with path.open("xb") as file:
        while length:
            block = stream.read(min(length, 65536))
            if not block:
                raise InputError("Truncated upload.")
            file.write(block)
            length -= len(block)


def export_directory(root, folder, session, index, base, *, create=True):
    # Bind disk checkpoints to the exact query, cluster, projection and output semantics.
    signature = [
        session.get("url", ""),
        session.get("username", ""),
        index,
        base["query_filter"],
        base["export_fields"],
        base.get("output_filter_field"),
        base.get("output_filter_value"),
        base["timestamp"],
        base["export_utc_offset"],
        base["TimeSeries"],
        base["export-csv"],
    ]
    fingerprint = hashlib.sha256(
        json.dumps(signature, sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()[:20]
    directory = inside(root, "web", folder, base["output_name"], fingerprint)
    if create:
        if not root.is_dir():
            raise InputError("Output folder unavailable.")
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def filter_output(root, source, stream, length, data):
    field = short(data.get("field", "agent.name"), 255)
    values = FilterExport.patterns([short(data.get("values", ""), 4096)])
    if not field:
        raise InputError("Enter a field to filter.")
    suffix = (
        source.suffix
        if source
        else Path(short(data.get("file", ""), 255)).suffix.lower()
    )
    if suffix not in (".csv", ".ndjson", ".jsonl", ".json"):
        raise InputError("Choose a CSV or newline-delimited JSON file.")
    output_name = filename(data.get("name") or "filtered")
    parent = inside(root, "web", "filtered-files")
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=parent))
    output = folder / (output_name + suffix)
    # Temporary upload never replaces a source or becomes a downloadable artifact.
    with tempfile.TemporaryDirectory(dir=folder) as td:
        if source is None:
            source = Path(td) / ("input" + suffix)
            save_upload(source, stream, length)
        try:
            scanned, kept = FilterExport.filter_file(source, output, field, values)
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            raise InputError(
                "Check file encoding, field name and record format."
            ) from exc
    return output, scanned, kept
