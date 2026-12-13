"""Single-user ElasticExporter browser interface. Run: python ElasticExporterWeb.py"""

import argparse
import ipaddress
import json
import os
import re
import secrets
import socket
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

from elasticsearch import NotFoundError

import ElasticExporterCLI as cli
from ElasticExporterSettings import LoadSettings
from WebExports import InputError, Jobs, index_name

ASSETS = Path(__file__).with_name("web")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/transfer.js": ("transfer.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}


def lan_address():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(
                ("10.255.255.255", 1)
            )  # routing lookup only; no packet leaves
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


class LocalServer(ThreadingHTTPServer):
    def __init__(self, host, port, settings):
        self.jobs = Jobs(settings)
        self.nonce = secrets.token_urlsafe(32)
        self.shared = host not in ("127.0.0.1", "localhost", "::1")
        # ponytail: LAN mode is for testing from another desk, not a deployment. One trusted operator,
        # plain HTTP on the home network, key in the printed link. Real use stays on loopback.
        super().__init__((host, port), Handler)


class Handler(BaseHTTPRequestHandler):
    server: LocalServer

    def setup(self):
        super().setup()
        self.connection.settimeout(120)

    def log_message(self, format, *args):
        pass  # Paths and query strings can contain investigation details.

    def headers_for(
        self,
        status,
        length,
        mime,
        attachment=None,
        cookie=None,
        location=None,
        extra=None,
    ):
        self.send_response(status)
        for k, v in {
            "Content-Type": mime,
            "Content-Length": str(length),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
        }.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if location:
            self.send_header("Location", location)
        if attachment:
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''" + quote(attachment, safe=""),
            )
        self.end_headers()

    def reply(self, status, data, mime="application/json; charset=utf-8"):
        body = (
            data
            if isinstance(data, bytes)
            else json.dumps(data, ensure_ascii=True).encode()
        )
        self.headers_for(status, len(body), mime)
        if self.command != "HEAD":
            self.wfile.write(body)

    def host_ok(self, value, port):
        """Host header must name this machine by loopback, or by any private IP once LAN mode is on.
        A hostname is refused in LAN mode so a rebinding domain cannot reach the API."""
        name, _, given = value.rpartition(":")
        if given != str(port):
            return False
        if name == "localhost":
            return True
        try:
            address = ipaddress.ip_address(name)
        except ValueError:
            return False
        return address.is_loopback or (self.server.shared and address.is_private)

    def keyed(self):
        """LAN mode: the printed link carries the key once, the browser then holds it as a cookie."""
        if not self.server.shared:
            return True
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        given = jar["export_key"].value if "export_key" in jar else ""
        return secrets.compare_digest(given, self.server.nonce)

    @property
    def origin(self):
        return "http://" + self.headers.get("Host", "")

    def allowed(self, write=False):
        port = self.server.server_port
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or not self.host_ok(hosts[0], port):
            return False
        if not self.keyed():
            return False
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        if not write:
            return True
        return self.headers.get_all("Origin", []) == [
            self.origin
        ] and self.headers.get_all("X-Export-Token", []) == [self.server.nonce]

    def send_artifact(self, ident):
        jobs = self.server.jobs
        path = jobs.artifact(ident)
        with path.open("rb") as file:
            info = os.fstat(file.fileno())
            jobs.artifact(ident, info)
            size = info.st_size
            tag = f'"{info.st_dev:x}-{info.st_ino:x}-{size:x}-{info.st_mtime_ns:x}-{info.st_ctime_ns:x}"'
            extra = {"Accept-Ranges": "bytes", "ETag": tag}
            start, end, status = 0, size - 1, 200
            ranges = self.headers.get_all("Range", [])
            if ranges and self.headers.get_all("If-Range", [tag]) == [tag]:
                start, end = self.range_bounds(ranges, size)
                if start > end:
                    extra["Content-Range"] = f"bytes */{size}"
                    return self.headers_for(
                        416, 0, "application/octet-stream", extra=extra
                    )
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
                status = 206
            remaining = end - start + 1
            self.headers_for(
                status, remaining, "application/octet-stream", path.name, extra=extra
            )
            if self.command == "HEAD":
                return
            file.seek(start)
            while remaining:
                block = file.read(min(65536, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)

    @staticmethod
    def range_bounds(ranges, size):
        match = (
            re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", ranges[0], re.I)
            if len(ranges) == 1
            else None
        )
        if not match or not any(match.groups()):
            return size, size - 1
        first, last = match.groups()
        if not first:
            return max(0, size - int(last)), size - 1
        return int(first), min(size - 1, int(last)) if last else size - 1

    def do_HEAD(self):
        if not self.allowed():
            return self.reply(403, {"error": "Local requests only."})
        if not self.path.startswith("/files/"):
            return self.reply(404, {"error": "Not found."})
        return self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/" and not self.keyed():
            # First visit: the printed link trades its key for a cookie, then drops the key from the URL.
            given = dict(parse_qsl(url.query, max_num_fields=1)).get("key", "")
            if not secrets.compare_digest(given, self.server.nonce):
                return self.reply(
                    403, {"error": "Open the link printed by the exporter."}
                )
            self.headers_for(
                303,
                0,
                "text/plain; charset=utf-8",
                cookie=f"export_key={self.server.nonce}; Path=/; HttpOnly; SameSite=Strict",
                location="/",
            )
            return
        if not self.allowed():
            return self.reply(403, {"error": "Local requests only."})
        try:
            jobs = self.server.jobs
            if self.path in STATIC:
                name, mime = STATIC[self.path]
                return self.reply(200, (ASSETS / name).read_bytes(), mime)
            if self.path == "/api/config":
                result = {
                    **jobs.output_state(),
                    "defaults": jobs.defaults(),
                    "token": self.server.nonce,
                    "session": jobs.session_state(),
                    "lan": self.server.shared,
                }
            elif self.path == "/api/session":
                result = jobs.session_state()
            elif self.path == "/api/indices":
                rows = jobs.es().cat.indices(
                    format="json", h="index", expand_wildcards="open"
                )
                names = sorted({r["index"] for r in rows})
                result = cli.index_choices(names)
            elif url.path == "/api/fields":
                params = dict(
                    parse_qsl(url.query, max_num_fields=1, strict_parsing=True)
                )
                caps = cli.searchable_field_capabilities(
                    jobs.es(), index_name(params.get("index"))
                )
                result = [
                    {"name": name, "type": ", ".join(sorted(caps[name]))}
                    for name in sorted(caps)
                ]
            elif self.path == "/api/jobs":
                result = jobs.history()
            elif url.path.startswith("/files/") and not url.query:
                return self.send_artifact(url.path[7:])
            else:
                return self.reply(404, {"error": "Not found."})
            self.reply(200, result)
        except (BrokenPipeError, ConnectionResetError):
            return
        except InputError as exc:
            self.reply(400, {"error": str(exc)})
        except NotFoundError:
            self.reply(
                404,
                {
                    "error": "No index matches that name. Check the spelling or your read access."
                },
            )
        except Exception:
            self.reply(
                502,
                {
                    "error": "Cannot read index metadata. Check Elasticsearch access. Manual fields and file filtering are still available."
                },
            )

    def do_POST(self):
        if not self.allowed(write=True):
            return self.reply(
                403, {"error": "Open the local app and refresh the page."}
            )
        try:
            url = urlsplit(self.path)
            paths = (
                "/api/output-root",
                "/api/connect",
                "/api/disconnect",
                "/api/preview",
                "/api/start",
                "/api/control",
                "/api/filter",
            )
            if url.path not in paths:
                return self.reply(404, {"error": "Not found."})
            sizes = self.headers.get_all("Content-Length", [])
            if (
                self.headers.get("Transfer-Encoding")
                or len(sizes) != 1
                or not sizes[0].isascii()
                or not sizes[0].isdigit()
            ):
                return self.reply(411, {"error": "A fixed content length is required."})
            length = int(sizes[0])
            upload = (
                url.path == "/api/filter"
                and self.headers.get_content_type() == "application/octet-stream"
            )
            if length > (512 * 1024 * 1024 if upload else 64 * 1024):
                return self.reply(
                    413,
                    {
                        "error": "File exceeds 512 MiB, or form exceeds 64 KiB. Use the CLI for larger local files."
                    },
                )
            jobs = self.server.jobs
            if upload:
                data = dict(
                    parse_qsl(
                        url.query,
                        keep_blank_values=True,
                        max_num_fields=4,
                        strict_parsing=True,
                    )
                )
                result = {"id": jobs.filter(self.rfile, length, data)}
            else:
                if self.headers.get_content_type() != "application/json" or url.query:
                    return self.reply(415, {"error": "Expected a JSON form."})
                try:
                    data = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeError) as exc:
                    raise InputError("Invalid JSON form.") from exc
                if not isinstance(data, dict):
                    raise InputError("Expected a form object.")
                forms = {
                    "/api/output-root": lambda d: jobs.set_root(d.get("root")),
                    "/api/connect": jobs.connect,
                    "/api/preview": jobs.preview,
                }
                if url.path in forms:
                    result = forms[url.path](data)
                elif url.path == "/api/disconnect":
                    result = jobs.disconnect()
                elif url.path == "/api/control":
                    result = jobs.control(data.get("id"), data.get("action"))
                elif url.path == "/api/start":
                    result = {"id": jobs.start(data.get("token"))}
                else:
                    result = self.filter_previous(jobs, data)
            self.reply(200, result)
        except (BrokenPipeError, ConnectionResetError):
            return
        except InputError as exc:
            self.reply(400, {"error": str(exc)})
        except (ValueError, TypeError):
            self.reply(400, {"error": "Invalid field, file, or value."})
        except Exception:
            self.reply(
                502,
                {
                    "error": "Request failed. Check Elasticsearch access or available disk space."
                },
            )

    @staticmethod
    def filter_previous(jobs, data):
        if not isinstance(data.get("source"), str) or not data["source"]:
            raise InputError("Choose a previous result or upload a file.")
        return {"id": jobs.filter(None, 0, data, data["source"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="127.0.0.1 (default) or 0.0.0.0 for LAN testing",
    )
    args = parser.parse_args()
    with LocalServer(args.host, args.port, LoadSettings(connect=False)) as server:
        host = lan_address() if server.shared else "127.0.0.1"
        link = f"http://{host}:{server.server_port}/"
        print(
            f"Open {link + '?key=' + server.nonce if server.shared else link} · Ctrl+C to stop",
            flush=True,
        )
        if server.shared:
            print(
                "LAN mode is plain HTTP for testing from another desk; credentials cross the home network "
                "unencrypted. Use loopback for real work.",
                flush=True,
            )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            raise SystemExit(0) from None
