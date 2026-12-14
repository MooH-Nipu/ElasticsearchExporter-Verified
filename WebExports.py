"""Local web jobs. Query construction, paging, conversion and file filtering use the CLI libraries."""

import errno
import os
import secrets
import threading
from copy import deepcopy
from time import monotonic
from urllib.parse import urlsplit

import ElasticExporterSettings as config
from WebFiles import (
    InputError,
    export_directory,
    filter_output,
    number_of,
    short,
)
from WebFiles import filename as filename
from WebFiles import index_name as index_name
from WebFiles import inside as inside
from WebFiles import output_lock as output_lock
from WebQuery import prepare_export
from WebStorage import (
    RECOVERY,
    check_space,
    checked_artifact,
    export_row,
    identity,
    load_root,
    page_monitor,
    recovery,
    select_root,
    storage_state,
)


class PauseExport(Exception):
    pass


class Jobs:
    def __init__(self, settings):
        self.settings = settings
        self.root, self.sidecar, self.output_warning = load_root(settings)
        self.lock = threading.RLock()
        self.active = threading.Lock()
        self.epoch = 0
        self.previews = {}
        self.jobs = {}
        self.pending = {}
        self.resumable = {}  # interrupted jobs, kept after their slot is released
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
        self._forget_recovery()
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
            try:
                client, info = config.checked_client(url, username, password)
            except ValueError as exc:
                raise InputError(str(exc)) from exc
            self.previews.clear()  # Counts belong to the previous cluster; never reuse them.
            self._remember(client, url, username or "", "form", info)
            return self.session_state()

    def _guard_session(self):
        if self.active.locked() or self.pending:
            raise InputError("Finish running or paused jobs before changing cluster.")

    def _forget_recovery(self):
        self.epoch += 1
        for ident in self.resumable:
            self.jobs[ident].update(
                can_resume=False,
                progress="Connection or output folder changed. Partial files kept; count the original query again to recover.",
            )
        self.resumable.clear()

    def disconnect(self):
        with self.lock:
            self._guard_session()
            if self.session is not None and self.session["source"] == "form":
                config.close_client(self.session["client"])
            self.session = None
            self._forget_recovery()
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
            return storage_state(self.root, self.output_warning)

    def require_output(self):
        state = self.output_state()
        if not state["output_ready"]:
            raise InputError(state["output_warning"])
        return state

    def set_root(self, value):
        with self.lock:
            if self.active.locked() or self.pending:
                raise InputError(
                    "Finish running or paused jobs before changing output folder."
                )
            root = select_root(value, self.sidecar)
            if root != self.root:
                self._forget_recovery()
            self.root, self.output_warning = root, ""
            self.previews.clear()
            return self.output_state()

    def preview(self, data):
        with self.lock:
            state = self.require_output()
            client = self.es()
            session, root, epoch = self.session, self.root, self.epoch
            settings = dict(self.settings)
        s, folder, counts = prepare_export(settings, client, data)
        s["web_root"] = root
        directories = {
            index: export_directory(folder, session, index, s) for index in counts
        }
        recovered = {index: recovery(path, s) for index, path in directories.items()}
        s["web_checkpoints"] = {
            index: stamp for index, (_, stamp) in recovered.items() if stamp is not None
        }
        paths = list(map(str, directories.values()))
        with self.lock:
            if self.session is not session or self.root != root or self.epoch != epoch:
                raise InputError(
                    "Cluster or output folder changed. Count matches again."
                )
            token = secrets.token_urlsafe(18)
            now = monotonic()
            self.previews = {k: v for k, v in self.previews.items() if v[0] > now}
            if len(self.previews) >= 32:
                self.previews.pop(next(iter(self.previews)))
            self.previews[token] = (now + 600, s, folder, counts, paths)
        return dict(
            token=token,
            recovery={index: status for index, (status, _) in recovered.items()},
            counts=counts,
            total=sum(counts.values()),
            query=s["query_filter"],
            warning=s.get("field_warning"),
            name=s["output_name"],
            output_paths=list(paths),
            output_root=state["output_root"],
            output_free_bytes=state["output_free_bytes"],
        )

    def _job(self, label):
        ident = secrets.token_urlsafe(12)
        if len(self.jobs) >= 40:
            old = self.jobs.pop(next(k for k in self.jobs if k not in self.pending))
            self.resumable.pop(old["id"], None)
            for item in old["files"]:
                self.files.pop(item["id"], None)
        self.jobs[ident] = dict(
            id=ident,
            label=label,
            state="running",
            progress="",
            rows=[],
            files=[],
            paths=[],
            can_resume=False,
        )
        return ident

    def remember(self, ident, path, label):
        fid = secrets.token_urlsafe(15)
        info = path.stat()
        self.files[fid] = (self.root, path, identity(info))
        self.jobs[ident]["files"].append(
            dict(id=fid, name=path.name, label=label, size=info.st_size, path=str(path))
        )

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
                paths=list(paths),
                pause_supported=supported,
                pause_reason=""
                if supported
                else "Pause requires TimeSeries and resume checkpoints.",
            )
            self.pending[ident] = (s, folder, counts, threading.Event(), self.session)
            self._launch(ident)
            return ident

    def _launch(self, ident, checkpoint=None):
        try:
            threading.Thread(
                target=self._export, args=(ident, checkpoint), daemon=True
            ).start()
        except RuntimeError:
            job = self.jobs[ident]
            context = self.pending.pop(ident)
            job["state"] = "failed"
            if checkpoint is not None:
                self.resumable[ident] = (context, checkpoint)
                job["can_resume"] = True
            self.active.release()
            raise

    def control(self, ident, action):
        if action == "resume":
            return self._resume(ident)
        with self.lock:
            if (
                not isinstance(ident, str)
                or ident not in self.jobs
                or action not in ("pause", "resume")
            ):
                raise InputError("Unknown job or action.")
            job = self.jobs[ident]
            pending_states = ("running", "pausing", "paused")
            if ident not in self.pending or job["state"] not in pending_states:
                raise InputError("This job has finished.")
            if not job["pause_supported"]:
                raise InputError(job["pause_reason"])
            event = self.pending[ident][3]
            if action == "pause" and job["state"] == "running":
                event.set()
                job["state"] = "pausing"
            elif action == "resume" and job["state"] == "pausing":
                raise InputError("Wait for the current page to finish.")
            return deepcopy(job)

    def _resume(self, ident):
        with self.lock:
            if not isinstance(ident, str) or ident not in self.jobs:
                raise InputError("Unknown job or action.")
            job = self.jobs[ident]
            if job["state"] != "paused" and not job["can_resume"]:
                raise InputError(
                    "Wait for the current page to finish."
                    if job["state"] == "pausing"
                    else "This job has finished."
                )
            interrupted = job["state"] == "failed"
            context, checkpoints = self.resumable.get(ident) or (
                self.pending[ident],
                {},
            )
            base, _, counts, event, session = context
            if (interrupted and self.pending) or not self.active.acquire(False):
                raise InputError("Another job is running or paused.")
            epoch = self.epoch
            retry = {
                r["index"]
                for r in job["rows"]
                if r["state"] == "paused"
                or r["state"] == "failed"
                and r["index"] in checkpoints
            }
        changed = False
        try:
            changed = any(
                number_of(base["es"], n, base["query_filter"]) != counts[n]
                for n in retry
            )
            with self.lock:
                changed = (
                    changed
                    or self.session is not session
                    or self.root != base["web_root"]
                    or self.epoch != epoch
                )
                if changed:
                    raise InputError("Cluster or match count changed.")
        except BaseException as exc:
            with self.lock:
                self.pending.pop(ident, None)
                for row in job["rows"]:
                    if row["state"] == "paused":
                        row["state"] = "failed"
                if checkpoints and not changed:
                    self.resumable[ident] = (context, checkpoints)
                    message = "Cannot recheck the match count. Partial files kept; restore the connection and click Resume export again."
                else:
                    self.resumable.pop(ident, None)
                    message = "Cannot revalidate cluster or match count changed. Partial files kept; count again."
                job.update(
                    state="failed",
                    can_resume=bool(checkpoints) and not changed,
                    progress=message,
                )
                self.active.release()
            if isinstance(exc, Exception):
                raise InputError(message) from exc
            raise
        with self.lock:
            self.resumable.pop(ident, None)
            event.clear()
            for row in job["rows"]:
                if row["index"] in retry:
                    row.update(state="pending", can_resume=False, error="")
            job.update(state="running", can_resume=False, progress="")
            self.pending[ident] = context
            self._launch(ident, checkpoints)
            return deepcopy(job)

    def _export(self, ident, checkpoint=None):
        base, folder, counts, event, active = self.pending[ident]

        checkpoints = dict(
            checkpoint if checkpoint is not None else base.get("web_checkpoints", {})
        )

        def keep(stamp):
            with self.lock:
                if stamp is not None:
                    checkpoints[index] = stamp
                else:
                    checkpoints.pop(index, None)
                saved = {
                    n: value for n, value in checkpoints.items() if value is not None
                }
                if saved:
                    self.resumable[ident] = (self.pending[ident], saved)
                else:
                    self.resumable.pop(ident, None)

        def check_pause(delay=0):
            if event.wait(delay):
                raise PauseExport

        job = self.jobs[ident]
        try:
            for position, (index, matched) in enumerate(counts.items()):
                with self.lock:
                    row = self._begin_row(job, position, (index, matched), check_pause)
                if row is None:
                    continue

                try:
                    directory = export_directory(folder, active, index, base)
                    publish = self._page_updates(job, row, check_pause)
                    settings = dict(
                        base,
                        index_name=index,
                        fullpath=str(directory),
                        on_progress=page_monitor(directory, base, matched, publish),
                        before_conversion=check_space,
                        page_delay=0 if job["pause_supported"] else base["page_delay"],
                    )
                    exported, state, artifacts = export_row(
                        settings, matched, checkpoints.get(index), keep
                    )
                except PauseExport:
                    raise
                except (Exception, SystemExit) as exc:
                    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                        exc = InputError(RECOVERY)
                    with self.lock:
                        message = (
                            str(exc)
                            if isinstance(exc, InputError)
                            else "Export interrupted. Check cluster access and disk space."
                        )
                        can_resume = checkpoints.get(index) is not None
                        if not can_resume:
                            message += " No usable checkpoint. Count and start again."
                        row.update(state="failed", error=message, can_resume=can_resume)
                    continue
                keep(None)
                with self.lock:
                    row.update(
                        exported=exported, state=state, can_resume=False, error=""
                    )
                    self._remember_artifacts(ident, index, artifacts)
            with self.lock:
                job["can_resume"] = ident in self.resumable
                job["progress"] = next(
                    (r["error"] for r in job["rows"] if r.get("error")), job["progress"]
                )
                job["state"] = (
                    "failed"
                    if any(r["state"] == "failed" for r in job["rows"])
                    else "mismatch"
                    if any(r["state"] == "mismatch" for r in job["rows"])
                    else "complete"
                )
        except PauseExport:
            with self.lock:
                keep(checkpoints.get(index))
                job["rows"][position]["state"] = "paused"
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
                job["can_resume"] = ident in self.resumable
                if job["can_resume"] and not isinstance(exc, InputError):
                    job["progress"] = (
                        "Export interrupted. Check the cluster connection and available disk space."
                    )

        with self.lock:
            self.pending.pop(ident)
            self.active.release()

    def _page_updates(self, job, row, check_pause):
        def publish(done, line, checkpoint, delay):
            with self.lock:
                row["exported"], job["progress"] = done, line
            if job["pause_supported"] and checkpoint.is_file():
                check_pause(delay)

        return publish

    def _remember_artifacts(self, ident, index, artifacts):
        for artifact in artifacts:
            self.remember(ident, artifact, index)

    @staticmethod
    def _begin_row(job, position, item, check_pause):
        index, matched = item
        rows = job["rows"]
        if len(rows) <= position:
            rows.append(dict(index=index, matched=matched, exported=0, state="pending"))
        row = rows[position]
        if row["state"] not in ("paused", "pending"):
            return None
        row["state"] = "running"
        check_pause()
        job["progress"] = "Checking " + index
        return row

    def history(self):
        with self.lock:
            return deepcopy(list(reversed(self.jobs.values())))

    def artifact(self, ident, opened=None):
        with self.lock:
            return checked_artifact(self.files.get(ident), opened)

    def filter(self, stream, length, data, existing=None):
        with self.lock:
            self.require_output()
            source = self.artifact(existing) if existing else None
            if not self.active.acquire(False):
                raise InputError("Another job is running.")
        try:
            output, scanned, kept = filter_output(
                self.root, source, (stream, length), data
            )
            with self.lock:
                ident = self._job(output.stem)
                self.jobs[ident].update(
                    state="complete",
                    paths=[str(output.parent)],
                    progress=f"Scanned {scanned:,} · kept {kept:,}",
                )
                self.remember(ident, output, "Filtered file")
            return ident
        finally:
            self.active.release()
