"""Local export regressions. Run with python -m unittest test_web."""

import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from ElasticExporterCLI import to_utc
from ElasticExporterSettings import LoadSettings
from WebExports import InputError, Jobs, filename, index_name, inside, output_lock
from WebQuery import compile_query

CAPS = {
    name: {kind: {"searchable": True}}
    for name, kind in {
        "@timestamp": "date",
        "event.created": "date_nanos",
        "waf.scr": "ip",
        "waf.desti": "ip",
        "message": "text",
        "agent.name": "text",
        "agent.name.keyword": "keyword",
        "status": "integer",
    }.items()
}


class QueryTests(unittest.TestCase):
    def test_boolean_precedence_groups_and_negation(self):
        a, b, c = ({"term": {"status": str(n)}} for n in range(3))
        self.assertEqual(
            compile_query("status:0 or status:1 AND NOT status:2", CAPS),
            {
                "bool": {
                    "should": [
                        a,
                        {"bool": {"filter": [b, {"bool": {"must_not": [c]}}]}},
                    ],
                    "minimum_should_match": 1,
                }
            },
        )
        self.assertEqual(
            compile_query("(status:0 OR status:1) and status:2", CAPS),
            {
                "bool": {
                    "filter": [
                        {"bool": {"should": [a, b], "minimum_should_match": 1}},
                        c,
                    ]
                }
            },
        )

    def test_quotes_wildcards_existence_and_keyword_resolution(self):
        cases = {
            "agent.name:edge-*": {"wildcard": {"agent.name.keyword": "edge-*"}},
            'agent.name:"edge-*"': {"term": {"agent.name.keyword": "edge-*"}},
            'message:"bad request"': {"match_phrase": {"message": "bad request"}},
            'message:"literal*"': {"match_phrase": {"message": "literal*"}},
            "waf.scr:*": {"exists": {"field": "waf.scr"}},
            'message:"AND"': {"match_phrase": {"message": "AND"}},
            r'message:"a \"quote\" and \\ slash"': {
                "match_phrase": {"message": 'a "quote" and \\ slash'}
            },
        }
        for expression, expected in cases.items():
            with self.subTest(expression=expression):
                self.assertEqual(compile_query(expression, CAPS), expected)
        self.assertIsNone(compile_query(" \n ", CAPS))

    def test_quoted_field_names_match_the_same_fields(self):
        self.assertEqual(
            compile_query('"agent.name":edge-*', CAPS),
            {"wildcard": {"agent.name.keyword": "edge-*"}},
        )
        with self.assertRaises(ValueError):
            compile_query('"agent.name":edge-* and "no such field":1', CAPS)

    def test_unsupported_or_malformed_queries_fail_closed(self):
        for expression in (
            "message:",
            'message:"',
            "message:a status:1",
            "message:a AND",
            "message:a OR OR status:1",
            "()",
            "(message:a",
            "message:a)",
            "message:a : b",
            'message:""',
            "message:a>=1",
            "status:[1 TO 3]",
            "message:/regex/",
            r"message:a\\q",
            "waf.src:1",
            "status:1*",
            "message:a\x00",
            "NOT " * 25 + "status:1",
            "x" * 8193,
            " AND ".join(["status:1"] * 200),
        ):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                compile_query(expression, CAPS)
        for expression in (None, [], 3):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                compile_query(expression, CAPS)

    def test_utc_conversion_keeps_subsecond_end_bounds(self):
        self.assertEqual(
            to_utc("2026-12-12T23:59:59.999"), "2026-12-12T16:59:59.999000Z"
        )
        self.assertEqual(to_utc("2026-12-12T23:59:59Z"), "2026-12-12T23:59:59Z")


class WebTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        with patch.dict(os.environ, {}, clear=True):
            settings = LoadSettings(os.devnull, connect=False)
        self.es = Mock()
        self.es.count.return_value = {"count": 1}
        self.es.field_caps.return_value = {"fields": CAPS}
        self.es.open_point_in_time.return_value = {"id": "old"}
        self.es.search.return_value = {
            "pit_id": "new",
            "timed_out": False,
            "_shards": {"failed": 0},
            "hits": {
                "total": 1,
                "hits": [
                    {
                        "_id": "r",
                        "_index": "logs-1",
                        "_source": {"message": "a,b"},
                        "sort": ["2025-01-01T00:00:00Z", 1],
                    }
                ],
            },
        }
        self.jobs = Jobs(
            dict(
                settings,
                backup_folder=temp.name,
                web_settings_path=self.root / "settings.json",
                es=self.es,
            )
        )

    def test_root_persistence_and_failure(self):
        sidecar = self.jobs.sidecar
        second = self.root / "second"
        second.mkdir()
        self.jobs.set_root(str(second))
        self.assertEqual(json.loads(sidecar.read_text()), {"output_root": str(second)})
        self.assertEqual(Jobs(self.jobs.settings).root, second)
        for bad in (
            "C:relative",
            str(second / ".."),
            str(self.root / "missing"),
            "\x00",
            "x" * 5000,
        ):
            with self.subTest(bad=bad[:40]), self.assertRaises(InputError):
                self.jobs.set_root(bad)
        token = self.jobs.preview({"index": "logs-*"})["token"]
        with (
            patch(
                "WebStorage.tempfile.NamedTemporaryFile", side_effect=PermissionError
            ) as probe,
            self.assertRaises(InputError),
        ):
            self.jobs.set_root(str(self.root))
        probe.assert_called_once_with(dir=self.root)
        with (
            patch("WebStorage.os.replace", side_effect=PermissionError),
            self.assertRaises(InputError),
        ):
            self.jobs.set_root(str(self.root))
        self.assertEqual(self.jobs.root, second)
        self.assertIn(token, self.jobs.previews)
        self.assertEqual(Jobs(self.jobs.settings).root, second)
        second.rmdir()
        for contents in (sidecar.read_text(), "{bad"):
            sidecar.write_text(contents)
            jobs = Jobs(self.jobs.settings)
            self.assertFalse(jobs.output_state()["output_ready"])
            with self.assertRaises(InputError):
                jobs.preview({"index": "logs-*"})
            with self.assertRaisesRegex(InputError, "saved output settings"):
                jobs.filter(io.BytesIO(b"{}"), 2, {"file": "input.ndjson"})
            self.assertTrue(jobs.set_root(str(self.root))["output_ready"])

    def test_sample_headroom_and_root_guards(self):
        from WebStorage import check_space

        with patch("WebStorage.shutil.disk_usage", return_value=Mock(free=101)):
            check_space(self.root, 100)
            with self.assertRaisesRegex(InputError, "Partial files"):
                check_space(self.root, 102)
        preview = self.jobs.preview({"index": "logs-*"})
        with patch("threading.Thread.start"):
            ident = self.jobs.start(preview["token"])
        with self.assertRaises(InputError):
            self.jobs.set_root(str(self.root))
        self.jobs.control(ident, "pause")
        self.jobs._export(ident)
        self.assertEqual(self.jobs.history()[0]["state"], "paused")
        with self.assertRaises(InputError):
            self.jobs.set_root(str(self.root))

    def test_space_failure_at_checkpoint_and_conversion(self):
        import errno

        with patch("WebStorage.check_space", side_effect=OSError(errno.ENOSPC, "full")):
            job = self.run_job(format="csv")
        directory = Path(job["paths"][0])
        self.assertEqual(job["state"], "failed")
        self.assertIn("recount the same query", job["progress"])
        self.assertTrue(list(directory.glob("*.checkpoint")))
        self.assertFalse((directory / "all.checksums").exists())
        # The only hit is already represented in the resumed checkpoint.
        self.es.search.return_value["hits"] = {"total": 0, "hits": []}
        with patch(
            "WebFiles.engine.convertCSV", side_effect=OSError(errno.ENOSPC, "full")
        ):
            job = self.run_job(format="csv")
        self.assertEqual(job["state"], "failed")
        self.assertTrue(list(directory.glob("*.ndjson")))
        self.assertFalse((directory / "all.checksums").exists())
        self.assertEqual(self.run_job(format="csv")["state"], "complete")

    def test_disk_full_recovery_exact_rows(self):
        import csv
        import errno
        from copy import deepcopy

        self.es.count.return_value = {"count": 2}

        def page(i, total):
            response = deepcopy(self.es.search.return_value)
            hit = response["hits"]["hits"][0]
            hit.update(
                _id=str(i),
                _source={"message": str(i)},
                sort=[f"2025-01-01T00:00:0{i}Z", i],
            )
            response["hits"]["total"] = total
            return response

        real_open, real_replace = open, os.replace
        for fault in ("flush", "checkpoint", "csv-finalize"):
            with self.subTest(fault=fault):
                self.es.search.side_effect = [page(1, 2), page(2, 2)]

                writes = 0

                def faulty_open(path, mode="r", fault=fault, **kw):
                    nonlocal writes
                    f = real_open(path, mode, **kw)
                    if mode == "a" and str(path).endswith(".ndjson"):
                        writes += 1
                        if writes == 2 and fault == "flush":
                            # Persist a torn page, then fail the buffered flush. Linux's
                            # full device returns actual ENOSPC without filling a volume.
                            f.write("{")
                            f.close()
                            if Path("/dev/full").exists():
                                return real_open("/dev/full", "w", **kw)
                            raise OSError(errno.ENOSPC, "page flush failed")
                    return f

                def faulty_replace(src, dst, fault=fault):
                    if (
                        fault == "checkpoint"
                        and str(dst).endswith(".checkpoint")
                        and Path(dst).exists()
                        or fault == "csv-finalize"
                        and Path(dst).name == "all.checksums"
                    ):
                        raise OSError(errno.ENOSPC, "replace failed")
                    return real_replace(src, dst)

                options = dict(folder=fault, fields="message", format="csv")
                with (
                    patch("ElasticExporter.open", faulty_open),
                    patch("os.replace", faulty_replace),
                ):
                    job = self.run_job(**options)
                directory = Path(job["paths"][0])
                self.assertEqual(job["state"], "failed")
                self.assertIn("recount", job["progress"])
                self.assertFalse((directory / "all.checksums").exists())
                (raw,) = directory.glob("*.ndjson")
                lines = raw.read_text().splitlines()
                self.assertEqual(json.loads(lines[0])["message"], "1")
                self.assertEqual(
                    lines[1] if fault == "flush" else json.loads(lines[1])["message"],
                    "{" if fault == "flush" else "2",
                )
                if fault != "csv-finalize":
                    self.assertEqual(
                        json.loads(raw.with_suffix(".ndjson.checkpoint").read_text())[
                            "lines"
                        ],
                        1,
                    )
                self.es.search.side_effect = [page(2, 1)]
                self.assertEqual(self.run_job(**options)["state"], "complete")
                with raw.with_suffix(".csv").open(
                    newline="", encoding="utf-8-sig"
                ) as f:
                    self.assertEqual(
                        [row["message"] for row in csv.DictReader(f)], ["1", "2"]
                    )

    def test_registered_artifact_ranges_after_root_change(self):
        from http.client import HTTPConnection

        from ElasticExporterWeb import LocalServer

        with LocalServer("127.0.0.1", 0, self.jobs.settings) as server:
            jobs = server.jobs
            path = self.root / "sparse"
            offset = (1 << 32) + 7
            with path.open("wb") as stream:
                stream.seek(offset)
                stream.write(b"end")
            job = jobs._job("test")
            jobs.remember(job, path, "sparse")
            url = "/files/" + jobs.jobs[job]["files"][0]["id"]
            other = self.root / "other"
            other.mkdir()
            jobs.set_root(str(other))
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:

                def request(method, **headers):
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        conn.request(method, url, headers=headers)
                        response = conn.getresponse()
                        return response.status, response.headers, response.read(20)
                    finally:
                        conn.close()

                status, headers, body = request("HEAD")
                self.assertEqual(
                    (status, body, headers["Content-Length"]),
                    (200, b"", str(offset + 3)),
                )
                tag = headers["ETag"]
                for value, expected in [
                    (f"bytes={offset}-", b"end"),
                    ("bytes=-2", b"nd"),
                    (f"bytes={offset}-{offset}", b"e"),
                ]:
                    status, headers, body = request(
                        "GET", Range=value, **{"If-Range": tag}
                    )
                    self.assertEqual((status, body), (206, expected))
                for value in (
                    "bytes=-0",
                    "bytes=4-3",
                    "bytes=0-1,3-4",
                    "bytes=" + "1" * 200 + "-",
                ):
                    self.assertEqual(request("GET", Range=value)[0], 416)
                replacement = self.root / "replacement"
                with replacement.open("wb") as stream:
                    stream.seek(offset)
                    stream.write(b"new")
                replacement.replace(path)
                for method in ("GET", "HEAD"):
                    self.assertEqual(request(method, Range="bytes=-3")[0], 400)
                jobs.set_root(str(self.root))
                # Separate the write timestamps even on coarse-resolution filesystems.
                os.utime(path, (1, 1))
                jobs.remember(job, path, "replacement")
                url = "/files/" + jobs.jobs[job]["files"][-1]["id"]
                with path.open("r+b") as stream:
                    stream.seek(offset)
                    stream.write(b"mod")
                for method in ("GET", "HEAD"):
                    self.assertEqual(request(method, Range="bytes=-3")[0], 400)
            finally:
                server.shutdown()
                thread.join()

    def run_job(self, **options):
        preview = self.jobs.preview(dict(index="logs-*", name="sample", **options))
        with redirect_stdout(io.StringIO()):
            ident = self.jobs.start(preview["token"])
            self.assertTrue(self.jobs.active.acquire(timeout=5), "job did not finish")
            self.jobs.active.release()
        with self.assertRaises(InputError):
            self.jobs.start(preview["token"])
        return next(job for job in self.jobs.history() if job["id"] == ident)

    def test_query_compiles_user_example_and_combines_time_and_filters(self):
        preview = self.jobs.preview(
            {
                "index": "logs-*",
                "query": 'waf.scr: "192.168.31.1" and waf.desti:"192.168.31.2"',
                "start": "2026-12-12T00:00",
                "end": "2026-12-12T23:59:59.999",
                "exclude": ["agent.name=health"],
                "advanced": {"timestamp": "@timestamp"},
            }
        )
        clauses = preview["query"]["bool"]
        self.assertEqual(
            clauses["filter"][0],
            {
                "bool": {
                    "filter": [
                        {"term": {"waf.scr": "192.168.31.1"}},
                        {"term": {"waf.desti": "192.168.31.2"}},
                    ]
                }
            },
        )
        self.assertEqual(
            clauses["filter"][1],
            {
                "range": {
                    "@timestamp": {
                        "gte": "2026-12-11T17:00:00Z",
                        "lte": "2026-12-12T16:59:59.999000Z",
                    }
                }
            },
        )
        self.assertEqual(
            clauses["must_not"], [{"term": {"agent.name.keyword": "health"}}]
        )
        self.assertEqual(self.es.count.call_args.kwargs["query"], preview["query"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_time_ordering_handles_fractional_seconds_and_explicit_offsets(self):
        self.assertEqual(
            self.jobs.preview(
                {
                    "index": "logs-*",
                    "start": "2026-12-12T00:00:00",
                    "end": "2026-12-12T00:00:00.999",
                }
            )["total"],
            1,
        )
        with self.assertRaisesRegex(InputError, "Start must not"):
            self.jobs.preview(
                {
                    "index": "logs-*",
                    "start": "2026-12-12T00:00:00.999",
                    "end": "2026-12-12T00:00:00",
                }
            )

    def test_exclusive_end_keeps_the_whole_date_nanos_day(self):
        preview = self.jobs.preview(
            {
                "index": "logs-*",
                "start": "2026-12-12T00:00",
                "end": "2026-12-13T00:00",
                "end_exclusive": True,
                "advanced": {"timestamp": "event.created"},
            }
        )
        bounds = next(
            c["range"]["event.created"]
            for c in preview["query"]["bool"]["filter"]
            if "range" in c
        )
        self.assertEqual(
            bounds, {"gte": "2026-12-11T17:00:00Z", "lt": "2026-12-12T17:00:00Z"}
        )
        from datetime import datetime

        tail = datetime.fromisoformat("2026-12-12T16:59:59.999500+00:00")
        self.assertLess(
            tail, datetime.fromisoformat(bounds["lt"].replace("Z", "+00:00"))
        )
        for options in ({"end_exclusive": True}, {"end_exclusive": "true"}):
            with self.subTest(options=options), self.assertRaises(InputError):
                self.jobs.preview(dict(index="logs-*", **options))

    def test_unknown_query_or_timestamp_field_never_reaches_count(self):
        for options in (
            {"query": 'waf.src: "192.168.31.1"'},
            {"query": ["message:a"]},
            {
                "start": "2026-12-12",
                "end": "2026-12-13",
                "advanced": {"timestamp": "message"},
            },
        ):
            with self.subTest(options=options), self.assertRaises(InputError):
                self.jobs.preview(dict(index="logs-*", **options))
        self.es.count.assert_not_called()

    def test_expression_requires_metadata_but_blank_query_still_works(self):
        self.es.field_caps.side_effect = RuntimeError("forbidden")
        with self.assertRaisesRegex(InputError, "metadata access"):
            self.jobs.preview({"index": "logs-*", "query": "message:a"})
        self.es.count.assert_not_called()
        self.assertEqual(
            self.jobs.preview({"index": "logs-*", "query": ""})["total"], 1
        )

    def test_preview_does_not_write_or_open_pit(self):
        self.assertEqual(self.jobs.preview({"index": "logs-*"})["total"], 1)
        self.es.open_point_in_time.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(InputError):
            self.jobs.preview({"index": "logs-*", "start": "2025-01-01"})

    def test_csv_manifest_verifies_download_not_staging_file(self):
        opts = {"fields": "message", "format": "csv"}
        job = self.run_job(**opts)
        self.assertEqual(job["rows"][0]["state"], "verified", job)
        data, check, manifest = [self.jobs.artifact(f["id"]) for f in job["files"]]
        self.assertEqual(data.read_bytes(), b'message\r\n"a,b"\r\n')
        record = json.loads(manifest.read_bytes())[data.name]
        self.assertEqual(
            (record["events"], record["sha1"]),
            (1, hashlib.sha1(data.read_bytes()).hexdigest()),
        )
        self.assertEqual(manifest.read_bytes(), check.read_bytes())
        self.es.close_point_in_time.assert_called_once_with(body={"id": "new"})
        self.assertEqual(self.run_job(**opts)["rows"][0]["state"], "skipped")
        data.write_bytes(b"tampered")  # disposable test output
        failed = self.run_job(**opts)
        self.assertEqual((failed["state"], failed["files"]), ("failed", []))

    def test_pause_then_resume_split_with_fresh_pit(self):
        self.es.indices.get.return_value = {"logs-1": {}, "logs-2": {}}
        self.es.count.side_effect = lambda index, **kw: {
            "count": 1 if index == "logs-1" else 2
        }
        self.es.open_point_in_time.side_effect = [
            {"id": n} for n in ("first", "partial", "fresh")
        ]
        entered, release = threading.Event(), threading.Event()

        def page(pit, query, **kw):
            pid = pit["id"]
            if pid == "partial":
                entered.set()
                self.assertTrue(release.wait(5))
            if pid == "fresh":
                self.assertIn(
                    {"ids": {"values": ["partial"]}},
                    query["bool"]["filter"][-1]["bool"]["must_not"],
                )
            hit = dict(
                self.es.search.return_value["hits"]["hits"][0],
                _id=pid,
                _source={"message": pid},
            )
            return {
                "timed_out": False,
                "_shards": {"failed": 0},
                "hits": {"total": 2 if pid == "partial" else 1, "hits": [hit]},
            }

        self.es.search.side_effect = page
        self.jobs.settings.update(TimeSeries=True, resume=True)
        preview = self.jobs.preview(
            dict(
                index="logs-*",
                split=True,
                format="csv",
                name="sample",
                fields="message",
            )
        )
        ident = self.jobs.start(preview["token"])

        def settled():
            self.assertTrue(self.jobs.active.acquire(timeout=5))
            self.jobs.active.release()
            return self.jobs.history()[0]

        try:
            self.assertTrue(entered.wait(5))
            for _ in range(2):
                self.assertEqual(self.jobs.control(ident, "pause")["state"], "pausing")
            with self.assertRaises(InputError):
                self.jobs.disconnect()
        finally:
            release.set()
        paused = settled()
        self.assertEqual(paused["state"], "paused", paused)
        self.assertEqual([r["exported"] for r in paused["rows"]], [1, 1])
        (raw,) = self.root.rglob("*.ndjson")
        self.assertEqual(json.loads(raw.read_text()), {"message": "partial"})
        self.assertEqual(
            json.loads(raw.with_suffix(".ndjson.checkpoint").read_text())["lines"], 1
        )
        self.assertFalse(
            list(raw.parent.glob("*.checksums")) + list(raw.parent.glob("*.csv"))
        )
        self.assertEqual(
            self.es.close_point_in_time.call_args.kwargs["body"], {"id": "partial"}
        )
        fresh_token = self.jobs.preview(dict(index="logs-*", name="different-output"))[
            "token"
        ]
        with self.assertRaisesRegex(InputError, "paused"):
            self.jobs.start(fresh_token)
        for fn in (
            lambda: self.jobs.start(preview["token"]),
            self.jobs.disconnect,
            lambda: self.jobs.connect({"url": "http://localhost:9200"}),
        ):
            with self.assertRaises(InputError):
                fn()
        with self.jobs.active, self.assertRaisesRegex(InputError, "running"):
            self.jobs.control(ident, "resume")
        self.assertEqual(self.jobs.control(ident, "resume")["state"], "running")
        done = settled()
        self.assertEqual(done["state"], "complete", done)
        self.assertEqual(len(done["rows"]), 2)
        self.assertEqual(done["files"][:3], paused["files"])
        self.assertEqual(len(done["files"]), 6)
        csv, _, manifest = [self.jobs.artifact(f["id"]) for f in done["files"][3:]]
        self.assertEqual(csv.read_text().splitlines(), ["message", "partial", "fresh"])
        self.assertEqual(
            json.loads(manifest.read_text())[csv.name]["sha1"],
            hashlib.sha1(csv.read_bytes()).hexdigest(),
        )
        self.assertEqual(self.es.close_point_in_time.call_count, 3)
        for job, action in (
            (ident, "pause"),
            (ident, "resume"),
            ([], "pause"),
            ("unknown", "pause"),
            (ident, {}),
        ):
            with self.assertRaises(InputError):
                self.jobs.control(job, action)

    def test_resume_connection_error_does_not_strand_session(self):
        preview = self.jobs.preview({"index": "logs-*"})
        with patch("threading.Thread.start"):
            ident = self.jobs.start(preview["token"])
        first_page = self.es.search.return_value

        def page(**kwargs):
            self.jobs.control(ident, "pause")
            return first_page

        self.es.search.side_effect = page
        self.jobs._export(ident)
        self.assertEqual(self.jobs.history()[0]["state"], "paused")
        (raw,) = self.root.rglob("*.ndjson")
        before = raw.read_bytes()
        with patch.object(
            self.es, "count", side_effect=ConnectionError("cluster offline")
        ):
            with self.assertRaisesRegex(InputError, "Partial files kept"):
                self.jobs.control(ident, "resume")
        self.assertEqual(self.jobs.history()[0]["state"], "failed")
        self.assertNotIn(ident, self.jobs.pending)
        self.assertFalse(self.jobs.active.locked())
        self.assertEqual(raw.read_bytes(), before)
        self.assertTrue(raw.with_suffix(".ndjson.checkpoint").is_file())
        self.assertFalse(list(self.root.rglob("*.checksums")))
        self.jobs.disconnect()

    def test_pause_at_final_page_then_count_drift_does_not_strand_session(self):
        preview = self.jobs.preview({"index": "logs-*", "name": "final-page"})
        with patch("threading.Thread.start"):
            ident = self.jobs.start(preview["token"])
        original = self.es.search.return_value

        def page(**kwargs):
            self.jobs.control(ident, "pause")
            return original

        self.es.search.side_effect = page
        self.jobs._export(ident)
        paused = self.jobs.history()[0]
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["rows"][0]["exported"], 1)
        (raw,) = self.root.rglob("*.ndjson")
        before = raw.read_bytes()
        self.assertFalse(list(self.root.rglob("*.checksums")))
        self.assertTrue(raw.with_suffix(".ndjson.checkpoint").is_file())
        self.es.count.return_value = {"count": 2}
        with self.assertRaisesRegex(InputError, "count changed"):
            self.jobs.control(ident, "resume")
        self.assertEqual(self.jobs.history()[0]["state"], "failed")
        self.assertFalse(self.jobs.active.locked())
        self.assertNotIn(ident, self.jobs.pending)
        self.assertEqual(raw.read_bytes(), before)
        self.jobs.disconnect()

    def test_unsupported_pause(self):
        for temporal, resume in ((False, True), (True, False)):
            self.jobs.settings.update(TimeSeries=temporal, resume=resume)
            token = self.jobs.preview({"index": "logs-*"})["token"]
            with patch("threading.Thread.start"):
                ident = self.jobs.start(token)
            self.assertFalse(self.jobs.history()[0]["pause_supported"])
            with self.assertRaisesRegex(InputError, "TimeSeries"):
                self.jobs.control(ident, "pause")
            self.jobs._export(ident)

    def test_partial_search_does_not_publish_files(self):
        self.es.search.return_value["timed_out"] = True
        job = self.run_job()
        self.assertEqual((job["state"], job["files"]), ("failed", []))
        self.es.close_point_in_time.assert_called_once_with(body={"id": "new"})
        self.assertFalse(list(self.root.rglob("*.checksums")))

    def test_exact_source_requires_one_exact_filter(self):
        for include in (
            [],
            ["agent.name=alpha", "event.kind=event"],
            ["agent.name=al*"],
        ):
            with self.subTest(include=include), self.assertRaises(InputError):
                self.jobs.preview(
                    {"index": "logs-*", "include": include, "exact_source": True}
                )
        preview = self.jobs.preview(
            {"index": "logs-*", "include": ["agent.name=alpha"], "exact_source": True}
        )
        self.assertEqual(preview["counts"], {"logs-*": 1})

    def test_split_counts_every_concrete_index(self):
        self.es.indices.get.return_value = {"logs-1": {}, "logs-2": {}}
        preview = self.jobs.preview({"index": "logs-*", "split": True})
        self.assertEqual(preview["counts"], {"logs-1": 1, "logs-2": 1})

    def test_file_names_and_single_writer(self):
        self.assertEqual(index_name("logs-*@test"), "logs-*@test")
        for name in ("..", "dir/file", "CON.csv", "log."):
            with self.subTest(name=name), self.assertRaises(InputError):
                filename(name)
        with self.assertRaises(InputError):
            inside(self.root, "..", "other")
        with output_lock(self.root), self.assertRaises(InputError):
            with output_lock(self.root):
                self.fail("two writers acquired the same folder")

    def test_filter_file_does_not_need_elasticsearch(self):
        raw = b'{"agent":{"name":"east"}}\n{"agent":{"name":"west"}}\n'
        info = {"file": "logs.ndjson", "field": "agent.name", "values": "e*"}
        ident = self.jobs.filter(io.BytesIO(raw), len(raw), info)
        job = next(j for j in self.jobs.history() if j["id"] == ident)
        self.assertEqual(
            self.jobs.artifact(job["files"][0]["id"]).read_bytes().splitlines(),
            raw.splitlines()[:1],
        )
        self.assertEqual(self.es.mock_calls, [])

    def test_no_session_means_no_elasticsearch_call(self):
        bare = Jobs(dict(self.jobs.settings, es=None))
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(InputError):
            bare.preview({"index": "logs-*"})
        self.assertFalse(bare.session_state()["connected"])

    def test_connect_validates_input_before_touching_the_network(self):
        bare = Jobs(dict(self.jobs.settings, es=None))
        for data in (
            {"url": "192.168.31.1:9200"},
            {"url": "https://host:9200/path"},
            {"url": "https://host:9200", "username": "elastic"},
            {"url": "https://user:pw@host:9200"},
            {},
        ):
            with (
                self.subTest(data=data),
                self.assertRaises(InputError),
                patch("ElasticExporterSettings.make_client") as factory,
            ):
                bare.connect(data)
            factory.assert_not_called()

    def test_connect_stores_session_in_memory_and_disconnect_drops_it(self):
        bare = Jobs(dict(self.jobs.settings, es=None))
        client = Mock()
        client.info.return_value = {
            "cluster_name": "lab",
            "version": {"number": "8.13.0"},
        }
        with patch(
            "ElasticExporterSettings.make_client", return_value=client
        ) as factory:
            state = bare.connect(
                {
                    "url": "https://192.168.31.1:9200",
                    "username": "elastic",
                    "password": "pw",
                }
            )
        factory.assert_called_once_with("https://192.168.31.1:9200", "elastic", "pw")
        self.assertEqual(
            (state["connected"], state["cluster"], state["version"]),
            (True, "lab", "8.13.0"),
        )
        self.assertEqual(state["source"], "form")
        self.assertIs(bare.es(), client)
        self.assertEqual(bare.disconnect(), {"connected": False})
        self.assertIsNone(bare.session)
        client.close.assert_called_once()
        self.assertFalse(os.path.exists("elasticsearch_session"))

    def test_connect_refuses_a_non_elasticsearch_answer(self):
        bare = Jobs(dict(self.jobs.settings, es=None))
        client = Mock()
        client.info.return_value = {"name": "kibana"}
        with (
            patch("ElasticExporterSettings.make_client", return_value=client),
            self.assertRaises(InputError),
        ):
            bare.connect({"url": "https://host:9200"})
        self.assertIsNone(bare.session)
        client.close.assert_called_once()
        client.close.side_effect = OSError("cleanup failed")
        with (
            patch("ElasticExporterSettings.make_client", return_value=client),
            self.assertLogs(level="WARNING"),
        ):
            with self.assertRaisesRegex(InputError, "did not answer as Elasticsearch"):
                bare.connect({"url": "https://host:9200"})

    def test_connect_says_which_machine_must_reach_the_cluster(self):
        bare = Jobs(dict(self.jobs.settings, es=None))
        for error, expected in (
            (
                OSError(113, "No route to host"),
                "unreachable from this machine (No route to host)",
            ),
            (ConnectionRefusedError(111, "Connection refused"), "Connection refused"),
        ):
            with (
                self.subTest(error=error),
                patch("ElasticExporterSettings.make_client", side_effect=error),
                self.assertRaises(InputError) as caught,
            ):
                bare.connect({"url": "https://172.20.250.43:9200"})
            self.assertIn("172.20.250.43", str(caught.exception))
            self.assertIn(expected, str(caught.exception))
        self.assertIsNone(bare.session)
