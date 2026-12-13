"""Local web jobs. Query construction, paging, conversion and file filtering use the CLI libraries."""

import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from copy import deepcopy
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import ElasticExporterCLI as cli
import ElasticExporterSettings as config
import FilterExport
from WebFiles import (
    InputError,
    concrete_indices,
    filename,
    finish_export,
    index_name,
    inside,
    lines,
    number_of,
    output_lock,
    save_upload,
    short,
)
from WebQuery import apply_advanced, apply_exclusive_end, apply_expression


class Jobs:
    def __init__(self, settings):
        self.settings = settings
        self.root = Path(settings["backup_folder"]).resolve()
        self.lock = threading.RLock()
        self.active = threading.Lock()
        self.previews = {}
        self.jobs = {}
        self.files = {}
        # Credentials live in this process only: never written to disk, dropped on disconnect/restart.
        self.session = None
        if settings.get("es") is not None:
            self._remember(
                settings["es"],
                os.getenv("ELASTICSEARCH_URL", ""),
                os.getenv("ELASTICSEARCH_USERNAME") or "",
                "injected",
            )

    def _remember(self, client, url, username, source, info=None):
        cluster = (info or {}).get("cluster_name", "")
        version = ((info or {}).get("version") or {}).get("number", "")
        self.session = dict(
            client=client,
            url=url,
            username=username,
            cluster=cluster,
            version=version,
            source=source,
        )

    def es(self):
        with self.lock:
            if self.session is None:
                self._connect_env()
            if self.session is None:
                raise InputError("Connect to Elasticsearch first.")
            return self.session["client"]

    def _connect_env(self):
        """A populated .env still works with no form: the CLI and browser share one settings file.
        No network call here, so startup stays instant and an unreachable cluster is not a crash."""
        if not os.getenv("ELASTICSEARCH_URL"):
            return
        try:
            client = config.create_client()
        except Exception:
            return  # Unreachable or rejected .env must not crash startup; the form is the fallback.
        self._remember(
            client,
            os.getenv("ELASTICSEARCH_URL", ""),
            os.getenv("ELASTICSEARCH_USERNAME") or "",
            ".env",
        )

    def session_state(self):
        with self.lock:
            if self.session is None:
                self._connect_env()  # .env is read once, on first look; no network until it is used.
            if self.session is None:
                return {
                    "connected": False,
                    "env_url": os.getenv("ELASTICSEARCH_URL") or "",
                }
            return {
                "connected": True,
                "url": self.session["url"],
                "username": self.session["username"],
                "cluster": self.session["cluster"],
                "version": self.session["version"],
                "source": self.session["source"],
            }

    def connect(self, data):
        url = short(data.get("url"), 500).rstrip("/")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or "@" in parsed.netloc
        ):
            raise InputError(
                "Enter a bare URL like https://host:9200, without a path or trailing query."
            )
        username = short(data.get("username") or "", 200) or None
        password = data.get("password") or ""
        if not isinstance(password, str) or len(password) > 500 or "\x00" in password:
            raise InputError("Invalid password.")
        if bool(username) != bool(password):
            raise InputError("Fill both username and password, or leave both empty.")
        with self.lock:
            if (
                self.active.locked()
                or self.session is not None
                and any(j["state"] == "running" for j in self.jobs.values())
            ):
                raise InputError(
                    "An export is running. Wait for it to finish before switching cluster."
                )
            client = None
            try:
                client = config.make_client(url, username, password)
                info = client.info()
                version = info.get("version") if hasattr(info, "get") else None
                if not isinstance(version, dict) or not version.get("number"):
                    raise InputError(
                        "%s did not answer as Elasticsearch." % parsed.hostname
                    )
            except Exception as exc:
                if client is not None:
                    closer = getattr(client, "close", None)
                    if callable(closer):
                        closer()
                if isinstance(exc, InputError):
                    detail = str(exc)
                elif isinstance(exc, OSError):
                    # The request is made by this server, not the browser: the cluster must be reachable here.
                    detail = (
                        "unreachable from this machine (%s) — start the exporter on a host that can reach it"
                        % (exc.strerror or type(exc).__name__)
                    )
                else:
                    detail = (str(exc).splitlines() or [""])[0][:200] or type(
                        exc
                    ).__name__
                raise InputError(
                    "Cannot use %s: %s" % (parsed.hostname, detail)
                ) from exc
            self.previews.clear()  # Counts belong to the previous cluster; never reuse them.
            self._remember(
                client,
                url,
                username or "",
                "form",
                {"cluster_name": info.get("cluster_name", ""), "version": version},
            )
            return self.session_state()

    def disconnect(self):
        with self.lock:
            if self.session is not None and self.session["source"] == "form":
                closer = getattr(self.session["client"], "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception as exc:
                        logging.warning(
                            "Elasticsearch client close failed (%s).",
                            type(exc).__name__,
                        )
            self.session = None
            self.previews.clear()
            return {"connected": False}

    def defaults(self):
        keys = (
            "index_name output_name output_format timestamp local_utc_offset export_utc_offset "
            "page_size page_delay request_timeout pit_keepalive resume TimeSeries"
        )
        return {k: self.settings[k] for k in keys.split()}

    def preview(self, data):
        index = index_name(data.get("index"))
        slug = (
            re.sub(
                r"[^\w.-]", "-", index.replace("*", "all").replace("?", "one")
            ).strip(". ")[:90]
            or "index"
        )
        name = filename(data.get("name") or self.settings.get("output_name") or slug)
        if name.lower() == "all":
            name = "all-documents"  # all.checksums is the aggregate manifest, not a group file.
        folder = filename(data["folder"]) if data.get("folder") else "exports"
        fmt = data.get("format") or self.settings["output_format"]
        if fmt not in ("csv", "json") or type(data.get("split", False)) is not bool:
            raise InputError("Invalid format or index mode.")
        s: dict[str, Any] = dict(
            self.settings,
            es=self.es(),
            index_name=index,
            query_filter={"bool": {"filter": [{"match_all": {}}]}},
            output_name=name,
            FileNameOther=name,
            NoGroup=False,
            debug=False,
            **{"export-csv": fmt == "csv"},
        )

        start, end = (short(data.get(k, ""), 64) or None for k in ("start", "end"))
        opts = {
            "--filter": lines(data.get("include", [])),
            "--exclude-filter": lines(data.get("exclude", [])),
            "--filter-logic": short(data.get("logic", "and"), 8),
            "--start": start,
            "--end": end,
            "--fields": short(data["fields"], 8192)
            if data.get("fields") is not None
            else None,
        }
        try:
            apply_advanced(s, data.get("advanced", {}))
            apply_expression(s, short(data.get("query", ""), 8192), start, end)
            cli.apply_cli_query_options(s, opts, interactive=False)
            apply_exclusive_end(s, data.get("end_exclusive", False), start, end)
            cli.apply_cli_output_options(s, opts)
            exact = data.get("exact_source", False)
            if type(exact) is not bool:
                raise InputError("Invalid exact-source setting.")
            if exact:
                pairs = cli.parse_filter_specs(opts["--filter"])
                if len(pairs) != 1 or any(c in pairs[0][1] for c in "*?"):
                    raise InputError(
                        "Exact source checking requires one include filter without wildcards."
                    )
                s["output_filter_field"], s["output_filter_value"] = pairs[0]
        except (ValueError, OverflowError) as exc:
            raise InputError(str(exc)) from exc
        if data.get("split"):
            targets = concrete_indices(s["es"], index)
        else:
            targets = [index]
        if not targets:
            raise InputError("No matching index.")
        counts = {n: number_of(s["es"], n, s["query_filter"]) for n in targets}
        token = secrets.token_urlsafe(18)
        with self.lock:
            now = monotonic()
            self.previews = {k: v for k, v in self.previews.items() if v[0] > now}
            if len(self.previews) >= 32:
                self.previews.pop(next(iter(self.previews)))
            self.previews[token] = (now + 600, s, folder, counts)
        return dict(
            token=token,
            counts=counts,
            total=sum(counts.values()),
            query=s["query_filter"],
            warning=s.get("field_warning"),
            name=name,
        )

    def _job(self, label):
        ident = secrets.token_urlsafe(12)
        if len(self.jobs) >= 40:
            old = self.jobs.pop(next(iter(self.jobs)))
            for item in old["files"]:
                self.files.pop(item["id"], None)
        self.jobs[ident] = dict(
            id=ident, label=label, state="running", progress="", rows=[], files=[]
        )
        return ident

    def remember(self, ident, path, label):
        fid = secrets.token_urlsafe(15)
        self.files[fid] = path
        self.jobs[ident]["files"].append(dict(id=fid, name=path.name, label=label))

    def start(self, token):
        with self.lock:
            preview = self.previews.get(short(token, 80))
            if not preview or preview[0] < monotonic():
                raise InputError(
                    "Preview expired or already used. Count matches again."
                )
            if not self.active.acquire(False):
                raise InputError("Another job is running.")
            _, s, folder, counts = self.previews.pop(token)
            ident = self._job(s["output_name"])
            threading.Thread(
                target=self._export, args=(ident, s, folder, counts), daemon=True
            ).start()
            return ident

    def _export(self, ident, base, folder, counts):
        job = self.jobs[ident]
        try:
            for index, matched in counts.items():
                row = dict(index=index, matched=matched, exported=0, state="running")
                with self.lock:
                    job["rows"].append(row)
                    job["progress"] = "Checking " + index

                # Bind disk checkpoints to the exact query, cluster, projection and output semantics.
                with self.lock:
                    active = self.session or {}
                signature = [
                    active.get("url", ""),
                    active.get("username", ""),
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
                name = base["output_name"]
                directory = inside(self.root, "web", folder, name, fingerprint)
                directory.mkdir(parents=True, exist_ok=True)

                def progress(done, total, line):
                    with self.lock:
                        row["exported"] = done
                        job["progress"] = line

                s = dict(
                    base,
                    index_name=index,
                    fullpath=str(directory),
                    on_progress=progress,
                )
                with output_lock(directory):
                    exported, state, artifacts = finish_export(s, directory, matched)
                with self.lock:
                    row.update(exported=exported, state=state)
                    for artifact in artifacts:
                        self.remember(ident, artifact, index)
            with self.lock:
                job["state"] = (
                    "mismatch"
                    if any(r["state"] == "mismatch" for r in job["rows"])
                    else "complete"
                )
        except (Exception, SystemExit) as exc:
            with self.lock:
                job["state"] = "failed"
                if job["rows"] and job["rows"][-1]["state"] == "running":
                    job["rows"][-1]["state"] = "failed"
                job["progress"] = (
                    str(exc)
                    if isinstance(exc, InputError)
                    else "Export failed. Check cluster access and disk space; preview the same job to retry."
                )
        finally:
            self.active.release()

    def history(self):
        with self.lock:
            return deepcopy(list(reversed(self.jobs.values())))

    def artifact(self, ident):
        with self.lock:
            path = self.files.get(ident)
        if (
            not path
            or inside(self.root, *path.relative_to(self.root).parts) != path
            or not path.is_file()
            or path.stat().st_nlink != 1
        ):
            raise InputError("File not available.")
        return path

    def filter(self, stream, length, data, existing=None):
        field = short(data.get("field", "agent.name"), 255)
        values = FilterExport.patterns([short(data.get("values", ""), 4096)])
        if not field:
            raise InputError("Enter a field to filter.")
        source = self.artifact(existing) if existing else None
        suffix = (
            source.suffix
            if source
            else Path(short(data.get("file", ""), 255)).suffix.lower()
        )
        if suffix not in (".csv", ".ndjson", ".jsonl", ".json"):
            raise InputError("Choose a CSV or newline-delimited JSON file.")
        output_name = filename(data.get("name") or "filtered")
        if not self.active.acquire(False):
            raise InputError("Another job is running.")
        try:
            parent = inside(self.root, "web", "filtered-files")
            parent.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(dir=parent))
            output = folder / (output_name + suffix)
            # Temporary upload never replaces a source or becomes a downloadable artifact.
            with tempfile.TemporaryDirectory(dir=folder) as td:
                if source is None:
                    source = Path(td) / ("input" + suffix)
                    save_upload(source, stream, length)
                try:
                    scanned, kept = FilterExport.filter_file(
                        source, output, field, values
                    )
                except (ValueError, KeyError, AttributeError, TypeError) as exc:
                    raise InputError(
                        "Check file encoding, field name and record format."
                    ) from exc
            with self.lock:
                ident = self._job(output_name)
                self.jobs[ident].update(
                    state="complete", progress=f"Scanned {scanned:,} · kept {kept:,}"
                )
                self.remember(ident, output, "Filtered file")
            return ident
        finally:
            self.active.release()
