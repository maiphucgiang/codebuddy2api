"""Audit regressions: isolated temporary databases, no app/server imports."""
import concurrent.futures
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.audit_store import SCHEMA_VERSION, AuditStore, _CLEANUP_BATCH


class ArchiveAndStorageStatsTests(unittest.TestCase):
    """Archive exports old rows before deleting them; storage reports reclaimable pages."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "audit.sqlite3"
        self.store = AuditStore(self.path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def record(self, id, started_at, duration_ms=100):
        return {"id": id, **self.store.ticket(), "started_at": started_at,
                "public_model": "m", "upstream_model": "u", "profile": "p",
                "credential": "c", "protocol": "chat", "status_code": 200,
                "duration_ms": duration_ms, "outcome": "success"}

    def test_archive_exports_then_deletes_and_keeps_recent_rows(self):
        old = time.time() - 10 * 86400
        self.store.record_request(self.record("old", old, duration_ms=200))
        self.store.record_request(self.record("new", time.time(), duration_ms=100))
        self.store.event("runtime", "rotate", {"note": "old"})
        self.assertEqual(self.store.dashboard(30)["summary"]["p95_duration_ms"], 200)
        result = self.store.archive(7)
        self.assertTrue(result["ok"])
        self.assertEqual(result["archived_requests"], 1)
        self.assertEqual(result["archived_events"], 0)  # the event is fresh
        archive = self.path.parent / "archives" / result["file"]
        lines = archive.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["id"], "old")
        self.assertEqual(oct(archive.stat().st_mode & 0o777), "0o600")
        self.assertIsNone(self.store.get_request("old"))
        self.assertIsNotNone(self.store.get_request("new"))
        # Aggregates survive, replay dedup stays intact, and partial detail samples hide P95.
        replay = self.store.record_request(self.record("old", old, duration_ms=200))
        self.assertEqual(replay, {"ok": True, "recorded": False, "reason": "duplicate"})
        summary = self.store.dashboard(30)["summary"]
        self.assertEqual(summary["requests"], 2)
        self.assertIsNone(summary["p95_duration_ms"])

    def test_archive_keeps_export_after_delete_batch_failure(self):
        old = time.time() - 10 * 86400
        payload = json.dumps({"id": "seed", "duration_ms": 100}, separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as fixture:
            fixture.executemany(
                "INSERT INTO requests(id,started_at,model,profile,credential,outcome,status_code,payload,logical_bytes,client_ip,duration_ms,api_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [(f"old-{index:04d}", old, "m", "p", "c", "success", 200, payload,
                  len(payload.encode()) + 256, None, 100.0, None) for index in range(501)],
            )
            fixture.commit()

        original = self.store._run_direct
        writes = 0

        def fail_second(callback, fallback=None, write=False, dropped=False, on_commit=None):
            nonlocal writes
            if write:
                writes += 1
                if writes == 4:
                    raise sqlite3.OperationalError("synthetic archive delete failure")
            return original(callback, fallback, write, dropped, on_commit)

        with patch.object(self.store, "_run_direct", side_effect=fail_second):
            result = self.store.archive(7)

        self.assertFalse(result["ok"])
        archives = sorted((self.path.parent / "archives").glob("audit-*.jsonl"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(len(archives[0].read_text(encoding="utf-8").splitlines()), 501)
        self.assertEqual(self.store.storage()["request_count"], 1)
        self.assertEqual(self.store.storage()["last_error"], "OperationalError")

        retry = self.store.archive(7)
        self.assertTrue(retry["ok"])
        self.assertEqual(retry["file"], archives[0].name)
        self.assertEqual(len(list((self.path.parent / "archives").glob("audit-*.jsonl"))), 1)
        self.assertEqual(self.store.storage()["request_count"], 0)


    def test_archive_job_survives_restart_and_blocks_clear(self):
        old = time.time() - 10 * 86400
        self.store.record_request(self.record("restart", old))
        original = self.store._run_direct
        writes = 0

        def fail_first_delete(callback, fallback=None, write=False, dropped=False, on_commit=None):
            nonlocal writes
            if write:
                writes += 1
                if writes == 3:
                    raise sqlite3.OperationalError("synthetic archive delete failure")
            return original(callback, fallback, write, dropped, on_commit)

        with patch.object(self.store, "_run_direct", side_effect=fail_first_delete):
            failed = self.store.archive(7)
        self.assertFalse(failed["ok"])
        filename = next((self.path.parent / "archives").glob("audit-*.jsonl")).name
        self.store.close()
        self.store = AuditStore(self.path)
        self.assertFalse(self.store.clear("details")["ok"])
        self.assertIsNotNone(self.store.get_request("restart"))
        resumed = self.store.archive(7)
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["file"], filename)
        self.assertIsNone(self.store.get_request("restart"))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM audit_archive_jobs").fetchone())


    def test_pending_archive_survives_vacuum_and_defers_configure(self):
        old = time.time() - 10 * 86400
        self.store.record_request(self.record("vacuum", old))
        with closing(sqlite3.connect(self.path)) as db:
            identity = db.execute(
                "SELECT audit_identity FROM requests WHERE id=?", ("vacuum",)).fetchone()[0]

        original = self.store._run_direct
        writes = 0

        def fail_delete(callback, fallback=None, write=False, dropped=False, on_commit=None):
            nonlocal writes
            if write:
                writes += 1
                if writes == 3:
                    raise sqlite3.OperationalError("synthetic archive delete failure")
            return original(callback, fallback, write, dropped, on_commit)

        with patch.object(self.store, "_run_direct", side_effect=fail_delete):
            failed = self.store.archive(7)
        self.assertFalse(failed["ok"])
        pending = self.store.storage()["pending_archive"]
        self.assertTrue(pending["pending"])
        self.assertTrue(pending["file_exists"])
        self.assertTrue(self.store.configure(max_bytes=0)["pending_cleanup"])
        self.assertIsNotNone(self.store.get_request("vacuum"))

        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("VACUUM")

        self.store = AuditStore(self.path)
        resumed_status = self.store.storage()["pending_archive"]
        self.assertTrue(resumed_status["pending"])
        self.assertTrue(self.store.configure(max_bytes=0)["pending_cleanup"])
        self.assertIsNotNone(self.store.get_request("vacuum"))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT audit_identity FROM requests WHERE id=?", ("vacuum",)).fetchone()[0], identity)
        resumed = self.store.archive(7)
        self.assertTrue(resumed["ok"])
        self.assertIsNone(self.store.get_request("vacuum"))
        self.assertFalse(self.store.storage()["pending_archive"]["pending"])
    def test_missing_archive_file_releases_claim_before_regenerating(self):
        old = time.time() - 10 * 86400
        self.store.record_request(self.record("missing-file", old))
        original = self.store._run_direct
        writes = 0

        def fail_first_delete(callback, fallback=None, write=False, dropped=False, on_commit=None):
            nonlocal writes
            if write:
                writes += 1
                if writes == 3:
                    raise sqlite3.OperationalError("synthetic archive delete failure")
            return original(callback, fallback, write, dropped, on_commit)

        with patch.object(self.store, "_run_direct", side_effect=fail_first_delete):
            failed = self.store.archive(7)
        self.assertFalse(failed["ok"])
        pending = self.store.storage()["pending_archive"]
        self.assertTrue(pending["pending"])
        self.assertTrue(pending["file_exists"])
        old_file = next((self.path.parent / "archives").glob("audit-*.jsonl"))
        old_name = old_file.name
        old_file.unlink()
        resumed = self.store.archive(7)
        self.assertTrue(resumed["ok"])
        self.assertNotEqual(resumed["file"], old_name)
        self.assertTrue((self.path.parent / "archives" / resumed["file"]).is_file())
        self.assertIsNone(self.store.get_request("missing-file"))
    def test_archive_delete_matches_exported_timestamp(self):
        old = time.time() - 10 * 86400
        self.store.record_request(self.record("reused", old))
        with closing(sqlite3.connect(self.path)) as db:
            old_identity = db.execute(
                "SELECT audit_identity FROM requests WHERE id=?", ("reused",)).fetchone()[0]
        new_started = old
        real_replace = os.replace

        def rotate_after_export(source, target):
            real_replace(source, target)
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute(
                    "SELECT model,profile,credential,outcome,status_code,payload,logical_bytes,client_ip,duration_ms,api_key "
                    "FROM requests WHERE id=?", ("reused",)).fetchone()
                db.execute("DELETE FROM requests WHERE id=?", ("reused",))
                db.execute("DELETE FROM ingest WHERE id=?", ("reused",))
                db.execute(
                    "INSERT INTO requests(id,started_at,model,profile,credential,outcome,status_code,payload,logical_bytes,client_ip,duration_ms,api_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("reused", new_started, *row),
                )
                db.commit()

        with patch("app.audit_store.os.replace", side_effect=rotate_after_export):
            result = self.store.archive(7)

        self.assertTrue(result["ok"])
        archive = self.path.parent / "archives" / result["file"]
        self.assertEqual(json.loads(archive.read_text(encoding="utf-8"))["started_at"], old)
        with closing(sqlite3.connect(self.path)) as db:
            replacement_started, replacement_identity = db.execute(
                "SELECT started_at,audit_identity FROM requests WHERE id=?", ("reused",)).fetchone()
            self.assertEqual(replacement_started, new_started)
            self.assertNotEqual(replacement_identity, old_identity)
            self.assertEqual(json.loads(db.execute("SELECT payload FROM requests WHERE id=?", ("reused",)).fetchone()[0]),
                             json.loads(archive.read_text(encoding="utf-8"))["payload"])


    def test_cleanup_is_deferred_while_archive_holds_rows(self):
        old = time.time() - 10 * 86400
        self.store.record_request(self.record("archive-lock", old))
        cleanup_results = []
        real_replace = os.replace

        def replace_and_cleanup(source, target):
            real_replace(source, target)
            cleanup_results.append(self.store._enqueue_cleanup(force=True, wait=True))

        with patch.object(self.store, "_prune", side_effect=AssertionError("cleanup interleaved")), \
                patch("app.audit_store.os.replace", side_effect=replace_and_cleanup):
            result = self.store.archive(7)
        self.assertTrue(result["ok"])
        self.assertEqual(len(cleanup_results), 1)
        self.assertTrue(cleanup_results[0]["cleanup_deferred"])
        self.assertIsNone(self.store.get_request("archive-lock"))

    def test_failed_maintenance_thread_start_closes_writer(self):
        existing = {thread.ident for thread in threading.enumerate() if thread.name == "audit-writer"}
        path = self.path.parent / "maintenance-start-failure.sqlite3"
        real_start = threading.Thread.start
        calls = 0

        def start(thread):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("synthetic thread limit")
            return real_start(thread)

        store = AuditStore(path)
        with patch.object(threading.Thread, "start", autospec=True, side_effect=start):
            with self.assertRaisesRegex(RuntimeError, "synthetic thread limit"):
                store._ensure_started()
        self.assertEqual({thread.ident for thread in threading.enumerate() if thread.name == "audit-writer"}, existing)

    def test_read_fallback_before_writer_start_does_not_create_threads(self):
        with patch.object(self.store, "_open_read", return_value=None), \
                patch("app.audit_store.threading.Thread") as thread:
            status = self.store.storage()
        self.assertIsInstance(status["logical_bytes"], int)
        thread.assert_not_called()
        self.store.close()
        self.assertTrue(self.store._closed)

    def test_archive_empty_window_is_a_noop_without_a_file(self):
        self.store.record_request(self.record("fresh", time.time()))
        result = self.store.archive(7)
        self.assertTrue(result["ok"])
        self.assertEqual(result["archived_requests"], 0)
        self.assertIsNone(result["file"])
        self.assertFalse((self.path.parent / "archives").exists())

    def test_archive_rejects_invalid_windows(self):
        for days in (0, -1, 3651, 1.5, "30", True):
            with self.assertRaises(ValueError):
                self.store.archive(days)

    def test_storage_reports_reclaimable_bytes(self):
        storage = self.store.storage()
        self.assertIn("reclaimable_bytes", storage)
        self.assertGreaterEqual(storage["reclaimable_bytes"], 0)
        self.assertGreater(storage["page_count"], 0)
        for _ in range(50):
            self.store.record_request(self.record(f"bulk-{_}", time.time()))
        self.store.clear("details")
        self.assertGreater(self.store.storage()["reclaimable_bytes"], 0)


class AuditStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "private" / "audit.sqlite3"
        self.store = AuditStore(self.path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def record(self, id="r1", **values):
        return {"id": id, **self.store.ticket(), "started_at": time.time(),
                "public_model": "test-model", "upstream_model": "upstream-model",
                "profile": "test-profile", "credential": "account-fingerprint",
                "protocol": "chat", "status_code": 200, "outcome": "success",
                **values}

    def test_growth_results_reopen_with_only_public_fields(self):
        private = "private-fixture-account"
        self.store.event("admin", "growth.result", {
            "id": private, "source": "manual_batch", "operation": "chain", "outcome": "pending",
            "task_code": private, "credential": private, "upstream_body": private, "title": private,
            "before": {"current": 0, "target": 3, "uid": private}, "after": {"current": True, "target": 3},
            "credit": 2, "energy": -1, "restricted": private})
        self.store.event("runtime", "growth.result", {
            "source": private, "operation": private, "outcome": private, "task_code": "skill_1",
            "before": {"current": 1, "target": 2**54}, "after": {"current": 0.5, "target": 1}})
        self.store.close()
        self.store = AuditStore(self.path)
        manual, = self.store.list_records("admin")["items"]
        self.assertNotIn(private, str(manual))
        self.assertEqual(manual["details"], {"source": "manual_batch", "operation": "chain", "outcome": "pending",
                                             "task_code": "other", "before": {"current": 0, "target": 3}})
        runtime, = self.store.list_records("runtime")["items"]
        self.assertEqual(runtime["details"], {"task_code": "skill_1"})

    def test_zero_and_unknown_are_distinct_and_no_double_count(self):
        self.assertTrue(self.store.record_request(self.record())['ok'])
        self.store.record_request(self.record("r2", input_tokens=10, output_tokens=5,
                                             total_tokens=15, cache_read_tokens=8,
                                             reasoning_tokens=3, credit=0))
        first = self.store.get_request("r1")
        self.assertIsNone(first["credit"])
        self.assertIsNone(first["total_tokens"])
        summary = self.store.dashboard()["summary"]
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["credit"], 0)
        self.assertEqual(summary["credit_known"], 1)
        self.assertEqual(summary["total_tokens"], 15)
        self.assertEqual(summary["cache_read_tokens"], 8)
        self.assertEqual(summary["reasoning_tokens"], 3)
        self.assertIsNone(self.store.get_request("r2")["first_token_ms"])

    def test_dedup_survives_clear_details_and_restart(self):
        record = self.record()
        self.store.record_request(record)
        self.store.clear("details")
        self.assertIsNone(self.store.get_request("r1"))
        self.store.close()
        self.store = AuditStore(self.path)
        self.assertEqual(self.store.record_request(record)["reason"], "duplicate")
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)
        self.assertEqual(self.store.storage()["ingest_count"], 1)

    def test_inflight_details_clear_keeps_only_aggregate(self):
        pending = self.record("pending")
        self.store.clear("details")
        result = self.store.record_request(pending)
        self.assertTrue(result["recorded"])
        self.assertFalse(result["details"])
        self.assertIsNone(self.store.get_request("pending"))
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)
        self.store.record_request(self.record("new"))
        self.assertIsNotNone(self.store.get_request("new"))

    def test_epoch_only_compatibility_clear_watermark(self):
        pending = self.record("pending")
        pending.pop("detail_generation")
        self.store.clear()
        self.store.record_request(pending)
        self.assertIsNone(self.store.get_request("pending"))
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)

    def test_all_clear_rejects_old_inflight_and_advances_epoch(self):
        pending = self.record()
        self.store.record_request(self.record("before"))
        result = self.store.clear("all")
        self.assertEqual(result["epoch"], pending["epoch"] + 1)
        self.assertEqual(self.store.record_request(pending)["reason"], "stale_epoch")
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 0)
        self.assertEqual(self.store.storage()["ingest_count"], 0)
        self.store.record_request(self.record("r1"))
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)

    def test_all_dimensions_and_periods_persist_without_details(self):
        self.store.record_request(self.record(input_tokens=0))
        self.store.clear("details")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            for table in ("stats_hourly", "stats_daily", "stats_totals"):
                rows = db.execute(f"SELECT dimension,payload FROM {table}").fetchall()
                self.assertEqual({r[0] for r in rows}, {"global", "model", "profile", "credential"})
                self.assertTrue(all(json.loads(r[1])["requests"] == 1 for r in rows))

    def test_atomic_rollback_and_visible_failure(self):
        with patch.object(self.store, "_aggregate", side_effect=sqlite3.OperationalError("sensitive-secret")):
            result = self.store.record_request(self.record())
        self.assertFalse(result["ok"])
        self.assertIsNone(self.store.get_request("r1"))
        health = self.store.storage()
        self.assertTrue(health["degraded"])
        self.assertEqual(health["failure_count"], 1)
        self.assertEqual(health["dropped_records"], 1)
        self.assertEqual(health["last_error"], "OperationalError")
        self.assertEqual(health["ingest_count"], 0)
        self.assertTrue(self.store.record_request(self.record())["recorded"])
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)

    def test_sqlite_busy_has_bounded_wait_and_no_partial_ingest(self):
        record = self.record()
        with closing(sqlite3.connect(self.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            result = self.store.record_request(record)
            elapsed = time.monotonic() - start
        self.assertFalse(result["ok"])
        self.assertLess(elapsed, 1.5)
        self.assertEqual(self.store.storage()["ingest_count"], 0)
        self.assertTrue(self.store.storage()["degraded"])

    def test_pending_writer_job_times_out_and_is_cancelled(self):
        path = Path(self.temp.name) / "private" / "timeout.sqlite3"
        with patch.object(AuditStore, "WRITE_QUEUE_SIZE", 2), \
                patch.object(AuditStore, "WRITE_WAIT_TIMEOUT_SECONDS", 0.05):
            store = AuditStore(path)
        entered, release = threading.Event(), threading.Event()
        store.WRITE_WAIT_TIMEOUT_SECONDS = 0.05
        original = store._run_direct
        first_result, second_result = [], []

        def delayed(callback, *args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return original(callback, *args, **kwargs)

        try:
            with patch.object(store, "_run_direct", side_effect=delayed):
                first = threading.Thread(target=lambda: first_result.append(
                    store.record_request(self.record("first"))))
                second = threading.Thread(target=lambda: second_result.append(
                    store.record_request(self.record("second"))))
                first.start()
                self.assertTrue(entered.wait(1))
                second.start()
                second.join(1)
                self.assertFalse(second.is_alive())
                self.assertFalse(second_result[0]["ok"])
                release.set()
                first.join(2)
            store.drain()
            self.assertTrue(first_result[0]["recorded"])
            self.assertIsNone(store.get_request("second"))
            health = store.storage()
            self.assertGreaterEqual(health["queue_timeout_count"], 1)
            self.assertEqual(health["dropped_records"], 1)
        finally:
            release.set()
            store.close()

    def test_writer_queue_serializes_without_dropping_normal_contention(self):
        entered, release = threading.Event(), threading.Event()
        original = self.store._run_direct
        calls = 0

        def delayed(callback, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                self.assertTrue(release.wait(2))
            return original(callback, *args, **kwargs)

        first_result, second_result = [], []
        first = threading.Thread(target=lambda: first_result.append(
            self.store.record_request(self.record("first"))))
        second = None
        try:
            with patch.object(self.store, "_run_direct", side_effect=delayed):
                first.start()
                self.assertTrue(entered.wait(1))
                second = threading.Thread(target=lambda: second_result.append(
                    self.store.record_request(self.record("second"))))
                second.start()
                self.assertTrue(second.is_alive())
        finally:
            release.set()
            first.join(2)
            if second is not None:
                second.join(2)

        self.assertFalse(first.is_alive())
        self.assertIsNotNone(second)
        self.assertFalse(second.is_alive())
        self.assertTrue(first_result[0]["recorded"])
        self.assertTrue(second_result[0]["recorded"])
        health = self.store.storage()
        self.assertFalse(health["degraded"])
        self.assertEqual(health["dropped_records"], 0)
    def test_transient_fault_degrades_only_within_window(self):
        with patch.object(self.store, "_aggregate", side_effect=sqlite3.OperationalError("boom")):
            self.assertFalse(self.store.record_request(self.record())["ok"])
        health = self.store.storage()
        self.assertTrue(health["degraded"])
        self.assertEqual(health["recent_failures"], 1)
        self.assertEqual(health["failure_count"], 1)
        self.assertGreater(health["last_failure_at"], 0)
        # 窗口之外：横幅消失，但终身计数与最近异常仍如实保留。
        self.store.failure_events = [time.monotonic() - 25 * 3600]
        health = self.store.storage()
        self.assertFalse(health["degraded"])
        self.assertEqual(health["recent_failures"], 0)
        self.assertEqual(health["failure_count"], 1)
        self.assertEqual(health["dropped_records"], 1)
        self.assertEqual(health["last_error"], "OperationalError")

    def test_reads_do_not_queue_behind_write_transactions(self):
        # The WebUI fires parallel dashboard/log/storage reads while inference
        # writes run; reads take a WAL snapshot, never the write lock.
        for i in range(3):
            self.assertTrue(self.store.record_request(
                self.record(f"r{i}", started_at=time.time() - i, duration_ms=100 + i))["recorded"])
        entered, release = threading.Event(), threading.Event()
        original = self.store._run_direct
        writer_result = []

        def delayed(callback, *args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return original(callback, *args, **kwargs)

        writer = threading.Thread(target=lambda: writer_result.append(
            self.store.record_request(self.record("pending"))))
        try:
            with patch.object(self.store, "_run_direct", side_effect=delayed):
                writer.start()
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.store.ticket()["epoch"], 0)
                self.assertEqual(self.store.dashboard(30)["summary"]["requests"], 3)
                self.assertEqual(self.store.get_request("r0")["id"], "r0")
                self.assertEqual(len(self.store.list_records("request", 10)["items"]), 3)
                self.assertFalse(self.store.storage()["degraded"])
        finally:
            release.set()
            writer.join(2)

        self.assertFalse(writer.is_alive())
        self.assertTrue(writer_result[0]["recorded"])
        # Writers and readers share no lock; a fresh record commits immediately.
        self.assertTrue(self.store.record_request(
            self.record("w0", started_at=time.time()))["recorded"])
        self.assertFalse(self.store.storage()["degraded"])
    def test_stale_read_cannot_rewind_epoch_cache(self):
        record = self.record("fresh")
        record.pop("epoch")
        stale = self.store._open_read()
        self.assertIsNotNone(stale)
        stale.execute("BEGIN")
        self.assertEqual(stale.execute("SELECT epoch FROM state").fetchone()[0], 0)
        try:
            self.assertTrue(self.store.clear("all")["ok"])
            self.assertEqual(self.store._epoch, 1)
            with patch.object(self.store, "_open_read", return_value=stale):
                self.assertEqual(self.store.ticket()["epoch"], 1)
            self.assertEqual(self.store._epoch, 1)
            self.assertTrue(self.store.record_request(record)["recorded"])
        finally:
            stale.close()

    def test_dashboard_view_storm_does_not_drop_traffic_records(self):
        # Regression: parallel dashboard queries used to steal the 250ms write
        # lock budget of live traffic and latch a day of false storage alarms.
        now = time.time()
        payload = json.dumps({"id": "seed", "duration_ms": 5})
        # Fixture setup must not compete with the writer's one-second SQL deadline.
        with closing(sqlite3.connect(self.path)) as fixture:
            fixture.executemany(
                "INSERT INTO requests(id,started_at,model,profile,credential,outcome,status_code,"
                "payload,logical_bytes,client_ip,duration_ms,api_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ((f"s{i}", now - i, "m", "p", "c", "success", 200, payload, 64, None, 5.0, None)
                 for i in range(20_000)))
            fixture.commit()
        self.assertEqual(self.store.storage()["request_count"], 20_000)

        def traffic(tag):
            dropped = 0
            for i in range(20):
                result = self.store.record_request(self.record(f"{tag}{i}", started_at=time.time()))
                if not result["ok"] or not result["recorded"]:
                    dropped += 1
            return dropped

        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            futures = [pool.submit(self.store.dashboard, 30),
                       pool.submit(self.store.dashboard, 1, "hour"),
                       pool.submit(self.store.storage), pool.submit(traffic, "a"),
                       pool.submit(traffic, "b")]
            dashboards = [futures[0].result(), futures[1].result()]
            snapshot = futures[2].result()
            dropped = futures[3].result() + futures[4].result()
        self.assertIsNone(dashboards[0].get("degraded"))
        self.assertIsNone(dashboards[1].get("degraded"))
        self.assertFalse(snapshot["degraded"], snapshot)
        self.assertEqual(dropped, 0)
        health = self.store.storage()
        self.assertFalse(health["degraded"], health)
        self.assertEqual(health["dropped_records"], 0)
        self.assertEqual(self.assert_accounting()[1], 20_040)

    def test_v3_duration_column_backfills_and_p95_uses_covered_index(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "audit.sqlite3"
            store = AuditStore(path)
            base = time.time() - 3 * 86400
            for i in range(5):
                self.assertTrue(store.record_request(
                    self.record(f"r{i}", started_at=base + i, duration_ms=100 + i))["recorded"])
            store.close()
            with closing(sqlite3.connect(str(path))) as db:
                db.execute("DROP INDEX requests_duration")
                db.execute("ALTER TABLE requests DROP COLUMN duration_ms")
                db.execute("PRAGMA user_version=3")
                db.commit()
            migrated = AuditStore(path)
            try:
                with closing(sqlite3.connect(str(path))) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                    rows = [r[0] for r in db.execute("SELECT duration_ms FROM requests ORDER BY id").fetchall()]
                self.assertEqual(rows, [100.0, 101.0, 102.0, 103.0, 104.0])
                with closing(migrated._open_read()) as plan_conn:
                    plan = plan_conn.execute(
                        "EXPLAIN QUERY PLAN SELECT duration_ms FROM requests WHERE started_at>=? AND started_at<=?",
                        (0, time.time())).fetchall()
                self.assertIn("COVERING INDEX requests_duration", plan[0][3])
                summary = migrated.dashboard(30)["summary"]
                self.assertEqual(summary["requests"], 5)
                self.assertEqual(summary["p95_duration_ms"], 104)
            finally:
                migrated.close()
    def test_v1_ingest_table_migrates_with_backfilled_timestamps(self):
        """Migrate v1 ingest timestamps and indexes while preserving retained deduplication."""
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "audit.sqlite3"
            with closing(sqlite3.connect(str(path))) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE ingest (id TEXT PRIMARY KEY, kind TEXT NOT NULL)")  # Legacy schema
                db.execute("INSERT INTO ingest VALUES('legacy-req', 'request')")
                db.execute("PRAGMA user_version=1")
                db.execute("COMMIT")
            store = AuditStore(path)
            try:
                with closing(sqlite3.connect(str(path))) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                    columns = [row[1] for row in db.execute("PRAGMA table_info(ingest)").fetchall()]
                    self.assertIn("created_at", columns)
                    self.assertGreater(db.execute(
                        "SELECT created_at FROM ingest WHERE id='legacy-req'").fetchone()[0], 0)
                self.assertTrue(store.record_request(self.record("fresh"))["recorded"])
                self.assertEqual(store.record_request(self.record("legacy-req"))["reason"], "duplicate")
            finally:
                store.close()

    def test_concurrent_duplicate_ingest_exactly_once(self):
        record = self.record()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(self.store.record_request, [record] * 20))
        self.assertEqual(sum(result["recorded"] for result in results), 1)
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)

    def test_concurrent_request_and_event_writes_are_serialized(self):
        def submit(index):
            request = self.record(f"parallel-{index}")
            request_result = self.store.record_request(request)
            event_result = self.store.event("runtime", "parallel", {"event_id": f"event-{index}"})
            return request_result, event_result

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
            results = list(executor.map(submit, range(64)))
        self.assertTrue(all(request["recorded"] and event["recorded"] for request, event in results))
        self.store.drain()
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 64)
        self.assertEqual(len(self.store.list_records("runtime", limit=100)["items"]), 64)
        self.assertEqual(self.store.storage()["dropped_records"], 0)

    def test_queue_full_is_visible_and_close_drains_accepted_jobs(self):
        path = Path(self.temp.name) / "private" / "queued.sqlite3"
        with patch.object(AuditStore, "WRITE_QUEUE_SIZE", 1):
            store = AuditStore(path)
        first_started = threading.Event()
        release = threading.Event()
        original = store._run_direct

        def delayed(callback, *args, **kwargs):
            if not first_started.is_set():
                first_started.set()
                release.wait(timeout=2)
            return original(callback, *args, **kwargs)

        first_result = []
        second_result = []
        with patch.object(store, "_run_direct", side_effect=delayed):
            first = threading.Thread(target=lambda: first_result.append(
                store.record_request(self.record("first"))))
            first.start()
            self.assertTrue(first_started.wait(1))
            second = threading.Thread(target=lambda: second_result.append(
                store.record_request(self.record("second"))))
            second.start()
            deadline = time.monotonic() + 1
            while store._write_queue.qsize() < 1 and time.monotonic() < deadline:
                time.sleep(0.001)
            self.assertEqual(store._write_queue.qsize(), 1)
            full = store.record_request(self.record("full"))
            self.assertFalse(full["ok"])
            closer = threading.Thread(target=store.close)
            second_closer = threading.Thread(target=store.close)
            closer.start()
            second_closer.start()
            release.set()
            first.join(2)
            second.join(2)
            closer.join(2)
            second_closer.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertFalse(second_closer.is_alive())
        self.assertTrue(first_result[0]["recorded"])
        self.assertTrue(second_result[0]["recorded"])
        health = store.storage()
        self.assertTrue(health["write_queue_closed"])
        self.assertGreaterEqual(health["queue_full_count"], 1)
        after_close = store.record_request(self.record("closed"))
        self.assertFalse(after_close["ok"])
        self.assertGreaterEqual(store.storage()["queue_closed_count"], 1)

        reopened = AuditStore(path)
        try:
            self.assertEqual(reopened.dashboard()["summary"]["requests"], 2)
        finally:
            reopened.close()


    def test_writer_close_does_not_block_on_full_queue(self):
        path = Path(self.temp.name) / "private" / "writer-close.sqlite3"
        with patch.object(AuditStore, "WRITE_QUEUE_SIZE", 1):
            store = AuditStore(path)
        entered = threading.Event()
        queue_full = threading.Event()
        release = threading.Event()
        close_returned = threading.Event()
        original = store._run_direct
        close_threads = []

        def delayed(callback, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                self.assertTrue(queue_full.wait(2))
                close_threads.append(threading.current_thread().name)
                store.close()
                close_returned.set()
                self.assertTrue(release.wait(2))
            return original(callback, *args, **kwargs)

        first_result, second_result = [], []
        first = threading.Thread(target=lambda: first_result.append(
            store.record_request(self.record("writer-first"))))
        second = threading.Thread(target=lambda: second_result.append(
            store.record_request(self.record("writer-second"))))
        try:
            with patch.object(store, "_run_direct", side_effect=delayed):
                first.start()
                self.assertTrue(entered.wait(1))
                second.start()
                deadline = time.monotonic() + 1
                while store._write_queue.qsize() < 1 and time.monotonic() < deadline:
                    time.sleep(0.001)
                self.assertEqual(store._write_queue.qsize(), 1)
                queue_full.set()
                self.assertTrue(close_returned.wait(1))
                release.set()
            first.join(2)
            second.join(2)
        finally:
            release.set()
            first.join(2)
            second.join(2)
            store.close()

        self.assertEqual(close_threads, ["audit-writer"])
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertTrue(first_result[0]["recorded"])
        self.assertTrue(second_result[0]["recorded"])
        reopened = AuditStore(path)
        try:
            self.assertEqual(reopened.dashboard()["summary"]["requests"], 2)
        finally:
            reopened.close()


    def test_writer_close_races_empty_queue_stop_decision(self):
        entered = threading.Event()
        release_work = threading.Event()
        join_entered = threading.Event()
        release_join = threading.Event()
        finish_done = threading.Event()
        original_run_direct = self.store._run_direct
        original_join_maintenance = self.store._join_maintenance
        original_finish_close = self.store._finish_close
        result = []

        def delayed_run(callback, *args, **kwargs):
            entered.set()
            self.assertTrue(release_work.wait(2))
            return original_run_direct(callback, *args, **kwargs)

        def delayed_join():
            join_entered.set()
            self.assertTrue(release_join.wait(2))
            original_join_maintenance()

        def observed_finish():
            original_finish_close()
            finish_done.set()

        writer = threading.Thread(target=lambda: result.append(
            self.store.record_request(self.record("close-race"))))
        closer = threading.Thread(target=self.store.close)
        try:
            with patch.object(self.store, "_run_direct", side_effect=delayed_run), \
                    patch.object(self.store, "_join_maintenance", side_effect=delayed_join), \
                    patch.object(self.store, "_finish_close", side_effect=observed_finish):
                writer.start()
                self.assertTrue(entered.wait(1))
                closer.start()
                self.assertTrue(join_entered.wait(1))
                release_work.set()
                self.assertTrue(finish_done.wait(2))
                release_join.set()
            writer.join(2)
            closer.join(2)
        finally:
            release_work.set()
            release_join.set()
            writer.join(2)
            closer.join(2)

        self.assertFalse(writer.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(result[0]["recorded"])
        drainer = threading.Thread(target=self.store.drain, daemon=True)
        drainer.start()
        drainer.join(1)
        drained = not drainer.is_alive()
        empty = self.store._write_queue.empty()
        if not drained:
            while True:
                try:
                    self.store._write_queue.get_nowait()
                except queue.Empty:
                    break
                else:
                    self.store._write_queue.task_done()
            drainer.join(1)
        self.assertTrue(drained)
        self.assertTrue(empty)
    def test_cleanup_scheduler_runs_without_storage_write(self):
        self.assertTrue(self.store.configure(max_bytes=0)["ok"])
        cleaned = threading.Event()
        threads = []
        original = self.store._prune

        def observed_prune(*args, **kwargs):
            threads.append(threading.current_thread().name)
            result = original(*args, **kwargs)
            cleaned.set()
            return result

        with patch.object(self.store, "_prune", side_effect=observed_prune):
            self.assertTrue(self.store.record_request(self.record())["recorded"])
            self.assertTrue(cleaned.wait(2))
            self.assertEqual(threads, ["audit-writer"])
        self.store.drain()
        self.assertEqual(self.store.storage()["logical_bytes"], 0)

    def test_storage_is_read_only_and_preserves_diagnostics(self):
        self.assertTrue(self.store.record_request(self.record())["recorded"])
        with patch.object(self.store, "_run", side_effect=AssertionError("storage queued a write")), \
                patch.object(self.store, "_prune", side_effect=AssertionError("storage pruned")):
            status = self.store.storage()
        self.assertGreater(status["logical_bytes"], 0)
        self.assertFalse(status["pending_cleanup"])
        self.assertIn("failure_count", status)
        self.assertIn("write_queue_capacity", status)
        self.assertEqual(status["write_queue_wait_timeout_seconds"], self.store.WRITE_WAIT_TIMEOUT_SECONDS)

    def test_logical_budget_and_retention_never_delete_aggregate(self):
        self.store.configure(max_bytes=0)
        self.store.record_request(self.record())
        self.store._enqueue_cleanup(force=True, wait=True)
        self.assertIsNone(self.store.get_request("r1"))
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)
        self.assertEqual(self.store.storage()["logical_bytes"], 0)
        self.store.configure(max_bytes=100000)
        self.store.record_request(self.record("old", started_at=time.time() - 31 * 86400))
        self.assertIsNone(self.store.get_request("old"))
        self.store._enqueue_cleanup(force=True, wait=True)
        self.assertEqual(self.store.dashboard(90)["summary"]["requests"], 2)
        # Deduplication expires with request details rather than blocking IDs permanently.
        self.assertTrue(self.store.record_request(self.record("old"))["recorded"])
        health = self.store.storage()
        for name in ("db_bytes", "wal_bytes", "shm_bytes"):
            self.assertIsInstance(health[name], int)
        self.assertGreater(health["db_bytes"], 0)

    def test_permissions_and_symlink_refusal(self):
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        for suffix in ("-wal", "-shm"):
            self.assertEqual(stat.S_IMODE(Path(str(self.path) + suffix).stat().st_mode), 0o600)
        link = Path(self.temp.name) / "link"
        link.symlink_to(self.path.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            AuditStore(link / "new.sqlite3")
        file_link = self.path.parent / "linked.sqlite3"
        file_link.symlink_to(self.path)
        with self.assertRaises(ValueError):
            AuditStore(file_link)
        target = self.path.parent / "sidecar.sqlite3"
        Path(str(target) + "-wal").symlink_to(self.path)
        with self.assertRaises(ValueError):
            AuditStore(target)

    def test_existing_corrupt_or_future_schema_is_not_reset(self):
        corrupt = self.path.parent / "corrupt.sqlite3"
        corrupt.write_bytes(b"not-a-sqlite-database")
        with self.assertRaises(sqlite3.DatabaseError):
            AuditStore(corrupt)
        self.assertEqual(corrupt.read_bytes(), b"not-a-sqlite-database")
        future = self.path.parent / "future.sqlite3"
        with closing(sqlite3.connect(future)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaises(ValueError):
            AuditStore(future)
        with closing(sqlite3.connect(future)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 999)

    def test_whitelist_excludes_bodies_tokens_and_unbounded_attempts(self):
        secret = "sk-synthetic-secret"
        self.store.record_request(self.record(token=secret, body=secret, headers={"Authorization": secret},
                                             error_code=secret,
                                             attempts=[{"stage": "send", "body": secret, "token": secret,
                                                        "error_code": secret, "status_code": 429}] * 100))
        record = self.store.get_request("r1")
        self.assertNotIn(secret, json.dumps(record))
        self.assertNotIn("body", record)
        self.assertLessEqual(len(record["attempts"]), 32)
        self.assertIsNone(record["error_code"])
        self.store.event("admin", "credential_upload", {"body": secret, "session": secret, "token": secret,
                                                        "status_code": 200, "event_id": "evt1"})
        self.assertNotIn(secret, json.dumps(self.store.list_records("admin")))
        self.store.clear("details")
        self.assertEqual(self.store.event("admin", "credential_upload", {"event_id": "evt1"})["reason"], "duplicate")

    def test_credit_changes_keep_signed_deltas_and_filter_by_account_and_type(self):
        self.store.event("credit", "credit.income", {"credential": "a" * 64, "delta": 500.0, "balance": 530,
                                                     "source": "体验积分", "package_code": "trial",
                                                     "expires_at": 2e9, "token": "secret-token"})
        self.store.event("credit", "credit.consume", {"credential": "b" * 64, "delta": -70.5, "balance": 30,
                                                      "source": "Bearer sk-leak"})
        income, consume = sorted(self.store.list_records("credit")["items"], key=lambda item: item["action"])[::-1]
        self.assertEqual(income["details"], {"credential": "a" * 64, "package_code": "trial", "source": "体验积分",
                                             "delta": 500.0, "balance": 530, "expires_at": 2e9})
        self.assertEqual(consume["details"]["delta"], -70.5)
        self.assertNotIn("source", consume["details"])
        by_account = self.store.list_records("credit", credential="b" * 64)["items"]
        self.assertEqual([item["action"] for item in by_account], ["credit.consume"])
        self.assertEqual([item["action"] for item in self.store.list_records("credit", type="income")["items"]],
                         ["credit.income"])
        self.assertEqual(self.store.list_records("admin")["items"], [])
        with self.assertRaises(ValueError):
            self.store.list_records("credit", type="refund")

    def test_event_tickets_cannot_revive_cleared_details(self):
        pending = {"event_id": "pending-event", **self.store.ticket()}
        self.store.clear("details")
        self.assertEqual(self.store.event("runtime", "finished", pending)["reason"], "details_cleared")
        self.assertEqual(self.store.list_records("runtime")["items"], [])
        self.store.clear("all")
        self.assertEqual(self.store.event("runtime", "finished", pending)["reason"], "stale_epoch")
        self.assertEqual(self.store.storage()["ingest_count"], 0)

    def test_cursor_filters_and_search(self):
        for index in range(5):
            self.store.record_request(self.record(f"r{index}", started_at=time.time(),
                                                 outcome="error" if index % 2 else "success"))
        first = self.store.list_records(limit=2)
        second = self.store.list_records(limit=2, cursor=first["next_cursor"])
        third = self.store.list_records(limit=2, cursor=second["next_cursor"])
        ids = [r["id"] for page in (first, second, third) for r in page["items"]]
        self.assertEqual(len(set(ids)), 5)
        self.assertFalse(third["has_more"])
        self.assertEqual(len(self.store.list_records(status="error")["items"]), 2)
        self.assertEqual(len(self.store.list_records(search="test-model")["items"]), 5)
        self.assertEqual(len(self.store.list_records(search="%'")["items"]), 0)
        with self.assertRaises(ValueError):
            self.store.list_records(cursor="garbage")

    def test_idle_expiry_removes_details_without_changing_totals(self):
        now = time.time()
        self.store.record_request(self.record(started_at=now, attempts=[{"stage": "send"}]))
        self.store.event("runtime", "test_event")
        with patch("app.audit_store.time.time", return_value=now + 31 * 86400):
            self.store._enqueue_cleanup(force=True, wait=True)
            self.assertEqual(self.store.list_records()["items"], [])
            self.assertEqual(self.store.list_records("runtime")["items"], [])
            self.assertEqual(self.store.storage()["logical_bytes"], 0)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)
            total = db.execute("SELECT payload FROM stats_totals WHERE dimension='global'").fetchone()[0]
            self.assertEqual(json.loads(total)["requests"], 1)

    def test_cleanup_failure_is_separate_from_record_transaction(self):
        self.store._ensure_started()
        self.store._maintenance_stop.set()
        self.store._maintenance_thread.join()
        self.assertTrue(self.store.configure(max_bytes=0)["ok"])
        self.assertTrue(self.store.record_request(self.record())["recorded"])
        with patch.object(self.store, "_prune", side_effect=sqlite3.OperationalError("synthetic")):
            cleanup = self.store._enqueue_cleanup(force=True, wait=True)
        self.assertFalse(cleanup["ok"])
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 1)
        self.assertEqual(self.store.storage()["ingest_count"], 1)
        health = self.store.storage()
        self.assertTrue(health["degraded"])
        self.assertEqual(health["last_error"], "OperationalError")

    def test_configure_failure_does_not_publish_settings(self):
        original = self.store.max_bytes
        with patch.object(self.store, "_prune", side_effect=sqlite3.OperationalError("synthetic")):
            self.assertFalse(self.store.configure(max_bytes=0)["ok"])
        self.assertEqual(self.store.max_bytes, original)
        self.assertTrue(self.store.configure(preview_limit=0)["ok"])
        self.store.record_request(self.record(attempts=[{"stage": "send"}]))
        self.assertEqual(self.store.get_request("r1")["attempts"], [])

    def test_budget_evicts_oldest_across_event_and_request_details(self):
        now = time.time()
        self.store.record_request(self.record("old", started_at=now - 2))
        self.store.event("runtime", "event")
        self.store.record_request(self.record("new", started_at=now + 1))
        with closing(sqlite3.connect(self.path)) as db:
            newest_cost = db.execute("SELECT logical_bytes FROM requests WHERE id='new'").fetchone()[0]
        self.store.configure(max_bytes=newest_cost)
        self.assertIsNotNone(self.store.get_request("new"))
        self.assertIsNone(self.store.get_request("old"))
        self.assertEqual(self.store.list_records("runtime")["items"], [])
        self.assertEqual(self.store.storage()["logical_bytes"], newest_cost)

    def assert_accounting(self):
        with closing(sqlite3.connect(self.path)) as db:
            actual = db.execute("SELECT logical_bytes,request_count,event_count,ingest_count FROM detail_accounting").fetchone()
            expected = db.execute("SELECT COALESCE((SELECT SUM(logical_bytes) FROM requests),0)+COALESCE((SELECT SUM(logical_bytes) FROM events),0),(SELECT COUNT(*) FROM requests),(SELECT COUNT(*) FROM events),(SELECT COUNT(*) FROM ingest)").fetchone()
            self.assertEqual(actual, expected)
        return actual

    def aggregate_snapshot(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {table: db.execute(f"SELECT * FROM {table} ORDER BY bucket,dimension,dimension_key").fetchall()
                    for table in ("stats_hourly", "stats_daily", "stats_totals")}

    def test_accounting_triggers_rollback_clear_and_restart(self):
        self.store.record_request(self.record(attempts=[{"stage": "send"}] * 32))
        self.store.event("admin", "test", {"id": "evt"})
        before = self.assert_accounting()
        self.store.max_bytes = 0
        prune = self.store._prune
        def fail_after_cleanup():
            prune(max_bytes=0)
            raise sqlite3.OperationalError("synthetic")
        with patch.object(self.store, "_prune", side_effect=fail_after_cleanup):
            self.assertFalse(self.store._enqueue_cleanup(force=True, wait=True)["ok"])
        self.assertEqual(self.assert_accounting(), before)
        self.store.close()
        self.store = AuditStore(self.path)
        self.assertEqual(self.assert_accounting(), before)
        self.store.clear("details")
        self.assertEqual(self.assert_accounting(), (0, 0, 0, 2))
        self.store.clear("all")
        self.assertEqual(self.assert_accounting(), (0, 0, 0, 0))

    def test_legacy_v1_accounting_bootstrap_is_once_and_preserves_data(self):
        self.store.record_request(self.record(attempts=[{"stage": "send"}]))
        self.store.event("runtime", "test", {"id": "evt"})
        expected = self.assert_accounting()
        aggregates = self.aggregate_snapshot()
        self.store.close()
        # Recreate the exact pre-accounting v1 layout, only in this temp DB.
        with closing(sqlite3.connect(self.path)) as db:
            names = db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
            for (name,) in names:
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute("DROP TABLE detail_accounting")
            db.commit()
        self.store = AuditStore(self.path)
        self.assertEqual(self.assert_accounting(), expected)
        self.assertEqual(self.aggregate_snapshot(), aggregates)
        self.assertEqual(self.store.record_request(self.record())["reason"], "duplicate")
        self.store.close()
        statements = []
        connect = sqlite3.connect
        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch("app.audit_store.sqlite3.connect", side_effect=traced_connect):
            self.store = AuditStore(self.path)
        self.assertFalse(any("SUM(" in sql.upper() for sql in statements))
        self.assertEqual(self.assert_accounting(), expected)

    def test_large_budget_reduction_commits_bounded_batches_and_preserves_stats(self):
        count = _CLEANUP_BATCH * 4 + 5
        for index in range(count):
            self.assertTrue(self.store.record_request(self.record(
                f"r{index}", input_tokens=0 if index % 2 else None,
                attempts=[{"stage": "send"}] * 4))["ok"])
            if index % 8 == 0:
                self.assertTrue(self.store.event("runtime", "test", {"id": f"evt{index}"})["ok"])
        aggregates = self.aggregate_snapshot()
        before = self.assert_accounting()
        result = self.store.configure(max_bytes=0)
        self.assertTrue(result["ok"])
        self.assertTrue(result["pending_cleanup"])
        self.assertEqual(self.store.max_bytes, 0)
        after = self.assert_accounting()
        self.assertGreater(before[1] + before[2], after[1] + after[2])
        self.assertLessEqual(before[1] + before[2] - after[1] - after[2], _CLEANUP_BATCH)
        # Target and counters survive restart; callers reapply configured limits.
        self.store.close()
        self.store = AuditStore(self.path, max_bytes=0)
        remaining = after[1] + after[2]
        for _ in range(count):
            self.store._enqueue_cleanup(force=True, wait=True)
            health = self.store.storage()
            current = health["request_count"] + health["event_count"]
            self.assertLess(current, remaining)
            self.assertLessEqual(remaining - current, _CLEANUP_BATCH)
            self.assertFalse(health["degraded"])
            self.assertEqual(health["dropped_records"], 0)
            remaining = current
            if not health["pending_cleanup"]:
                break
        else:
            self.fail("incremental cleanup did not converge")
        self.assertEqual(health["logical_bytes"], 0)
        self.assertEqual(self.aggregate_snapshot(), aggregates)
        self.assertEqual(self.assert_accounting(), (0, 0, 0, before[3]))
        self.assertEqual(self.store.record_request(self.record("r0"))["reason"], "duplicate")
        self.assertTrue(self.store.record_request(self.record("new", input_tokens=0))["ok"])
        summary = self.store.dashboard()["summary"]
        self.assertEqual(summary["requests"], count + 1)
        self.assertEqual(summary["input_tokens_known"], count // 2 + 1)
        self.assertEqual(summary["input_tokens"], 0)
        self.assertIsNone(summary["credit"])
        self.assertFalse(self.store.storage()["degraded"])

    def test_incremental_retention_hides_expired_details_and_preserves_stats(self):
        count = _CLEANUP_BATCH * 4 + 1
        now = time.time()
        for index in range(count):
            self.assertTrue(self.store.record_request(self.record(
                f"r{index}", started_at=now - 2 * 86400,
                attempts=[{"stage": "send"}]))["ok"])
        aggregates = self.aggregate_snapshot()
        configured = self.store.configure(retention_days=1)
        self.assertTrue(configured["ok"])
        self.assertTrue(configured["pending_cleanup"])
        self.assertEqual(self.store.list_records()["items"], [])
        self.assertIsNone(self.store.get_request(f"r{count - 1}"))
        for _ in range(count):
            self.store._enqueue_cleanup(force=True, wait=True)
            health = self.store.storage()
            if not health["pending_cleanup"]:
                break
        self.assertFalse(health["pending_cleanup"])
        # Deduplication expires with details without affecting aggregate statistics.
        self.assertEqual(self.assert_accounting(), (0, 0, 0, 0))
        self.assertEqual(self.aggregate_snapshot(), aggregates)
        self.assertFalse(health["degraded"])

    def test_capacity_headroom_avoids_eviction_on_every_full_budget_write(self):
        for index in range(100):
            self.assertTrue(self.store.record_request(self.record(f"r{index:04d}"))["ok"])
        budget = self.store.storage()["logical_bytes"]
        self.assertTrue(self.store.configure(max_bytes=budget)["ok"])
        self.assertTrue(self.store.record_request(self.record("r0100"))["ok"])
        self.store._enqueue_cleanup(force=True, wait=True)
        first = self.store.storage()
        self.assertLess(first["request_count"], 99)
        self.assertLessEqual(first["logical_bytes"], budget)
        with patch.object(self.store, "_oldest", wraps=self.store._oldest) as oldest:
            for index in range(101, 105):
                self.assertTrue(self.store.record_request(self.record(f"r{index:04d}"))["ok"])
            # Below budget, only indexed retention probes, not capacity scans.
            self.assertTrue(all(call.args and call.args[0] is not None for call in oldest.call_args_list))
        final = self.store.storage()
        self.assertEqual(final["request_count"], first["request_count"] + 4)
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 105)
        self.assert_accounting()

    def test_cleanup_time_slice_commits_progress_instead_of_rolling_back(self):
        for index in range(20):
            self.assertTrue(self.store.record_request(self.record(f"r{index}"))["ok"])
        aggregates = self.aggregate_snapshot()
        db = self.store._db
        clock = time.monotonic
        class SlowDeleteConnection:
            elapsed = 0
            def __getattr__(self, name):
                return getattr(db, name)
            def execute(self, sql, *args):
                result = db.execute(sql, *args)
                if sql.startswith("DELETE FROM requests WHERE id="):
                    self.elapsed += 0.02  # Simulate 20ms per indexed deletion.
                return result
        proxy = SlowDeleteConnection()
        self.store._db = proxy
        try:
            with patch("app.audit_store.time.monotonic", side_effect=lambda: clock() + proxy.elapsed):
                result = self.store.configure(max_bytes=0)
        finally:
            self.store._db = db
        self.assertTrue(result["ok"])
        self.assertTrue(result["pending_cleanup"])
        remaining = self.assert_accounting()[1]
        self.assertGreater(remaining, 0)
        self.assertLess(remaining, 20)
        self.assertLessEqual(20 - remaining, 3)
        self.assertEqual(self.store.max_bytes, 0)
        self.store._enqueue_cleanup(force=True, wait=True)
        health = self.store.storage()
        self.assertFalse(health["pending_cleanup"])
        self.assertFalse(health["degraded"])
        self.assertEqual(health["logical_bytes"], 0)
        self.assertEqual(self.aggregate_snapshot(), aggregates)

    def test_sql_deadline_still_interrupts_and_rolls_back(self):
        def expensive_cleanup(*args, **kwargs):
            self.store._db.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n").fetchone()
        self.store._ensure_started()
        self.store._maintenance_stop.set()
        self.store._maintenance_thread.join()
        start = time.monotonic()
        with patch.object(self.store, "_prune", side_effect=expensive_cleanup):
            self.assertFalse(self.store.configure(max_bytes=0)["ok"])
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(self.assert_accounting(), (0, 0, 0, 0))
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 0)
        health = self.store.storage()
        self.assertEqual(health["dropped_records"], 0)
        self.assertEqual(health["last_error"], "OperationalError")
        self.assertEqual(health["sql_deadline_ms"], 1000)

    def test_normal_write_work_does_not_scale_with_detail_population(self):
        # Count VM progress callbacks as a deterministic small benchmark, while
        # preserving the real deadline callback. Wall times are diagnostic only.
        samples = []
        self.store._ensure_started()
        self.store._maintenance_stop.set()
        self.store._join_maintenance()
        statements = []
        db = self.store._db
        class CountingConnection:
            steps = 0
            def __getattr__(self, name):
                return getattr(db, name)
            def set_progress_handler(self, callback, interval):
                def counted():
                    self.steps += 1
                    return callback()
                # Finer sampling avoids 1000-opcode quantization at this scale;
                # it checks the production deadline more often, never less.
                db.set_progress_handler(counted if callback else None, min(interval, 100))
        proxy = CountingConnection()
        stamp = time.time()
        for population in (100, 10000):
            # Synthetic details avoid measuring fixture aggregation/setup. Their
            # accounting still exercises the production triggers.
            with closing(sqlite3.connect(self.path)) as fixture:
                first = samples[-1][0] if samples else 0
                for index in range(first, population):
                    fixture.execute(
                        "INSERT INTO requests(id,started_at,model,profile,credential,outcome,status_code,payload,logical_bytes) VALUES(?,?,?,?,?,?,?,?,?)",
                        (f"seed{index}", stamp, None, None, None, "success", 200, "{}", 256))
                    fixture.execute("INSERT INTO events(id,started_at,kind,action,payload,logical_bytes) VALUES(?,?,?,?,?,?)", (
                        f"event{index}", stamp, "runtime", "test", "{}", 128))
                fixture.commit()
            proxy.steps = 0
            statements.clear()
            self.store._db = proxy
            db.set_trace_callback(statements.append)
            start = time.monotonic()
            try:
                for index in range(20):
                    self.assertTrue(self.store.record_request(self.record(f"measured{population}-{index}"))["ok"])
                    self.assertTrue(self.store.event("runtime", "measured")["ok"])
            finally:
                db.set_trace_callback(None)
                self.store._db = db
            samples.append((population, proxy.steps, time.monotonic() - start))
            for sql in statements:
                normalized = sql.upper()
                self.assertNotIn("SUM(", normalized)
                self.assertNotIn(" OVER ", normalized)
                self.assertNotIn("NOT IN", normalized)
            for table in ("requests", "events"):
                for where, args in (("", ()), (" WHERE started_at<?", (stamp - 86400,))):
                    plan = db.execute(f"EXPLAIN QUERY PLAN SELECT started_at,id,logical_bytes FROM {table}{where} ORDER BY started_at,id LIMIT ?", (*args, _CLEANUP_BATCH)).fetchall()
                    description = " ".join(row[3] for row in plan)
                    self.assertIn(f"{table}_time", description)
                    self.assertNotIn("TEMP B-TREE", description)
        self.assertLessEqual(samples[1][1], samples[0][1] * 1.2 + 2, samples)
        self.assertEqual(self.store.dashboard()["summary"]["requests"], 40)
        self.assertFalse(self.store.storage()["degraded"])
        accounting = self.assert_accounting()
        print("\naudit write benchmark (population/table, VM callbacks/100 opcodes, seconds/40 writes):", samples)
        aggregates = self.aggregate_snapshot()
        remaining = accounting[1] + accounting[2]
        durations = []
        start = time.monotonic()
        result = self.store.configure(max_bytes=0)
        durations.append(time.monotonic() - start)
        self.assertTrue(result["ok"])
        self.assertTrue(result["pending_cleanup"])
        for _ in range(remaining):
            start = time.monotonic()
            self.store._enqueue_cleanup(force=True, wait=True)
            health = self.store.storage()
            durations.append(time.monotonic() - start)
            current = health["request_count"] + health["event_count"]
            self.assertLess(current, remaining)
            self.assertFalse(health["degraded"])
            remaining = current
            if not health["pending_cleanup"]:
                break
        self.assertFalse(health["pending_cleanup"])
        self.assertEqual(self.assert_accounting()[:3], (0, 0, 0))
        self.assertEqual(self.aggregate_snapshot(), aggregates)
        print("audit reduction benchmark (calls, max seconds/call, total seconds):",
              (len(durations), max(durations), sum(durations)))

    def test_closed_store_degrades_instead_of_throwing(self):
        record = self.record()
        self.store.close()
        self.store.close()
        self.assertFalse(self.store.record_request(record)["ok"])
        self.assertTrue(self.store.storage()["degraded"])

    def test_client_ip_and_agent_are_sanitized_persisted_and_filterable(self):
        good = self.record(id="meta-1", client_ip="2001:db8::1", user_agent="synthetic-agent/1.2")
        self.assertTrue(self.store.record_request(good)["ok"])
        dirty = self.record(id="meta-2", client_ip="fe80::1%eth0",
                            user_agent="evil\nBearer sk-secret\r\nX")
        self.assertTrue(self.store.record_request(dirty)["ok"])
        items = {item["id"]: item for item in self.store.list_records()["items"]}
        self.assertEqual(items["meta-1"]["client_ip"], "2001:db8::1")
        self.assertEqual(items["meta-1"]["user_agent"], "synthetic-agent/1.2")
        self.assertIsNone(items["meta-2"]["client_ip"])
        self.assertIsNone(items["meta-2"]["user_agent"])
        self.assertEqual(self.store.list_records(client_ip="2001:db8::1")["items"][0]["id"], "meta-1")
        self.assertEqual(self.store.list_records(client_ip="198.51.100.1")["items"], [])

    def test_v4_database_gains_api_key_without_losing_rows(self):
        legacy_path = Path(self.temp.name) / "private" / "v4.sqlite3"
        raw = sqlite3.connect(legacy_path)
        with raw:
            raw.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL,"
                        " detail_generation INTEGER NOT NULL, cleared_at REAL NOT NULL)")
            raw.execute("INSERT INTO state VALUES(1,0,0,0)")
            raw.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, started_at REAL NOT NULL, model TEXT,"
                        " profile TEXT, credential TEXT, outcome TEXT, status_code INTEGER,"
                        " payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL)")
            raw.execute(
                "INSERT INTO requests VALUES('legacy-1', ?, 'm', NULL, NULL, 'success', 200, ?, 128)",
                (time.time(), json.dumps({"id": "legacy-1", "model": "m", "outcome": "success",
                                          "status_code": 200, "attempts": []})))
            raw.execute("PRAGMA user_version=4")
        raw.close()
        reopened = AuditStore(legacy_path)
        self.addCleanup(reopened.close)
        self.assertIn("client_ip",
                      [c[1] for c in reopened._db.execute("PRAGMA table_info(requests)")])
        indexes = [row[1] for row in reopened._db.execute("PRAGMA index_list(requests)")]
        self.assertIn("requests_client", indexes)
        self.assertIn("api_key", [c[1] for c in reopened._db.execute("PRAGMA table_info(requests)")])
        items = reopened.list_records()["items"]
        self.assertEqual([item["id"] for item in items], ["legacy-1"])
        self.assertIsNone(items[0].get("client_ip"))
        self.assertTrue(reopened.record_request(
            {"id": "meta-3", **reopened.ticket(), "started_at": time.time(),
             "public_model": "test-model", "client_ip": "203.0.113.9",
             "protocol": "chat", "status_code": 200, "outcome": "success"})["ok"])
        self.assertEqual(reopened.list_records(client_ip="203.0.113.9")["items"][0]["id"], "meta-3")
        accounting = reopened._db.execute("SELECT request_count FROM detail_accounting").fetchone()[0]
        raw_count = reopened._db.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        self.assertEqual(accounting, raw_count)


    def test_v5_database_backfills_persistent_archive_identity(self):
        path = Path(self.temp.name) / "private" / "schema5.sqlite3"
        old = time.time() - 10 * 86400
        payload = json.dumps({"id": "legacy-request", "duration_ms": 10})
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, detail_generation INTEGER NOT NULL, cleared_at REAL NOT NULL)")
            db.execute("INSERT INTO state VALUES(1,0,0,0)")
            db.execute("CREATE TABLE ingest (id TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at REAL NOT NULL)")
            db.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, started_at REAL NOT NULL, model TEXT, profile TEXT, credential TEXT, outcome TEXT, status_code INTEGER, payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL)")
            db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, started_at REAL NOT NULL, kind TEXT NOT NULL, action TEXT, payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL)")
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?)",
                       ("legacy-request", old, "m", "p", "c", "success", 200, payload, 256))
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
                       ("legacy-event", old, "runtime", "old", "{}", 128))
            db.execute("PRAGMA user_version=5")
            db.commit()
        store = AuditStore(path)
        try:
            request_identity, event_identity = store._db.execute(
                "SELECT audit_identity FROM requests UNION ALL SELECT audit_identity FROM events"
            ).fetchall()
            self.assertIsNotNone(request_identity[0])
            self.assertIsNotNone(event_identity[0])
            self.assertNotEqual(request_identity[0], event_identity[0])
            self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            result = store.archive(7)
            self.assertTrue(result["ok"])
            self.assertEqual(result["archived_requests"], 1)
            self.assertEqual(result["archived_events"], 1)
            self.assertIsNone(store.get_request("legacy-request"))
            self.assertEqual(store.list_records("runtime")["items"], [])
        finally:
            store.close()

    def test_schema6_rowid_archive_claim_is_reset_without_deleting_details(self):
        path = Path(self.temp.name) / "private" / "schema6.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, detail_generation INTEGER NOT NULL, cleared_at REAL NOT NULL)")
            db.execute("INSERT INTO state VALUES(1,0,0,0)")
            db.execute("CREATE TABLE ingest (id TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at REAL NOT NULL)")
            db.execute("CREATE TABLE requests (id TEXT PRIMARY KEY, started_at REAL NOT NULL, model TEXT, profile TEXT, credential TEXT, outcome TEXT, status_code INTEGER, payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL, client_ip TEXT, duration_ms REAL, api_key TEXT)")
            db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, started_at REAL NOT NULL, kind TEXT NOT NULL, action TEXT, payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL)")
            db.execute("CREATE TABLE audit_row_identity (identity INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, source_rowid INTEGER NOT NULL, UNIQUE(kind,source_rowid))")
            db.execute("CREATE TABLE audit_archive_jobs (id INTEGER PRIMARY KEY CHECK(id=1), claim TEXT NOT NULL UNIQUE, filename TEXT NOT NULL, cutoff REAL NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL)")
            db.execute("CREATE TABLE audit_archive_items (claim TEXT NOT NULL, kind TEXT NOT NULL, identity INTEGER NOT NULL, source_rowid INTEGER NOT NULL, PRIMARY KEY(claim,kind,identity))")
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("schema6-request", time.time() - 10 * 86400, "m", "p", "c", "success", 200, "{}", 256, None, 10.0, None))
            rowid = db.execute("SELECT rowid FROM requests WHERE id='schema6-request'").fetchone()[0]
            db.execute("INSERT INTO audit_row_identity(kind,source_rowid) VALUES('request',?)", (rowid,))
            identity = db.execute("SELECT identity FROM audit_row_identity").fetchone()[0]
            db.execute("INSERT INTO audit_archive_jobs VALUES(1,'legacy-claim','audit-legacy.jsonl',0,'exported',?)", (time.time(),))
            db.execute("INSERT INTO audit_archive_items VALUES('legacy-claim','request',?,?)", (identity, rowid))
            db.execute("PRAGMA user_version=6")
            db.commit()
        store = AuditStore(path)
        try:
            self.assertIsNotNone(store.get_request("schema6-request"))
            self.assertFalse(store.storage()["pending_archive"]["pending"])
            self.assertIsNone(store._db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='audit_row_identity'").fetchone())
            columns = {row[1] for row in store._db.execute("PRAGMA table_info(audit_archive_items)")}
            self.assertNotIn("source_rowid", columns)
            self.assertIsNotNone(store._db.execute(
                "SELECT audit_identity FROM requests WHERE id='schema6-request'").fetchone()[0])
        finally:
            store.close()

    def test_archive_identity_backfill_runs_only_for_missing_identity(self):
        path = Path(self.temp.name) / "private" / "identity-migration.sqlite3"
        store = AuditStore(path)
        store.record_request(self.record("identity-seed"))
        store.close()

        original = AuditStore._backfill_archive_identity
        calls = []

        def counted(instance):
            calls.append(1)
            return original(instance)

        with patch.object(AuditStore, "_backfill_archive_identity", counted):
            reopened = AuditStore(path)
            reopened.close()
        self.assertEqual(calls, [])

        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE requests SET audit_identity=NULL WHERE id='identity-seed'")
            db.commit()
        calls.clear()
        with patch.object(AuditStore, "_backfill_archive_identity", counted):
            repaired = AuditStore(path)
            repaired.close()
        self.assertEqual(calls, [1])

        calls.clear()
        with patch.object(AuditStore, "_backfill_archive_identity", counted):
            reopened = AuditStore(path)
            reopened.close()
        self.assertEqual(calls, [])
    def test_attempts_are_stored_once_in_the_request_payload(self):
        attempts = [{"stage": "upstream_attempt", "profile": "p"}, {"stage": "upstream_http", "status_code": 200}]
        self.assertTrue(self.store.record_request(self.record(attempts=attempts))["recorded"])
        with closing(sqlite3.connect(self.path)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("attempts", tables)
            payload, logical_bytes = db.execute("SELECT payload,logical_bytes FROM requests").fetchone()
        self.assertEqual(logical_bytes, len(payload.encode()) + 256)
        self.assertEqual(self.store.get_request("r1")["attempts"], attempts)
        self.assertEqual(self.store.list_records()["items"][0]["attempts"], attempts)
        self.assert_accounting()
        self.store.clear("details")
        self.assertEqual(self.assert_accounting(), (0, 0, 0, 1))

    def legacy_attempts_database(self, path, count=3):
        """Build the pre-change layout: a per-row attempts table, its delete cascade and double-counted bytes."""
        store = AuditStore(path)
        for index in range(count):
            self.assertTrue(store.record_request(self.record(
                f"legacy-{index}", started_at=time.time() - index,
                attempts=[{"stage": "upstream_attempt", "profile": "p"},
                          {"stage": "upstream_http", "status_code": 200}]))["recorded"])
        store.close()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE attempts (request_id TEXT NOT NULL, ordinal INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(request_id,ordinal))")
            db.execute("DROP TRIGGER audit_requests_delete")
            db.execute("CREATE TRIGGER audit_requests_delete AFTER DELETE ON requests BEGIN UPDATE detail_accounting SET logical_bytes=logical_bytes-OLD.logical_bytes,request_count=request_count-1 WHERE id=1; DELETE FROM attempts WHERE request_id=OLD.id; END")
            for request_id, payload in db.execute("SELECT id,payload FROM requests").fetchall():
                attempts = json.loads(payload)["attempts"]
                for ordinal, attempt in enumerate(attempts):
                    db.execute("INSERT INTO attempts VALUES(?,?,?)", (request_id, ordinal, json.dumps(attempt)))
                db.execute("UPDATE requests SET logical_bytes=? WHERE id=?", (
                    len(payload.encode()) + sum(len(json.dumps(a).encode()) + 32 for a in attempts) + 256,
                    request_id))
            db.commit()

    def test_legacy_attempts_table_is_dropped_and_bytes_recounted(self):
        path = Path(self.temp.name) / "private" / "legacy-attempts.sqlite3"
        self.legacy_attempts_database(path)
        with closing(sqlite3.connect(path)) as db:
            doubled = db.execute("SELECT SUM(logical_bytes) FROM requests").fetchone()[0]
        store = AuditStore(path)
        self.addCleanup(store.close)
        with closing(sqlite3.connect(path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='attempts'").fetchone())
            self.assertNotIn("attempts", db.execute(
                "SELECT sql FROM sqlite_master WHERE name='audit_requests_delete'").fetchone()[0])
            for payload, logical_bytes in db.execute("SELECT payload,logical_bytes FROM requests"):
                self.assertEqual(logical_bytes, len(payload.encode()) + 256)
            fixed = db.execute("SELECT SUM(logical_bytes) FROM requests").fetchone()[0]
            self.assertLess(fixed, doubled)
            self.assertEqual(db.execute("SELECT logical_bytes,request_count FROM detail_accounting").fetchone(),
                             (fixed, 3))
        self.assertEqual(len(store.get_request("legacy-0")["attempts"]), 2)
        # Deletes through the rebuilt trigger keep the accounting exact.
        self.assertTrue(store.record_request(self.record("fresh"))["recorded"])
        store.configure(max_bytes=0)
        store.storage()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT logical_bytes,request_count FROM detail_accounting").fetchone(), (0, 0))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_attempts_migration_is_idempotent_and_leaves_clear_working(self):
        path = Path(self.temp.name) / "private" / "legacy-attempts.sqlite3"
        self.legacy_attempts_database(path, count=2)
        AuditStore(path).close()
        statements = []
        connect = sqlite3.connect
        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch("app.audit_store.sqlite3.connect", side_effect=traced_connect):
            store = AuditStore(path)
        self.addCleanup(store.close)
        self.assertFalse(any("UPDATE requests SET logical_bytes" in sql for sql in statements), statements)
        with closing(sqlite3.connect(path)) as db:
            expected = db.execute("SELECT SUM(logical_bytes) FROM requests").fetchone()[0]
            self.assertEqual(db.execute("SELECT logical_bytes FROM detail_accounting").fetchone()[0], expected)
        self.assertTrue(store.clear("details")["ok"])
        self.assertEqual(store.storage()["logical_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
