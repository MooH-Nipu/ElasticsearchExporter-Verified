"""Web job recovery through the real exporter using temporary files and a stub ES client."""

import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import test_web
from WebFiles import InputError


class InterruptedExportTests(unittest.TestCase):
    def setUp(self):
        fixture = test_web.WebTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.es, self.jobs, self.root = fixture.es, fixture.jobs, fixture.root
        self.run_job = fixture.run_job

    def interrupt(self, **options):
        first = deepcopy(self.es.search.return_value)
        first["hits"]["total"] = 2
        self.es.count.return_value = {"count": 2}
        self.es.search.side_effect = [first, TimeoutError("page read timed out")]
        job = self.run_job(fields="message", **options)
        self.assertEqual((job["state"], job["files"]), ("failed", []))
        self.assertFalse(list(self.root.rglob("*.checksums")))
        return job, next(Path(job["paths"][0]).glob("*.ndjson"))

    def settle(self, ident):
        self.assertTrue(self.jobs.active.acquire(timeout=5))
        self.jobs.active.release()
        return next(j for j in self.jobs.history() if j["id"] == ident)

    def test_resume_same_job_on_a_fresh_pit_after_timeout(self):
        self.es.open_point_in_time.side_effect = [{"id": "initial"}, {"id": "fresh"}]
        job, raw = self.interrupt()
        self.assertTrue(job["can_resume"])
        checkpoint = raw.with_suffix(".ndjson.checkpoint")
        self.assertEqual(json.loads(checkpoint.read_bytes())["lines"], 1)
        with (
            patch.object(self.es, "count", side_effect=TimeoutError()),
            self.assertRaisesRegex(InputError, "Partial files kept"),
        ):
            self.jobs.control(job["id"], "resume")
        self.assertTrue(self.jobs.history()[0]["can_resume"])
        second = deepcopy(self.es.search.return_value)
        second["hits"]["hits"][0].update(_id="s", _source={"message": "second"})
        self.es.search.side_effect = [second]
        self.jobs.control(job["id"], "resume")
        done = self.settle(job["id"])
        query = self.es.search.call_args.kwargs
        self.assertEqual(query["pit"]["id"], "fresh")
        self.assertNotIn("search_after", query)
        self.assertIn('"ids": {"values": ["r"]}', json.dumps(query["query"]))
        self.assertEqual(
            (done["state"], done["rows"][0]["state"]), ("complete", "verified")
        )
        self.assertEqual(
            [json.loads(line)["message"] for line in raw.read_bytes().splitlines()],
            ["a,b", "second"],
        )
        record = json.loads(raw.with_name("all.checksums").read_bytes())[raw.name]
        self.assertEqual(
            (record["events"], record["sha1"]),
            (2, hashlib.sha1(raw.read_bytes()).hexdigest()),
        )
        self.assertFalse(checkpoint.exists())
        with self.assertRaises(InputError):
            self.jobs.control(job["id"], "resume")

    def test_cleanup_timeout_alone_and_first_page_failure_are_not_resumable(self):
        self.es.close_point_in_time.side_effect = TimeoutError("Connection timed out")
        with redirect_stderr(io.StringIO()) as warnings:
            done = self.run_job()
            self.es.search.side_effect = TimeoutError("first page")
            failed = self.run_job(folder="first-page")
        self.assertIn("Could not close PIT: Connection timed out", warnings.getvalue())
        self.assertEqual(
            (done["state"], done["rows"][0]["state"]), ("complete", "verified")
        )
        self.assertEqual(failed["state"], "failed")
        for job in (done, failed):
            self.assertFalse(job["can_resume"])
            with self.assertRaises(InputError):
                self.jobs.control(job["id"], "resume")

    def test_changed_count_requires_new_preview_and_keeps_partial(self):
        job, raw = self.interrupt()
        before = raw.read_bytes()
        self.es.count.return_value = {"count": 3}
        with self.assertRaisesRegex(InputError, "count changed"):
            self.jobs.control(job["id"], "resume")
        self.assertFalse(self.jobs.history()[0]["can_resume"])
        self.assertEqual(raw.read_bytes(), before)
        self.assertFalse(self.jobs.active.locked())

    def test_missing_checkpoint_never_restarts_over_partial_output(self):
        job, raw = self.interrupt()
        checkpoint = raw.with_suffix(".ndjson.checkpoint")
        checkpoint.rename(checkpoint.with_suffix(".kept"))
        before = raw.read_bytes()
        self.es.search.reset_mock()
        try:
            self.jobs.control(job["id"], "resume")
        except InputError:
            pass  # Rejection may happen before launch or under the directory writer lock.
        failed = self.settle(job["id"])
        self.assertEqual((failed["state"], failed["can_resume"]), ("failed", False))
        self.es.search.assert_not_called()
        self.assertEqual(raw.read_bytes(), before)

    def test_failed_job_cannot_overtake_a_paused_export(self):
        job, _ = self.interrupt()
        preview = self.jobs.preview({"index": "logs-*", "folder": "another"})
        with patch("threading.Thread.start"):
            other = self.jobs.start(preview["token"])
        self.jobs.control(other, "pause")
        self.jobs._export(other)
        with self.assertRaisesRegex(InputError, "[Aa]nother"):
            self.jobs.control(job["id"], "resume")
        self.assertEqual(self.jobs.history()[0]["state"], "paused")

    def test_disconnect_and_changed_folder_invalidate_resume(self):
        for action in ("folder", "disconnect"):
            with self.subTest(action=action):
                job, raw = self.interrupt(folder=action)
                if action == "folder":
                    dest = self.root / "new-root"
                    dest.mkdir()
                    self.jobs.set_root(str(dest))
                else:
                    self.jobs.disconnect()
                self.assertFalse(self.jobs.history()[0]["can_resume"])
                with self.assertRaises(InputError):
                    self.jobs.control(job["id"], "resume")
                self.assertTrue(raw.is_file())
