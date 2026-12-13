"""Local web jobs. Query construction, paging, conversion and file filtering use the CLI libraries."""

import errno
import json
import shutil
import logging
import os
import secrets
import threading
from copy import deepcopy
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import ElasticExporterSettings as config
from WebFiles import (
    InputError,
    export_directory,
    filter_output,
    finish_export,
    inside,
    number_of,
    output_lock,
    short,
)
from WebFiles import filename as filename
from WebFiles import index_name as index_name
from WebQuery import prepare_export
from WebStorage import RECOVERY, check_space, persist_root, validate_root


class PauseExport(Exception):
    pass


class Jobs:
    def __init__(self, settings):
        self.settings = settings
        self.root = Path(settings["backup_folder"]).resolve()
        self.sidecar = Path(settings.get("web_settings_path", Path(__file__).with_name("web-settings.json")))
        self.output_warning = ""
        try:
            with self.sidecar.open(encoding="utf-8") as file:
                value = json.load(file)["output_root"]
            self.root = validate_root(value)
            if str(self.root) != value:
                raise InputError("Saved output folder changed.")
        except FileNotFoundError:
            if os.path.lexists(self.sidecar):
                self.output_warning = "Saved output folder unavailable. Choose a writable output folder."
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            self.output_warning = "Cannot use saved output settings. Choose a writable output folder."
        self.lock = threading.RLock()
        self.active = threading.Lock()
        self.previews = {}
        self.jobs = {}
        self.pending = {}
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
            self._guard_session()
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

    def _guard_session(self):
        if self.active.locked() or self.pending:
            raise InputError("Finish running or paused jobs before changing cluster.")

    def disconnect(self):
        with self.lock:
            self._guard_session()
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

    def output_state(self):
        with self.lock:
            free, warning = None, self.output_warning
            if not warning:
                try:
                    if validate_root(str(self.root)) != self.root:
                        raise InputError("Output folder changed.")
                    free = shutil.disk_usage(self.root).free
                except (OSError, RuntimeError, ValueError):
                    warning = "Output folder unavailable. Choose a writable output folder."
            return dict(output_root=str(self.root), output_free_bytes=free,
                        output_warning=warning, output_ready=not warning)

    def require_output(self):
        state = self.output_state()
        if not state["output_ready"]:
            raise InputError(state["output_warning"])
        return state

    def set_root(self, value):
        with self.lock:
            if self.active.locked() or self.pending:
                raise InputError("Finish running or paused jobs before changing output folder.")
            try:
                root = validate_root(value)
                shutil.disk_usage(root)
                persist_root(self.sidecar, root)
            except (OSError, RuntimeError) as exc:
                raise InputError("Cannot access output folder or save output settings.") from exc
            self.root, self.output_warning = root, ""
            self.previews.clear()
            return self.output_state()

    def preview(self, data):
        with self.lock:
            state = self.require_output()
            s, folder, counts = prepare_export(self.settings, self.es(), data)
            s["web_root"] = self.root
            paths = [str(export_directory(self.root, folder, self.session, index, s, create=False)) for index in counts]
            token = secrets.token_urlsafe(18)
            now = monotonic()
            self.previews = {k: v for k, v in self.previews.items() if v[0] > now}
            if len(self.previews) >= 32:
                self.previews.pop(next(iter(self.previews)))
            self.previews[token] = (now + 600, s, folder, counts, paths)
        return dict(
            token=token,
            counts=counts,
            total=sum(counts.values()),
            query=s["query_filter"],
            warning=s.get("field_warning"),
            name=s["output_name"], output_paths=list(paths), output_root=state["output_root"],
            output_free_bytes=state["output_free_bytes"],
        )

    def _job(self, label):
        ident = secrets.token_urlsafe(12)
        if len(self.jobs) >= 40:
            old = self.jobs.pop(next(k for k in self.jobs if k not in self.pending))
            for item in old["files"]:
                self.files.pop(item["id"], None)
        self.jobs[ident] = dict(
            id=ident, label=label, state="running", progress="", rows=[], files=[], paths=[]
        )
        return ident

    def remember(self, ident, path, label):
        fid = secrets.token_urlsafe(15)
        self.files[fid] = (self.root, path)
        self.jobs[ident]["files"].append(dict(id=fid, name=path.name, label=label,
                                              size=path.stat().st_size, path=str(path)))

    def start(self, token):
        with self.lock:
            preview = self.previews.get(short(token, 80))
            if not preview or preview[0] < monotonic():
                raise InputError(
                    "Preview expired or already used. Count matches again."
                )
            self.require_output()
            _, s, folder, counts, paths = preview
            if self.session is None or s["es"] is not self.session["client"]:
                raise InputError("Cluster changed. Count matches again.")
            if self.pending or not self.active.acquire(False):
                raise InputError(
                    "Another export is running or paused. Resume it first."
                )
            self.previews.pop(token)
            ident = self._job(s["output_name"])
            supported = bool(s["TimeSeries"] and s.get("resume", True))
            self.jobs[ident].update(
                paths=list(paths), pause_supported=supported,
                pause_reason=""
                if supported
                else "Pause requires TimeSeries and resume checkpoints.",
            )
            self.pending[ident] = (s, folder, counts, threading.Event(), self.session)
            self._launch(ident)
            return ident

    def _launch(self, ident):
        try:
            threading.Thread(target=self._export, args=(ident,), daemon=True).start()
        except RuntimeError:
            self.pending.pop(ident)
            self.jobs[ident]["state"] = "failed"
            self.active.release()
            raise

    def control(self, ident, action):
        with self.lock:
            if (
                not isinstance(ident, str)
                or ident not in self.jobs
                or action not in ("pause", "resume")
            ):
                raise InputError("Unknown job or action.")
            job = self.jobs[ident]
            if ident not in self.pending or job["state"] not in (
                "running",
                "pausing",
                "paused",
            ):
                raise InputError("This job has finished.")
            if not job["pause_supported"]:
                raise InputError(job["pause_reason"])
            base, _, counts, event, session = self.pending[ident]
            if action == "pause" and job["state"] == "running":
                event.set()
                job["state"] = "pausing"
            elif action == "resume" and job["state"] == "pausing":
                raise InputError("Wait for the current page to finish.")
            elif action == "resume" and job["state"] == "paused":
                if not self.active.acquire(False):
                    raise InputError("Another job is running.")
                try:
                    if self.session is not session or any(
                        number_of(base["es"], n, base["query_filter"]) != c
                        for n, c in counts.items()
                    ):
                        raise InputError("Cluster or match count changed.")
                except BaseException as exc:
                    self.pending.pop(ident)
                    for row in job["rows"]:
                        if row["state"] == "paused":
                            row["state"] = "failed"
                    message = "Cannot revalidate cluster or match count changed. Partial files kept; count again."
                    job.update(state="failed", progress=message)
                    self.active.release()
                    if isinstance(exc, Exception):
                        raise InputError(message) from exc
                    raise
                event.clear()
                job["state"] = "running"
                self._launch(ident)
            return deepcopy(job)

    def _export(self, ident):
        base, folder, counts, event, active = self.pending[ident]

        def check_pause(delay=0):
            if event.wait(delay):
                raise PauseExport

        job = self.jobs[ident]
        try:
            for position, (index, matched) in enumerate(counts.items()):
                with self.lock:
                    rows = job["rows"]
                    if len(rows) <= position:
                        rows.append(
                            dict(
                                index=index,
                                matched=matched,
                                exported=0,
                                state="pending",
                            )
                        )
                    row = rows[position]
                    if row["state"] not in ("paused", "pending"):
                        continue
                    row["state"] = "running"
                    check_pause()
                    job["progress"] = "Checking " + index

                directory = export_directory(base["web_root"], folder, active, index, base)
                raw = directory / (base["FileNameOther"] + ".ndjson")
                estimate = None

                def progress(done, total, line):
                    nonlocal estimate
                    written = raw.stat().st_size if raw.exists() else 0
                    if estimate is None and done:
                        estimate = (written * matched + done - 1) // done
                    projected = max(estimate or 0, written)
                    check_space(directory, projected - written + (2 * projected if base["export-csv"] else 0))
                    if estimate is not None:
                        line += f" · NDJSON estimate: {estimate:,} bytes (not guaranteed)"
                    with self.lock:
                        row["exported"] = done
                        job["progress"] = line
                    # The existing engine calls progress only after writing its page/checkpoint.
                    checkpoint = directory / (
                        base["FileNameOther"] + ".ndjson.checkpoint"
                    )
                    if job["pause_supported"] and checkpoint.is_file():
                        check_pause(base["page_delay"] if done < total else 0)

                s = dict(
                    base,
                    index_name=index,
                    fullpath=str(directory),
                    on_progress=progress, before_conversion=check_space,
                    page_delay=0 if job["pause_supported"] else base["page_delay"],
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
        except PauseExport:
            with self.lock:
                job["rows"][-1]["state"] = "paused"
                job.update(state="paused", progress="Paused at a safe page boundary.")
                self.active.release()
            return
        except (Exception, SystemExit) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                exc = InputError(RECOVERY)
            with self.lock:
                job["state"] = "failed"
                if job["rows"] and job["rows"][-1]["state"] == "running":
                    job["rows"][-1]["state"] = "failed"
                job["progress"] = (
                    str(exc)
                    if isinstance(exc, InputError)
                    else "Export failed. Check cluster access and disk space; preview the same job to retry."
                )
        with self.lock:
            self.pending.pop(ident)
            self.active.release()

    def history(self):
        with self.lock:
            return deepcopy(list(reversed(self.jobs.values())))

    def artifact(self, ident):
        with self.lock:
            root, path = self.files.get(ident, (None, None))
        if (
            not path
            or inside(root, *path.relative_to(root).parts) != path
            or not path.is_file()
            or path.stat().st_nlink != 1
        ):
            raise InputError("File not available.")
        return path

    def filter(self, stream, length, data, existing=None):
        with self.lock:
            self.require_output()
            source = self.artifact(existing) if existing else None
            if not self.active.acquire(False):
                raise InputError("Another job is running.")
        try:
            output, scanned, kept = filter_output(
                self.root, source, stream, length, data
            )
            with self.lock:
                ident = self._job(output.stem)
                self.jobs[ident].update(
                    state="complete", paths=[str(output.parent)], progress=f"Scanned {scanned:,} · kept {kept:,}"
                )
                self.remember(ident, output, "Filtered file")
            return ident
        finally:
            self.active.release()
