"""Web job recovery through the real exporter using temporary files and a stub ES client."""

import hashlib
import io
import json
import threading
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

    def test_preview_recovery_and_normalized_name(self):
        job, raw = self.interrupt()
        preview = self.jobs.preview(
            dict(index="logs-*", name="sample.ndjson", fields="message")
        )
        self.assertEqual(preview["name"], "sample")
        self.assertEqual(preview["recovery"]["logs-*"], {"state": "resume", "saved": 1})
        raw.with_suffix(".ndjson.checkpoint").unlink()
        preview = self.jobs.preview(
            dict(index="logs-*", name="sample", fields="message")
        )
        self.assertEqual(preview["recovery"]["logs-*"]["state"], "blocked")

    def test_existing_export_preview_is_metadata_only_but_start_checks_digest(self):
        job = self.run_job(fields="message")
        raw = self.jobs.artifact(job["files"][0]["id"])
        content = raw.read_bytes()
        raw.write_bytes(content.replace(b"a,b", b"x,y"))
        with patch("pathlib.Path.open", autospec=True, side_effect=Path.open) as opened:
            preview = self.jobs.preview(
                {"index": "logs-*", "name": "sample", "fields": "message"}
            )
        self.assertNotIn(raw, [call.args[0] for call in opened.call_args_list])
        self.assertEqual(preview["recovery"]["logs-*"]["state"], "complete")
        done = self.settle(self.jobs.start(preview["token"]))
        self.assertEqual((done["state"], done["files"]), ("failed", []))

    def test_invalid_manifest_is_blocked_without_following_links(self):
        job = self.run_job()
        check = Path(job["paths"][0]) / "sample.checksums"
        manifest = check.with_name("all.checksums")
        original = check.read_bytes()
        for path in (check, manifest):
            path.write_text("[]")
        options = {"index": "logs-*", "name": "sample"}
        self.assertEqual(
            self.jobs.preview(options)["recovery"]["logs-*"]["state"], "blocked"
        )
        manifest.write_bytes(original)
        check.rename(check.with_suffix(".bad"))
        check.symlink_to(manifest)
        self.assertEqual(
            self.jobs.preview(options)["recovery"]["logs-*"]["state"], "blocked"
        )

    def test_truncated_checkpoint_preserved(self):
        _, raw = self.interrupt()
        raw.write_bytes(b'{"truncated":true}')
        options = {"index": "logs-*", "name": "sample", "fields": "message"}
        preview = self.jobs.preview(options)
        self.assertEqual(preview["recovery"]["logs-*"]["state"], "blocked")
        self.assertEqual(
            self.settle(self.jobs.start(preview["token"]))["state"], "failed"
        )
        self.assertEqual(raw.read_bytes(), b'{"truncated":true}')

    def test_changed_destination_isolated_to_its_index(self):
        self.es.indices.get.return_value = {f"logs-{i}": {} for i in range(3)}
        preview = self.jobs.preview({"index": "logs-*", "split": True})
        middle = Path(preview["output_paths"][1])
        middle.parent.mkdir(parents=True)
        middle.symlink_to(self.root, target_is_directory=True)
        done = self.settle(self.jobs.start(preview["token"]))
        self.assertEqual(
            [r["state"] for r in done["rows"]], ["verified", "failed", "verified"]
        )
        self.assertFalse(done["can_resume"])
        self.assertEqual(done["rows"][1]["exported"], 0)

    def test_preview_does_not_lock_history_and_rejects_stale_session(self):
        entered, release, readable = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        errors = []

        def count(**kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"count": 1}

        def preview():
            try:
                self.jobs.preview({"index": "logs-*"})
            except Exception as exc:
                errors.append(exc)

        self.es.count.side_effect = count
        worker = threading.Thread(target=preview)
        worker.start()
        self.assertTrue(entered.wait(3))
        reader = threading.Thread(target=lambda: (self.jobs.history(), readable.set()))
        reader.start()
        try:
            self.assertTrue(readable.wait(1), "history blocked behind count")
            self.jobs.disconnect()
        finally:
            release.set()
            worker.join(3)
            reader.join(3)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], InputError)
        self.assertFalse(self.jobs.previews)

    def test_one_metadata_lookup_for_dated_filtered_preview(self):
        self.jobs.preview(
            dict(
                index="logs-*",
                start="2025-01-01",
                end="2025-01-02",
                include=["message=a"],
            )
        )
        self.es.field_caps.assert_called_once()

    def test_preview_checkpoint_is_checked_at_write(self):
        _, raw = self.interrupt()
        preview = self.jobs.preview(
            dict(index="logs-*", name="sample", fields="message")
        )
        before = raw.read_bytes()
        cursor = raw.with_suffix(".ndjson.checkpoint")
        cursor.write_bytes(cursor.read_bytes() + b" ")
        self.es.search.reset_mock()
        ident = self.jobs.start(preview["token"])
        self.assertEqual(self.settle(ident)["state"], "failed")
        self.es.search.assert_not_called()
        self.assertEqual(raw.read_bytes(), before)

    def test_restart_preview_recovers_and_completed_preview_skips(self):
        _, raw = self.interrupt()
        before = raw.read_bytes()
        self.jobs = type(self.jobs)(self.jobs.settings)
        preview = self.jobs.preview(
            dict(index="logs-*", name="sample", fields="message")
        )
        self.assertEqual(preview["recovery"]["logs-*"], {"state": "resume", "saved": 1})
        changed = self.jobs.preview(
            dict(
                index="logs-*",
                name="sample",
                fields="message",
                include=["message=changed"],
            )
        )
        self.assertEqual(changed["recovery"]["logs-*"]["state"], "fresh")
        second = deepcopy(self.es.search.return_value)
        second["hits"]["hits"][0]["_id"] = "s"
        self.es.search.side_effect = [second]
        ident = self.jobs.start(preview["token"])
        self.assertEqual(self.settle(ident)["state"], "complete")
        self.assertTrue(raw.read_bytes().startswith(before))
        preview = self.jobs.preview(
            dict(index="logs-*", name="sample", fields="message")
        )
        self.assertEqual(
            preview["recovery"]["logs-*"], {"state": "complete", "saved": 2}
        )

    def test_resume_revalidation_does_not_lock_history(self):
        job, _ = self.interrupt()
        entered, release, readable = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )

        def count(**kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"count": 2}

        self.es.count.side_effect = count
        self.es.search.side_effect = [deepcopy(self.es.search.return_value)]
        worker = threading.Thread(target=lambda: self.jobs.control(job["id"], "resume"))
        worker.start()
        self.assertTrue(entered.wait(3))
        reader = threading.Thread(target=lambda: (self.jobs.history(), readable.set()))
        reader.start()
        try:
            self.assertTrue(readable.wait(1), "history blocked behind resume count")
        finally:
            release.set()
            worker.join(3)
            reader.join(3)
        self.settle(job["id"])

    def test_split_multiple_checkpoint_failures_retry_only_failed_rows(self):
        self.es.indices.get.return_value = {
            n: {} for n in ("logs-1", "logs-2", "logs-3")
        }
        self.es.count.return_value = {"count": 2}
        first = deepcopy(self.es.search.return_value)
        first["hits"]["total"] = 2
        second = deepcopy(first)
        second["hits"]["hits"][0]["_id"] = "s"
        self.es.search.side_effect = [
            first,
            second,
            first,
            TimeoutError(),
            first,
            TimeoutError(),
        ]
        job = self.run_job(split=True, fields="message")
        self.assertEqual(
            [r["state"] for r in job["rows"]], ["verified", "failed", "failed"]
        )
        good = Path(job["paths"][0]) / "sample.ndjson"
        before = good.read_bytes()
        self.es.open_point_in_time.reset_mock()
        second["hits"]["total"] = 1
        self.es.search.side_effect = [deepcopy(second), deepcopy(second)]
        self.jobs.control(job["id"], "resume")
        done = self.settle(job["id"])
        self.assertEqual(done["state"], "complete")
        self.assertEqual(
            [c.kwargs["index"] for c in self.es.open_point_in_time.call_args_list],
            ["logs-2", "logs-3"],
        )
        self.assertEqual(good.read_bytes(), before)

    def test_pause_during_retry_marks_the_retry_row(self):
        self.es.indices.get.return_value = {
            n: {} for n in ("logs-1", "logs-2", "logs-3")
        }
        self.es.count.return_value = {"count": 2}
        first = deepcopy(self.es.search.return_value)
        first["hits"]["total"] = 2
        second = deepcopy(first)
        second["hits"]["hits"][0]["_id"] = "s"
        self.es.search.side_effect = [
            deepcopy(first),
            deepcopy(second),
            deepcopy(first),
            TimeoutError(),
            deepcopy(first),
            deepcopy(second),
        ]
        job = self.run_job(split=True)
        checkpoints = self.jobs.resumable[job["id"]][1]
        with patch("threading.Thread.start"):
            self.jobs.control(job["id"], "resume")
        self.jobs.control(job["id"], "pause")
        self.jobs._export(job["id"], checkpoints)
        paused = self.jobs.history()[0]
        self.assertEqual(
            [r["state"] for r in paused["rows"]], ["verified", "paused", "verified"]
        )

    def test_split_failure_continues(self):
        self.es.indices.get.return_value = {
            n: {} for n in ("logs-1", "logs-2", "logs-3")
        }
        first = deepcopy(self.es.search.return_value)
        self.es.search.side_effect = [first, TimeoutError("private detail"), first]
        job = self.run_job(split=True)
        self.assertEqual(
            [r["state"] for r in job["rows"]], ["verified", "failed", "verified"]
        )
        self.assertEqual(job["state"], "failed")
        self.assertNotIn("private detail", job["rows"][1]["error"])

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
