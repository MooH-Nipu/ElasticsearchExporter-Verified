"""Local output selection and sampled disk headroom (no credentials)."""

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

from ExportArtifacts import LoadCheckpoint
from WebFiles import InputError, finish_export, inside, output_lock

RECOVERY = "Insufficient disk space. Partial files and any checkpoint kept; free space and recount the same query to retry."


def validate_root(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value:
        raise InputError("Invalid output folder.")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise InputError("Choose an absolute folder without parent traversal.")
    path = path.resolve(strict=True)
    if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
        raise InputError("Output folder is not a writable directory.")
    return path


def persist_root(sidecar, root):
    file = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=sidecar.parent, delete=False
    )
    stage = Path(file.name)
    try:
        with file:
            json.dump({"output_root": str(root)}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(stage, sidecar)
    finally:
        stage.unlink(missing_ok=True)


def load_root(settings):
    default = Path(settings["backup_folder"]).resolve()
    sidecar = Path(
        settings.get("web_settings_path", Path(__file__).with_name("web-settings.json"))
    )
    try:
        with sidecar.open(encoding="utf-8") as file:
            value = json.load(file)["output_root"]
        root = validate_root(value)
        if str(root) != value:
            raise InputError("Saved output folder changed.")
        return root, sidecar, ""
    except FileNotFoundError:
        if not os.path.lexists(sidecar):
            return default, sidecar, ""
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        pass
    return (
        default,
        sidecar,
        "Cannot use saved output settings. Choose a writable output folder.",
    )


def select_root(value, sidecar):
    try:
        root = validate_root(value)
        with tempfile.NamedTemporaryFile(dir=root) as probe:
            probe.write(b"x")
            probe.flush()
        shutil.disk_usage(root)
        persist_root(sidecar, root)
    except (OSError, RuntimeError) as exc:
        raise InputError(
            "Cannot access output folder or save output settings."
        ) from exc
    return root


def storage_state(root, warning):
    free = None
    if not warning:
        try:
            if validate_root(str(root)) != root:
                raise InputError("Output folder changed.")
            free = shutil.disk_usage(root).free
        except (OSError, RuntimeError, ValueError):
            warning = "Output folder unavailable. Choose a writable output folder."
    return dict(
        output_root=str(root),
        output_free_bytes=free,
        output_warning=warning,
        output_ready=not warning,
    )


def identity(info):
    # ponytail: stat validator assumes trusted local writers; use content-digest ETags for hostile filesystems.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def checkpoint_stamp(directory, name):
    """Identify the exact partial output and cursor without accepting a replacement."""
    raw = directory / (name + ".ndjson")
    cursor = raw.with_suffix(".ndjson.checkpoint")
    try:
        stats = [p.lstat() for p in (raw, cursor)]
        if any(not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 for s in stats):
            return None
        state = LoadCheckpoint(cursor)
        if (
            state
            and type(state["lines"]) is int
            and 0 <= state["lines"] <= stats[0].st_size
        ):
            with raw.open("rb") as file:
                for _ in range(state["lines"]):
                    if not file.readline().endswith(b"\n"):
                        return None
            return tuple(map(identity, stats))
    except (OSError, ValueError):
        pass
    return None


def recovery(directory, settings):
    """Check preview state from manifest metadata; hashing and resuming happen at write time."""
    name = settings["FileNameOther"]
    check = directory / (name + ".checksums")
    manifest = directory / "all.checksums"
    present = [p for p in (check, manifest) if p.exists()]
    if present:
        records = []
        for path in present:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return {
                    "state": "blocked",
                    "saved": 0,
                    "message": "Saved export failed validation. Preserve it and choose a new output name.",
                }, None
            try:
                with path.open(encoding="utf-8") as file:
                    value = json.load(file)
            except (OSError, ValueError):
                return {
                    "state": "blocked",
                    "saved": 0,
                    "message": "Saved export failed validation. Preserve it and choose a new output name.",
                }, None
            if not isinstance(value, dict) or len(value) != 1:
                return {
                    "state": "blocked",
                    "saved": 0,
                    "message": "Saved export failed validation. Preserve it and choose a new output name.",
                }, None
            artifact, record = next(iter(value.items()))
            if (
                artifact not in (name + ".ndjson", name + ".csv")
                or not isinstance(record, dict)
                or type(record.get("events")) is not int
                or record["events"] < 0
            ):
                return {
                    "state": "blocked",
                    "saved": 0,
                    "message": "Saved export failed validation. Preserve it and choose a new output name.",
                }, None
            records.append((artifact, record))
        if len({json.dumps(item, sort_keys=True) for item in records}) != 1:
            return {
                "state": "blocked",
                "saved": 0,
                "message": "Saved export failed validation. Preserve it and choose a new output name.",
            }, None
        artifact, record = records[0]
        try:
            info = (directory / artifact).lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or record.get("size") is None
                or record.get("sha1") is None
            ):
                raise ValueError("not a saved artifact")
        except (OSError, ValueError):
            return {
                "state": "blocked",
                "saved": 0,
                "message": "Saved export failed validation. Preserve it and choose a new output name.",
            }, None
        return {"state": "complete", "saved": record["events"]}, None
    stamp = checkpoint_stamp(directory, name)
    if stamp and settings["TimeSeries"] and settings.get("resume", True):
        saved = LoadCheckpoint(directory / (name + ".ndjson.checkpoint"))
        if saved and checkpoint_stamp(directory, name) == stamp:
            return {"state": "resume", "saved": saved["lines"]}, stamp
    if any(directory.glob(name + ".*")):
        return {
            "state": "blocked",
            "saved": 0,
            "message": "Partial output has no usable checkpoint. Preserve it and choose a new output name.",
        }, None
    return {"state": "fresh", "saved": 0}, None


def checked_artifact(record, opened=None):
    if record:
        root, path, expected = record
        try:
            info = path.stat()
            if (
                inside(root, *path.relative_to(root).parts) == path
                and path.is_file()
                and info.st_nlink == 1
                and identity(info) == expected
                and (
                    opened is None
                    or opened.st_nlink == 1
                    and identity(opened) == expected
                )
            ):
                return path
        except OSError as exc:
            raise InputError("File not available.") from exc
    raise InputError("File not available.")


def export_row(settings, matched, expected, on_checkpoint):
    """Verify the saved files and resume under the same writer lock."""
    directory = Path(settings["fullpath"])
    if not settings["web_root"].is_dir():
        raise InputError("Output folder unavailable.")
    directory.mkdir(parents=True, exist_ok=True)
    with output_lock(directory):
        name = settings["FileNameOther"]
        if expected is not None and checkpoint_stamp(directory, name) != expected:
            on_checkpoint(None)
            raise InputError(
                "Checkpoint or partial output changed. No files overwritten; inspect the saved files before starting again."
            )
        status, stamp = recovery(directory, settings)
        if status["state"] == "blocked" or expected is None and stamp is not None:
            raise InputError("Saved output changed. No files overwritten; count again.")
        try:
            return finish_export(settings, directory, matched)
        except (Exception, SystemExit):
            if settings["TimeSeries"] and settings.get("resume", True):
                on_checkpoint(checkpoint_stamp(directory, name))
            raise


def check_space(directory, remaining):
    if shutil.disk_usage(directory).free <= remaining:
        raise InputError(RECOVERY)


def page_monitor(directory, base, matched, on_page):
    raw = directory / (base["FileNameOther"] + ".ndjson")
    estimate = None

    def progress(done, total, line):
        nonlocal estimate
        written = raw.stat().st_size if raw.exists() else 0
        if estimate is None and done:
            estimate = (written * matched + done - 1) // done
        projected = max(estimate or 0, written)
        check_space(
            directory,
            projected - written + (2 * projected if base["export-csv"] else 0),
        )
        if estimate is not None:
            line += f" · NDJSON estimate: {estimate:,} bytes (not guaranteed)"
        on_page(
            done,
            line,
            raw.with_suffix(".ndjson.checkpoint"),
            base["page_delay"] if done < total else 0,
        )

    return progress
