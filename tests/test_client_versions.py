#!/usr/bin/env python3
"""Client version config validation, local overrides, GitHub sync and admin API."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

import copy
import json
import tempfile
import time
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from app import admin_account, client_profiles, client_versions
from app.admin_api import install_admin
from app.auth_oauth import OAuthManager
from app.client_versions import (
    CLIENT_IDS,
    DEFAULT_PATH,
    MAX_CONFIG_BYTES,
    REMOTE_URL,
    ClientVersionError,
    ClientVersionStore,
    ClientVersionSync,
    _segment,
    compare_versions,
    load_defaults,
    parse_config_bytes,
    validate_config,
)
from app.control_store import ControlStore
from app.updates import REPOSITORY_URL
from tests.admin_session import fast_password_hash, login as session_login

DEFAULTS = {
    "schema": 1,
    "clients": {
        "cn-cli": {"cli_version": "2.191.1"},
        "intl-cli": {"cli_version": "2.191.1"},
        "cn-work": {"client_version": "5.13.1", "cli_version": "2.185.0"},
        "intl-work": {"client_version": "5.12.5", "cli_version": "2.181.0"},
    },
}


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return path


class ConfigValidationTests(unittest.TestCase):
    def test_tracked_defaults_keep_current_versions(self):
        self.assertTrue(DEFAULT_PATH.is_file())
        self.assertEqual(client_versions.OVERRIDE_FILENAME, "client_versions.local.json")
        self.assertEqual(DEFAULT_PATH.name, "client_versions.json")
        self.assertNotEqual(client_versions.OVERRIDE_FILENAME, DEFAULT_PATH.name)
        self.assertEqual(load_defaults(), DEFAULTS)
        self.assertEqual(tuple(DEFAULTS["clients"]), CLIENT_IDS)

    def test_strict_config_rejects_unknown_and_malformed_shapes(self):
        cases = [
            ([], "JSON 对象"),
            ({"schema": 2, "clients": DEFAULTS["clients"]}, "schema"),
            ({"schema": True, "clients": DEFAULTS["clients"]}, "schema"),
            ({"schema": 1, "clients": DEFAULTS["clients"], "extra": 1}, "未知字段"),
            ({"schema": 1}, "clients"),
            ({"schema": 1, "clients": {**DEFAULTS["clients"], "other": {"cli_version": "1.0.0"}}},
             "未知客户端"),
            ({"schema": 1, "clients": {**DEFAULTS["clients"],
                                       "cn-cli": {"cli_version": "1.0.0", "client_version": "2.0.0"}}},
             "未知字段"),
            ({"schema": 1, "clients": {"cn-cli": {"cli_version": "1.0.0"}}}, "缺少客户端"),
            ({"schema": 1, "clients": {**DEFAULTS["clients"], "cn-work": {"client_version": "5.0.0"}}},
             "缺少 cli_version"),
            ({"schema": 1, "clients": {**DEFAULTS["clients"], "cn-cli": {}}}, "缺少 cli_version"),
        ]
        for payload, message in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ClientVersionError) as raised:
                    validate_config(payload)
                self.assertIn(message, str(raised.exception))

    def test_version_values_are_bounded_ascii_dotted_strings(self):
        bad_versions = ["", "1", "v1.2.3", "1.2 3", "1.2\n", "a.b", "1..2", "1.2.3;rm",
                        "2.beta", "2.191.rc1", "2.191.1-rc1", "1.2.3-alpha",
                        123, None, "1." + "1" * 64]
        for value in bad_versions:
            payload = copy.deepcopy(DEFAULTS)
            payload["clients"]["cn-cli"]["cli_version"] = value
            with self.subTest(value=value):
                with self.assertRaises(ClientVersionError) as raised:
                    validate_config(payload, label="测试配置")
                self.assertIn("测试配置", str(raised.exception))
                self.assertIn("版本号格式无效", str(raised.exception))

    def test_partial_override_allows_subsets_but_not_empty_client_objects(self):
        partial = {"schema": 1, "clients": {"cn-cli": {"cli_version": "2.0.0"}}}
        self.assertEqual(validate_config(partial, partial=True), partial)
        partial_field = {"schema": 1, "clients": {"cn-work": {"client_version": "5.0.0"}}}
        self.assertEqual(validate_config(partial_field, partial=True), partial_field)
        with self.assertRaises(ClientVersionError):
            validate_config({"schema": 1, "clients": {"cn-cli": {}}}, partial=True)

    def test_parse_rejects_bad_json_duplicates_constants_and_oversize(self):
        for raw, message in [(b"\xff", "不是有效 JSON"), (b"{", "不是有效 JSON"),
                             (b'{"schema":1,"schema":1,"clients":{}}', "不是有效 JSON"),
                             (b'{"schema":NaN,"clients":{}}', "不是有效 JSON"),
                             (b" " * (MAX_CONFIG_BYTES + 1), "超过大小限制")]:
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(ClientVersionError) as raised:
                    parse_config_bytes(raw)
                self.assertIn(message, str(raised.exception))

    def test_numeric_dotted_comparison(self):
        self.assertEqual(compare_versions("2.191.1", "2.191.1"), 0)
        self.assertEqual(compare_versions("2.1", "2.1.0"), 0)
        self.assertGreater(compare_versions("2.191.10", "2.191.9"), 0)
        self.assertGreater(compare_versions("5.10.0", "5.9.9"), 0)
        self.assertLess(compare_versions("5.12.5", "5.13.1"), 0)
        self.assertEqual(_segment("abc"), (0, "abc"))
        self.assertEqual(_segment(""), (0, ""))
        self.assertEqual(_segment(None), (0, ""))
        self.assertEqual(_segment("12.rc"), (12, ".rc"))
        self.assertNotEqual(compare_versions("2.beta", "2.191.1"), 0)
        self.assertEqual(compare_versions(None, ""), 0)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.defaults_path = write_json(self.root / "client_versions.json", DEFAULTS)
        self.override_path = self.root / "data" / "client_versions.local.json"
        self.store = ClientVersionStore(defaults_path=self.defaults_path,
                                        override_path=self.override_path)

    def test_effective_merge_and_per_client_override_isolation(self):
        self.assertEqual(self.store.effective(), DEFAULTS)
        defaults_before = self.defaults_path.read_bytes()
        self.store.update_client("cn-work", {"client_version": "5.14.0", "cli_version": "2.186.0"})
        effective = self.store.effective()
        self.assertEqual(effective["clients"]["cn-work"],
                         {"client_version": "5.14.0", "cli_version": "2.186.0"})
        for client_id in ("cn-cli", "intl-cli", "intl-work"):
            self.assertEqual(effective["clients"][client_id], DEFAULTS["clients"][client_id])
        self.assertEqual(json.loads(self.override_path.read_text(encoding="utf-8")),
                         {"schema": 1, "clients": {
                             "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"}}})
        self.store.update_client("cn-cli", {"cli_version": "2.192.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {
            "cn-cli": {"cli_version": "2.192.0"},
            "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"},
        })
        self.assertEqual(self.store.effective()["clients"]["intl-cli"], {"cli_version": "2.191.1"})
        self.assertEqual(self.defaults_path.read_bytes(), defaults_before)
        self.assertEqual(self.store.defaults(), DEFAULTS)

    def test_invalid_updates_leave_no_files(self):
        with self.assertRaises(ClientVersionError):
            self.store.update_client("unknown", {"cli_version": "1.0.0"})
        with self.assertRaises(ClientVersionError):
            self.store.update_client("cn-work", {"client_version": "5.0.0"})
        with self.assertRaises(ClientVersionError):
            self.store.update_client("cn-cli", {"cli_version": "bad"})
        self.assertFalse(self.override_path.exists())
        self.assertEqual(self.store.effective(), DEFAULTS)

    def test_atomic_replace_failure_keeps_previous_config(self):
        self.store.update_client("cn-cli", {"cli_version": "2.192.0"})
        before = self.override_path.read_bytes()
        effective_before = self.store.effective()
        with patch.object(client_versions.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(ClientVersionError) as raised:
                self.store.update_client("intl-work", {"client_version": "5.13.0", "cli_version": "2.182.0"})
        self.assertIn("无法写入", str(raised.exception))
        self.assertEqual(self.override_path.read_bytes(), before)
        self.assertEqual(self.store.effective(), effective_before)
        self.assertEqual(list(self.override_path.parent.glob(".client_versions.*")), [])
        self.store.update_client("intl-work", {"client_version": "5.13.0", "cli_version": "2.182.0"})
        self.assertEqual(self.store.effective()["clients"]["intl-work"]["client_version"], "5.13.0")

    def test_corrupt_override_falls_back_and_blocks_writes(self):
        self.override_path.parent.mkdir(parents=True)
        self.override_path.write_text("{bad", encoding="utf-8")
        store = ClientVersionStore(defaults_path=self.defaults_path,
                                   override_path=self.override_path)
        self.assertIn("不是有效 JSON", store.override_error)
        self.assertEqual(store.effective(), DEFAULTS)
        before = self.override_path.read_bytes()
        with self.assertRaises(ClientVersionError) as raised:
            store.update_client("cn-cli", {"cli_version": "2.192.0"})
        self.assertIn("覆盖配置无效", str(raised.exception))
        self.assertEqual(self.override_path.read_bytes(), before)

    def test_external_override_changes_are_loaded_and_preserved(self):
        self.store.update_client("cn-cli", {"cli_version": "2.192.0"})
        write_json(self.override_path, {"schema": 1, "clients": {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"}}})
        self.assertIsNone(self.store.override_error)
        self.assertEqual(self.store.effective()["clients"]["intl-work"],
                         {"client_version": "5.13.0", "cli_version": "2.182.0"})
        self.store.update_client("cn-work", {"client_version": "5.14.0", "cli_version": "2.186.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
            "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"},
        })

    def test_corrupt_override_recovers_after_fix_or_delete(self):
        self.override_path.parent.mkdir(parents=True)
        self.override_path.write_text("{bad", encoding="utf-8")
        store = ClientVersionStore(defaults_path=self.defaults_path,
                                   override_path=self.override_path)
        self.assertIn("不是有效 JSON", store.override_error)
        write_json(self.override_path, {"schema": 1, "clients": {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"}}})
        self.assertIsNone(store.override_error)
        self.assertEqual(store.effective()["clients"]["intl-work"],
                         {"client_version": "5.13.0", "cli_version": "2.182.0"})
        store.update_client("cn-cli", {"cli_version": "2.192.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
            "cn-cli": {"cli_version": "2.192.0"},
        })
        self.override_path.write_text("{bad", encoding="utf-8")
        self.assertIn("不是有效 JSON", store.override_error)
        self.override_path.unlink()
        self.assertIsNone(store.override_error)
        self.assertEqual(store.effective(), DEFAULTS)
        store.update_client("cn-cli", {"cli_version": "2.193.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {"cn-cli": {"cli_version": "2.193.0"}})

    def test_concurrent_stores_preserve_fields_across_workers(self):
        updates = {
            "cn-cli": {"cli_version": "2.192.0"},
            "intl-cli": {"cli_version": "2.193.0"},
            "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"},
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
        }
        barrier = threading.Barrier(len(updates))
        errors = []
        def run(client_id, fields):
            store = ClientVersionStore(defaults_path=self.defaults_path,
                                       override_path=self.override_path)
            try:
                barrier.wait(timeout=5)
                store.update_client(client_id, fields)
            except Exception as error:  # pragma: no cover - asserted below
                errors.append(error)
        threads = [threading.Thread(target=run, args=item) for item in updates.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], updates)
        self.assertTrue((self.override_path.parent / client_versions.LOCK_FILENAME).is_file())
        self.assertEqual(list(self.override_path.parent.glob(".client_versions.*")), [])

    def test_concurrent_client_updates_are_all_preserved(self):
        updates = {
            "cn-cli": {"cli_version": "2.192.0"},
            "intl-cli": {"cli_version": "2.193.0"},
            "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"},
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
        }
        errors = []
        threads = []
        for client_id, fields in updates.items():
            def run(cid=client_id, values=fields):
                try:
                    self.store.update_client(cid, values)
                except Exception as error:  # pragma: no cover - asserted below
                    errors.append(error)
            threads.append(threading.Thread(target=run))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        effective = self.store.effective()
        for client_id, fields in updates.items():
            self.assertEqual(effective["clients"][client_id], fields)
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], updates)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.defaults_path = write_json(self.root / "defaults.json", DEFAULTS)
        self.override_path = self.root / "data" / "client_versions.local.json"
        self.now = 1000.0
        self.requests = []
        self.status = 200
        self.body = None
        self.payload = copy.deepcopy(DEFAULTS)
        self.audit = Mock()
        self.config = {"audit_store": self.audit}
        self.store = ClientVersionStore(defaults_path=self.defaults_path,
                                        override_path=self.override_path)

    def handler(self, request):
        self.requests.append(request)
        if self.body is not None:
            return httpx.Response(self.status, content=self.body)
        return httpx.Response(self.status, json=self.payload)

    def service(self, **kwargs):
        return ClientVersionSync(self.config, store=self.store,
                                 transport=httpx.MockTransport(kwargs.pop("handler", self.handler)),
                                 clock=lambda: self.now, **kwargs)

    def remote(self):
        self.payload = copy.deepcopy(DEFAULTS)
        return self.payload

    def test_check_reports_newer_and_older_differences_per_client(self):
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        remote["clients"]["cn-work"] = {"client_version": "5.12.5", "cli_version": "2.181.0"}
        remote["clients"]["intl-work"] = {"client_version": "5.13.0", "cli_version": "2.182.0"}
        service = self.service(version="1.0.0")
        initial = service.view()
        self.assertEqual((initial["checked_at"], initial["error"], initial["update_available"]),
                         (None, None, False))
        self.assertTrue(all(row["status"] == "unchecked" and row["remote"] is None
                            for row in initial["clients"]))
        view = service.check(force=True)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual((request.method, str(request.url)), ("GET", REMOTE_URL))
        self.assertEqual(request.headers["accept"], "application/json")
        self.assertIn("codebuddy2api/1.0.0", request.headers["user-agent"])
        self.assertEqual(view["checked_at"], self.now)
        self.assertIsNone(view["error"])
        self.assertTrue(view["update_available"])
        self.assertEqual(view["repository"], REPOSITORY_URL)
        self.assertEqual(view["source"], REMOTE_URL)
        rows = {row["id"]: row for row in view["clients"]}
        self.assertEqual(list(rows), list(CLIENT_IDS))
        self.assertTrue(rows["cn-cli"]["update_available"])
        self.assertTrue(rows["cn-cli"]["different"])
        self.assertEqual(rows["cn-cli"]["status"], "update")
        self.assertEqual(rows["cn-cli"]["remote"], {"cli_version": "2.192.0"})
        self.assertEqual(rows["cn-cli"]["local"], {"cli_version": "2.191.1"})
        self.assertEqual(rows["cn-cli"]["defaults"], {"cli_version": "2.191.1"})
        self.assertFalse(rows["intl-cli"]["update_available"])
        self.assertFalse(rows["intl-cli"]["different"])
        self.assertEqual(rows["intl-cli"]["status"], "current")
        self.assertFalse(rows["cn-work"]["update_available"])
        self.assertTrue(rows["cn-work"]["different"])
        self.assertEqual(rows["cn-work"]["status"], "different")
        self.assertTrue(rows["intl-work"]["update_available"])
        self.now += client_versions.CHECK_INTERVAL + 1
        service.check()
        self.assertEqual(len(self.requests), 2)
        service.check()
        self.assertEqual(len(self.requests), 2)

    def test_failures_keep_last_snapshot_and_error_state(self):
        self.remote()["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        service = self.service()
        good = service.check(force=True)
        self.assertEqual(good["clients"][0]["remote"], {"cli_version": "2.192.0"})
        self.status = 500
        failed = service.check(force=True)
        self.assertIn("HTTP 500", failed["error"])
        self.assertEqual(failed["checked_at"], good["checked_at"])
        self.assertEqual(failed["clients"][0]["remote"], {"cli_version": "2.192.0"})
        self.assertTrue(failed["update_available"])
        self.status = 200
        self.body = b"{bad"
        failed = service.check(force=True)
        self.assertIn("不是有效 JSON", failed["error"])
        self.assertEqual(failed["clients"][0]["remote"], {"cli_version": "2.192.0"})
        self.body = b'{"schema":1,"clients":{"bad":{"cli_version":"1.0.0"}}}'
        failed = service.check(force=True)
        self.assertIn("未知客户端", failed["error"])
        self.body = b" " * (MAX_CONFIG_BYTES + 1)
        failed = service.check(force=True)
        self.assertIn("超过大小限制", failed["error"])
        self.assertEqual(failed["clients"][0]["remote"], {"cli_version": "2.192.0"})
        offline = ClientVersionSync(
            self.config, store=self.store, clock=lambda: self.now,
            transport=httpx.MockTransport(Mock(side_effect=httpx.ConnectError("offline"))))
        view = offline.check(force=True)
        self.assertIn("无法连接 GitHub", view["error"])
        self.assertEqual(view["clients"][0]["remote"], None)

    def test_check_loop_runs_on_startup_then_sleeps_interval(self):
        self.remote()["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        service = self.service()
        with patch.object(client_versions.time, "sleep", side_effect=StopIteration) as sleep:
            with self.assertRaises(StopIteration):
                service.check_loop()
        sleep.assert_called_once_with(client_versions.CHECK_INTERVAL)
        self.assertEqual(len(self.requests), 1)

    def test_check_and_loop_record_unexpected_errors_without_exiting(self):
        service = self.service()
        with patch.object(service, "_fetch", side_effect=RuntimeError("broken")):
            view = service.check(force=True)
        self.assertEqual(view["error"], "检查客户端版本失败")
        seen = []
        def sleep_twice(interval):
            seen.append(service.view()["error"])
            if len(seen) >= 2:
                raise StopIteration
        with patch.object(service, "check", side_effect=[RuntimeError("unexpected"), None]) as check, \
                patch.object(client_versions.time, "sleep", side_effect=sleep_twice):
            with self.assertRaises(StopIteration):
                service.check_loop()
        self.assertEqual(check.call_count, 2)
        self.assertEqual(len(seen), 2)

    def test_sync_applies_only_requested_client_and_audits(self):
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        remote["clients"]["cn-work"] = {"client_version": "5.14.0", "cli_version": "2.186.0"}
        remote["clients"]["intl-work"] = {"client_version": "5.13.0", "cli_version": "2.182.0"}
        defaults_before = self.defaults_path.read_bytes()
        service = self.service()
        view = service.sync("cn-cli")
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(view["clients"][0]["update_available"])
        self.assertEqual(view["clients"][0]["status"], "current")
        self.assertEqual(view["clients"][0]["local"], {"cli_version": "2.192.0"})
        self.assertEqual(view["clients"][2]["local"], DEFAULTS["clients"]["cn-work"])
        self.assertTrue(view["clients"][2]["update_available"])
        self.assertEqual(json.loads(self.override_path.read_text(encoding="utf-8")), {
            "schema": 1, "clients": {"cn-cli": {"cli_version": "2.192.0"}}})
        self.audit.event.assert_called_with("admin", "client_versions.synced", {
            "client": "cn-cli", "from": "2.191.1", "to": "2.192.0"})
        remote["clients"]["cn-work"] = {"client_version": "6.0.0", "cli_version": "2.200.0"}
        view = service.sync("cn-work")
        self.assertEqual(len(self.requests), 2)
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {
            "cn-cli": {"cli_version": "2.192.0"},
            "cn-work": {"client_version": "6.0.0", "cli_version": "2.200.0"},
        })
        self.assertTrue(view["update_available"])
        self.assertEqual(view["clients"][3]["local"], DEFAULTS["clients"]["intl-work"])
        self.assertEqual(self.audit.event.call_args.args[2]["client"], "cn-work")
        remote["clients"]["cn-work"] = {"client_version": "5.12.0", "cli_version": "2.180.0"}
        view = service.sync("cn-work")
        self.assertEqual(view["clients"][2]["local"],
                         {"client_version": "5.12.0", "cli_version": "2.180.0"})
        self.assertFalse(view["clients"][2]["update_available"])
        self.assertEqual(self.defaults_path.read_bytes(), defaults_before)

    def test_fetch_prefers_selected_mirror_and_falls_back_to_direct(self):
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        self.config["update_mirror"] = "https://custom.example/proxy/"
        requests = []
        def mirror_ok(request):
            requests.append(str(request.url))
            return httpx.Response(200, json=remote)
        service = self.service(handler=mirror_ok)
        view = service.check(force=True)
        self.assertIsNone(view["error"])
        self.assertEqual(requests, [f"https://custom.example/proxy/{REMOTE_URL}"])
        self.assertEqual(view["clients"][0]["remote"], {"cli_version": "2.192.0"})
        requests.clear()
        def mirror_fails(request):
            requests.append(str(request.url))
            if request.url.host == "custom.example":
                return httpx.Response(502)
            return httpx.Response(200, json=remote)
        service = self.service(handler=mirror_fails)
        view = service.check(force=True)
        self.assertIsNone(view["error"])
        self.assertEqual(requests, [f"https://custom.example/proxy/{REMOTE_URL}", REMOTE_URL])
        self.assertEqual(view["clients"][0]["remote"], {"cli_version": "2.192.0"})

    def test_sync_marks_profile_catalogs_dirty_and_queues_refresh(self):
        queued = []
        class Pool:
            def __init__(self):
                self._lock = threading.RLock()
                self._entries = [
                    {"id": "cn-1", "profile": "cn-cli", "catalog_dirty": False},
                    {"id": "intl-1", "profile": "intl-cli", "catalog_dirty": False},
                    {"id": "cn-2", "profile": "cn-cli", "catalog_dirty": False},
                ]
                self._sync_event = threading.Event()
            def _queue_sync(self, cid):
                queued.append(cid)
        pool = Pool()
        self.config["cred_pool"] = pool
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        self.service().sync("cn-cli")
        self.assertEqual([entry["catalog_dirty"] for entry in pool._entries], [True, False, True])
        self.assertEqual(queued, ["cn-1", "cn-2"])
        self.assertTrue(pool._sync_event.is_set())
        class MinimalPool:
            def __init__(self):
                self._sync_event = threading.Event()
            def entries(self):
                return [{"id": "x", "profile": "intl-work"}]
        minimal = MinimalPool()
        self.config["cred_pool"] = minimal
        remote = self.remote()
        remote["clients"]["intl-work"] = {"client_version": "5.13.0", "cli_version": "2.182.0"}
        self.service().sync("intl-work")
        self.assertTrue(minimal._sync_event.is_set())

    def test_sync_recovers_after_override_corrupted_then_fixed_or_deleted(self):
        self.override_path.parent.mkdir(parents=True)
        self.override_path.write_text("{bad", encoding="utf-8")
        service = self.service()
        self.assertIn("不是有效 JSON", service.view()["local_error"])
        write_json(self.override_path, {"schema": 1, "clients": {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"}}})
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        view = service.sync("cn-cli")
        self.assertIsNone(view["local_error"])
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
            "cn-cli": {"cli_version": "2.192.0"},
        })
        self.override_path.write_text("{bad", encoding="utf-8")
        self.assertIn("不是有效 JSON", service.view()["local_error"])
        self.override_path.unlink()
        self.assertIsNone(service.view()["local_error"])
        remote = self.remote()
        remote["clients"]["intl-cli"]["cli_version"] = "2.193.0"
        view = service.sync("intl-cli")
        self.assertEqual(view["clients"][1]["local"], {"cli_version": "2.193.0"})
        self.assertIsNone(view["local_error"])

    def test_sync_survives_concurrent_check_failure(self):
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        service = self.service()
        entered = threading.Event()
        release = threading.Event()
        real_update = service.store.update_client
        def slow_update(client_id, fields):
            entered.set()
            release.wait(timeout=5)
            return real_update(client_id, fields)
        service.store.update_client = slow_update
        outcome = {}
        def run_sync():
            try:
                outcome["view"] = service.sync("cn-cli")
            except Exception as error:  # pragma: no cover - asserted below
                outcome["error"] = error
        thread = threading.Thread(target=run_sync)
        thread.start()
        self.assertTrue(entered.wait(timeout=5))
        self.status = 500
        failed = service.check(force=True)
        self.assertIn("HTTP 500", failed["error"])
        release.set()
        thread.join(timeout=5)
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["view"]["clients"][0]["local"], {"cli_version": "2.192.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {"cn-cli": {"cli_version": "2.192.0"}})
        self.audit.event.assert_called_with("admin", "client_versions.synced", {
            "client": "cn-cli", "from": "2.191.1", "to": "2.192.0"})

    def test_serialized_syncs_do_not_overwrite_newer_fetch_with_older(self):
        old_remote = self.remote()
        old_remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        new_remote = self.remote()
        new_remote["clients"]["cn-cli"]["cli_version"] = "2.193.0"
        service = self.service()
        first_entered = threading.Event()
        release_first = threading.Event()
        calls = []
        def fetch():
            calls.append(1)
            if len(calls) == 1:
                first_entered.set()
                release_first.wait(timeout=5)
                return copy.deepcopy(old_remote)
            return copy.deepcopy(new_remote)
        service._fetch = fetch
        results, errors = [], []
        def run():
            try:
                results.append(service.sync("cn-cli"))
            except Exception as error:  # pragma: no cover - asserted below
                errors.append(error)
        first = threading.Thread(target=run)
        first.start()
        self.assertTrue(first_entered.wait(timeout=5))
        second = threading.Thread(target=run)
        second.start()
        time.sleep(0.05)
        self.assertEqual(len(calls), 1)
        release_first.set()
        first.join(timeout=5)
        second.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["clients"][0]["local"], {"cli_version": "2.192.0"})
        self.assertEqual(results[1]["clients"][0]["local"], {"cli_version": "2.193.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {"cn-cli": {"cli_version": "2.193.0"}})
        self.assertEqual(self.store.effective_for_profile("cn-cli"), {"cli_version": "2.193.0"})

    def test_sync_rejects_unknown_or_invalid_remote_without_writes(self):
        service = self.service()
        with self.assertRaises(ClientVersionError) as raised:
            service.sync("unknown")
        self.assertIn("未知客户端", str(raised.exception))
        self.assertEqual(len(self.requests), 0)
        self.body = b"{bad"
        with self.assertRaises(ClientVersionError) as raised:
            service.sync("cn-cli")
        self.assertIn("不是有效 JSON", str(raised.exception))
        self.assertFalse(self.override_path.exists())
        self.status = 503
        self.body = None
        with self.assertRaises(ClientVersionError) as raised:
            service.sync("cn-cli")
        self.assertIn("HTTP 503", str(raised.exception))
        self.assertFalse(self.override_path.exists())
        self.status = 200
        self.body = json.dumps({"schema": 1, "clients": {
            **DEFAULTS["clients"], "cn-cli": {"cli_version": "bad"}}}).encode()
        with self.assertRaises(ClientVersionError) as raised:
            service.sync("cn-cli")
        self.assertIn("版本号格式无效", str(raised.exception))
        self.assertFalse(self.override_path.exists())
        self.assertEqual(self.store.effective(), DEFAULTS)

    def test_sync_updates_headers_user_agent_and_catalog_key_hot(self):
        store = client_versions.configure(defaults_path=self.defaults_path,
                                          override_path=self.override_path)
        self.addCleanup(client_versions.configure)
        remote = self.remote()
        remote["clients"]["cn-work"] = {"client_version": "5.14.0", "cli_version": "2.190.0"}
        remote["clients"]["cn-cli"]["cli_version"] = "3.0.0"
        service = self.service()
        service.store = store
        auth = {"domain": "www.workbuddy.cn", "accessToken": "synthetic"}
        before_headers = client_profiles.credential_headers(auth, {"uid": "A"})
        self.assertEqual(before_headers["User-Agent"],
                         "WorkBuddy/5.13.1 WorkBuddy/5.13.1 CLI/2.185.0")
        self.assertEqual(before_headers["X-IDE-Version"], "5.13.1")
        before_key = client_profiles.catalog_cache_key("cn-work", "identity")
        intl_key = client_profiles.catalog_cache_key("intl-work", "identity")
        service.sync("cn-work")
        after_headers = client_profiles.credential_headers(auth, {"uid": "A"})
        self.assertEqual(after_headers["User-Agent"],
                         "WorkBuddy/5.14.0 WorkBuddy/5.14.0 CLI/2.190.0")
        self.assertEqual(after_headers["X-IDE-Version"], "5.14.0")
        after_key = client_profiles.catalog_cache_key("cn-work", "identity")
        self.assertEqual(after_key, "cn-work:5.14.0:2.190.0:account:identity")
        self.assertNotEqual(after_key, before_key)
        self.assertEqual(client_profiles.catalog_cache_key("intl-work", "identity"), intl_key)
        self.assertEqual(client_profiles.cli_user_agent(), "CLI/2.191.1 CodeBuddy/2.191.1")
        service.sync("cn-cli")
        self.assertEqual(client_profiles.cli_user_agent(), "CLI/3.0.0 CodeBuddy/3.0.0")
        self.assertEqual(client_profiles.identity_headers("cn-cli")["User-Agent"],
                         "CLI/3.0.0 CodeBuddy/3.0.0")
        oauth = OAuthManager(user_agent=client_profiles.cli_user_agent)
        self.assertEqual(oauth._headers()["User-Agent"], "CLI/3.0.0 CodeBuddy/3.0.0")
        self.assertEqual(oauth._headers("intl-cli")["User-Agent"], "CLI/2.191.1 CodeBuddy/2.191.1")


    def test_manual_update_recalculates_status_from_remote_snapshot(self):
        remote = self.remote()
        remote["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        service = self.service()
        checked = service.check(force=True)
        self.assertEqual(len(self.requests), 1)
        view = service.update("cn-cli", {"cli_version": "2.192.0"})
        rows = {row["id"]: row for row in view["clients"]}
        self.assertEqual(rows["cn-cli"]["local"], {"cli_version": "2.192.0"})
        self.assertFalse(rows["cn-cli"]["update_available"])
        self.assertFalse(rows["cn-cli"]["different"])
        self.assertEqual(rows["cn-cli"]["status"], "current")
        self.assertEqual(view["checked_at"], checked["checked_at"])
        self.assertIsNone(view["error"])
        self.assertEqual(len(self.requests), 1)
        self.audit.event.assert_called_with("admin", "client_versions.updated", {
            "client": "cn-cli", "from": "2.191.1", "to": "2.192.0"})
        view = service.update("cn-cli", {"cli_version": "2.193.0"})
        row = next(row for row in view["clients"] if row["id"] == "cn-cli")
        self.assertFalse(row["update_available"])
        self.assertTrue(row["different"])
        self.assertEqual(row["status"], "different")
        view = service.update("cn-cli", {"cli_version": "2.190.0"})
        row = next(row for row in view["clients"] if row["id"] == "cn-cli")
        self.assertTrue(row["update_available"])
        self.assertEqual(row["status"], "update")
        self.assertEqual(row["remote"], {"cli_version": "2.192.0"})
        self.assertEqual(len(self.requests), 1)

    def test_manual_update_persists_each_profile_and_preserves_other_clients(self):
        defaults_before = self.defaults_path.read_bytes()
        service = self.service()
        view = service.update("cn-work", {"client_version": "5.14.0", "cli_version": "2.186.0"})
        work = next(row for row in view["clients"] if row["id"] == "cn-work")
        self.assertEqual(work["local"], {"client_version": "5.14.0", "cli_version": "2.186.0"})
        self.assertEqual(work["defaults"], DEFAULTS["clients"]["cn-work"])
        self.assertEqual(work["remote"], None)
        self.assertEqual(work["status"], "unchecked")
        view = service.update("intl-cli", {"cli_version": "2.193.0"})
        cli = next(row for row in view["clients"] if row["id"] == "intl-cli")
        self.assertEqual(cli["local"], {"cli_version": "2.193.0"})
        self.assertEqual(view["clients"][0]["local"], DEFAULTS["clients"]["cn-cli"])
        self.assertEqual(json.loads(self.override_path.read_text(encoding="utf-8")),
                         {"schema": 1, "clients": {
                             "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"},
                             "intl-cli": {"cli_version": "2.193.0"},
                         }})
        self.assertEqual(self.audit.event.call_args.args[2], {
            "client": "intl-cli", "from": "2.191.1", "to": "2.193.0"})
        self.assertEqual(self.defaults_path.read_bytes(), defaults_before)

    def test_manual_update_rejects_invalid_fields_without_writes(self):
        service = self.service()
        cases = [
            ("unknown", {"cli_version": "2.192.0"}, "未知客户端"),
            ("cn-work", {"client_version": "5.14.0"}, "版本字段不完整"),
            ("cn-cli", {"cli_version": "2.192.0", "client_version": "5.0.0"}, "版本字段不完整"),
            ("cn-work", {"client_version": "5.14.0", "cli_version": "2.186.0", "extra": "1.0.0"},
             "版本字段不完整"),
            ("cn-cli", "not-a-dict", "字段无效"),
            ("cn-cli", None, "字段无效"),
            ("cn-cli", {"cli_version": ""}, "版本号格式无效"),
            ("cn-cli", {"cli_version": "v2.192.0"}, "版本号格式无效"),
            ("cn-cli", {"cli_version": "2.192.0-beta"}, "版本号格式无效"),
            ("cn-work", {"client_version": 5, "cli_version": "2.186.0"}, "版本号格式无效"),
        ]
        for client_id, fields, message in cases:
            with self.subTest(client_id=client_id, fields=fields):
                with self.assertRaises(ClientVersionError) as raised:
                    service.update(client_id, fields)
                self.assertIn(message, str(raised.exception))
        self.assertFalse(self.override_path.exists())
        self.assertEqual(self.store.effective(), DEFAULTS)
        self.audit.event.assert_not_called()

    def test_manual_update_marks_profile_catalogs_dirty_and_queues_refresh(self):
        queued = []
        class Pool:
            def __init__(self):
                self._lock = threading.RLock()
                self._entries = [
                    {"id": "cn-1", "profile": "cn-cli", "catalog_dirty": False},
                    {"id": "intl-1", "profile": "intl-cli", "catalog_dirty": False},
                    {"id": "cn-2", "profile": "cn-cli", "catalog_dirty": False},
                ]
                self._sync_event = threading.Event()
            def _queue_sync(self, cid):
                queued.append(cid)
        pool = Pool()
        self.config["cred_pool"] = pool
        self.service().update("cn-cli", {"cli_version": "2.192.0"})
        self.assertEqual([entry["catalog_dirty"] for entry in pool._entries], [True, False, True])
        self.assertEqual(queued, ["cn-1", "cn-2"])
        self.assertTrue(pool._sync_event.is_set())

    def test_manual_update_preserves_remote_snapshot_and_error_state(self):
        self.remote()["clients"]["cn-cli"]["cli_version"] = "2.193.0"
        service = self.service()
        good = service.check(force=True)
        self.status = 500
        failed = service.check(force=True)
        self.assertIn("HTTP 500", failed["error"])
        view = service.update("cn-cli", {"cli_version": "2.192.0"})
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(view["checked_at"], good["checked_at"])
        self.assertIn("HTTP 500", view["error"])
        self.assertEqual(view["clients"][0]["remote"], {"cli_version": "2.193.0"})
        self.assertEqual(view["clients"][0]["local"], {"cli_version": "2.192.0"})
        self.assertTrue(view["update_available"])
        fresh = self.service()
        prior = fresh.update("cn-work", {"client_version": "5.14.0", "cli_version": "2.186.0"})
        self.assertIsNone(prior["checked_at"])
        self.assertIsNone(prior["error"])
        self.assertEqual(prior["clients"][2]["remote"], None)
        self.assertEqual(prior["clients"][2]["status"], "unchecked")

    def test_manual_update_recovers_after_override_corrupted_then_fixed_or_deleted(self):
        self.override_path.parent.mkdir(parents=True)
        self.override_path.write_text("{bad", encoding="utf-8")
        service = self.service()
        self.assertIn("不是有效 JSON", service.view()["local_error"])
        with self.assertRaises(ClientVersionError) as raised:
            service.update("cn-cli", {"cli_version": "2.192.0"})
        self.assertIn("覆盖配置无效", str(raised.exception))
        self.assertEqual(self.override_path.read_text(encoding="utf-8"), "{bad")
        write_json(self.override_path, {"schema": 1, "clients": {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"}}})
        view = service.update("cn-cli", {"cli_version": "2.192.0"})
        self.assertIsNone(view["local_error"])
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
            "cn-cli": {"cli_version": "2.192.0"},
        })
        self.override_path.write_text("{bad", encoding="utf-8")
        with self.assertRaises(ClientVersionError) as raised:
            service.update("intl-cli", {"cli_version": "2.193.0"})
        self.assertIn("覆盖配置无效", str(raised.exception))
        self.assertIn("不是有效 JSON", service.view()["local_error"])
        self.override_path.unlink()
        view = service.update("intl-cli", {"cli_version": "2.193.0"})
        self.assertIsNone(view["local_error"])
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {"intl-cli": {"cli_version": "2.193.0"}})

    def test_manual_update_serializes_with_sync(self):
        self.remote()["clients"]["cn-cli"]["cli_version"] = "2.193.0"
        service = self.service()
        entered = threading.Event()
        release = threading.Event()
        calls = []
        real_update = service.store.update_client
        def slow_update(client_id, fields):
            calls.append(client_id)
            if len(calls) == 1:
                entered.set()
                release.wait(timeout=5)
            return real_update(client_id, fields)
        service.store.update_client = slow_update
        outcome = {}
        def run_update():
            try:
                outcome["updated"] = service.update("cn-cli", {"cli_version": "2.192.0"})
            except Exception as error:  # pragma: no cover - asserted below
                outcome["update_error"] = error
        def run_sync():
            try:
                outcome["synced"] = service.sync("cn-cli")
            except Exception as error:  # pragma: no cover - asserted below
                outcome["sync_error"] = error
        first = threading.Thread(target=run_update)
        first.start()
        self.assertTrue(entered.wait(timeout=5))
        second = threading.Thread(target=run_sync)
        second.start()
        time.sleep(0.05)
        self.assertEqual(len(self.requests), 0)
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)
        self.assertEqual(outcome.get("update_error"), None)
        self.assertEqual(outcome.get("sync_error"), None)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(outcome["updated"]["clients"][0]["local"], {"cli_version": "2.192.0"})
        self.assertEqual(outcome["synced"]["clients"][0]["local"], {"cli_version": "2.193.0"})
        override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(override["clients"], {"cn-cli": {"cli_version": "2.193.0"}})

class AdminClientVersionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(fast_password_hash())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.defaults_path = write_json(self.root / "defaults.json", DEFAULTS)
        self.override_path = self.root / "auth" / "client_versions.local.json"
        self.store = client_versions.configure(defaults_path=self.defaults_path,
                                               override_path=self.override_path)
        self.addCleanup(client_versions.configure)
        self.control = ControlStore(self.root / "control.sqlite3")
        self.addCleanup(self.control.close)
        admin_account.save(self.control, admin_account.new("admin", "synthetic-key", "user"))
        self.audit = Mock()
        self.audit.storage.return_value = {"db_bytes": 0}
        self.requests = []
        self.payload = copy.deepcopy(DEFAULTS)
        self.payload["clients"]["cn-cli"]["cli_version"] = "2.192.0"
        self.status = 200
        self.body = None
        self.config = {
            "api_key": "synthetic-key",
            "control_store": self.control,
            "audit_store": self.audit,
            "session_path": self.root / "admin-sessions.json",
        }
        self.service = ClientVersionSync(
            self.config, store=self.store, version="1.0.0",
            transport=httpx.MockTransport(self.handler), clock=lambda: 1234.0)
        self.config["client_versions"] = self.service
        self.app = FastAPI()
        install_admin(self.app, self.config, SimpleNamespace())
        self.client = self.enterContext(TestClient(self.app))
        self.headers = session_login(self.client)

    def handler(self, request):
        self.requests.append(request)
        if self.body is not None:
            return httpx.Response(self.status, content=self.body)
        return httpx.Response(self.status, json=self.payload)

    def test_routes_require_admin_session_and_report_view(self):
        anonymous = TestClient(self.app)
        self.assertEqual(anonymous.get("/admin/client-versions").status_code, 401)
        self.assertEqual(anonymous.get("/admin/client-versions",
                                       headers={"Authorization": "Bearer synthetic-key"}).status_code, 401)
        anonymous.close()
        response = self.client.get("/admin/client-versions", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        view = response.json()
        self.assertEqual(view["source"], REMOTE_URL)
        self.assertEqual(view["repository"], REPOSITORY_URL)
        self.assertEqual((view["checked_at"], view["error"], view["local_error"], view["update_available"]),
                         (None, None, None, False))
        self.assertEqual([row["id"] for row in view["clients"]], list(CLIENT_IDS))
        self.assertNotIn("synthetic-key", response.text)

    def test_check_route_fetches_latest_and_keeps_state_on_failure(self):
        checked = self.client.post("/admin/client-versions/check", headers=self.headers)
        self.assertEqual(checked.status_code, 200, checked.text)
        view = checked.json()
        self.assertEqual(view["checked_at"], 1234.0)
        self.assertTrue(view["update_available"])
        self.assertEqual(len(self.requests), 1)
        self.status = 500
        failed = self.client.post("/admin/client-versions/check", headers=self.headers)
        self.assertEqual(failed.status_code, 200)
        self.assertIn("HTTP 500", failed.json()["error"])
        self.assertEqual(failed.json()["clients"][0]["remote"], {"cli_version": "2.192.0"})
        self.assertTrue(failed.json()["update_available"])

    def test_sync_route_validates_body_and_applies_only_one_client(self):
        missing = self.client.post("/admin/client-versions/sync", json={}, headers=self.headers)
        self.assertEqual(missing.status_code, 400)
        wrong_type = self.client.post("/admin/client-versions/sync",
                                      json={"client": 1}, headers=self.headers)
        self.assertEqual(wrong_type.status_code, 400)
        oversized = self.client.post("/admin/client-versions/sync",
                                     content=json.dumps({"client": "cn-cli", "pad": "x" * 5000}),
                                     headers={**self.headers, "Content-Type": "application/json"})
        self.assertEqual(oversized.status_code, 400)
        unknown = self.client.post("/admin/client-versions/sync",
                                   json={"client": "unknown"}, headers=self.headers)
        self.assertEqual(unknown.status_code, 422)
        self.assertIn("未知客户端", unknown.json()["error"]["message"])
        self.assertEqual(len(self.requests), 0)
        self.payload["clients"]["cn-cli"] = {"cli_version": "2.192.0"}
        self.payload["clients"]["cn-work"] = {"client_version": "5.14.0", "cli_version": "2.186.0"}
        synced = self.client.post("/admin/client-versions/sync",
                                  json={"client": "cn-cli"}, headers=self.headers)
        self.assertEqual(synced.status_code, 200, synced.text)
        view = synced.json()
        self.assertEqual(view["clients"][0]["local"], {"cli_version": "2.192.0"})
        self.assertFalse(view["clients"][0]["update_available"])
        self.assertEqual(view["clients"][2]["local"], DEFAULTS["clients"]["cn-work"])
        self.assertEqual(json.loads(self.override_path.read_text(encoding="utf-8"))["clients"],
                         {"cn-cli": {"cli_version": "2.192.0"}})
        self.audit.event.assert_any_call("admin", "client_versions.synced", {
            "client": "cn-cli", "from": "2.191.1", "to": "2.192.0"})

    def test_sync_route_returns_clear_error_and_no_writes_on_invalid_remote(self):
        before = self.override_path.read_bytes() if self.override_path.exists() else None
        self.body = b"{bad"
        response = self.client.post("/admin/client-versions/sync",
                                    json={"client": "cn-cli"}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        self.assertIn("不是有效 JSON", response.json()["error"]["message"])
        after = self.override_path.read_bytes() if self.override_path.exists() else None
        self.assertEqual(after, before)
        self.assertEqual(self.store.effective(), DEFAULTS)

    def test_update_route_validates_body_and_applies_manual_values(self):
        anonymous = TestClient(self.app)
        self.assertEqual(anonymous.post("/admin/client-versions/update", json={}).status_code, 401)
        anonymous.close()
        bad_bodies = [
            {},
            {"client": "cn-cli"},
            {"values": {"cli_version": "2.192.0"}},
            {"client": 1, "values": {"cli_version": "2.192.0"}},
            {"client": "cn-cli", "values": []},
            {"client": "cn-cli", "values": "not-a-dict"},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                response = self.client.post("/admin/client-versions/update",
                                            json=body, headers=self.headers)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn("message", response.json()["error"])
        for payload in ("{bad", json.dumps({"client": "cn-cli", "values": {"cli_version": "2.192.0"},
                                             "pad": "x" * 5000})):
            response = self.client.post("/admin/client-versions/update",
                                        content=payload,
                                        headers={**self.headers, "Content-Type": "application/json"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("message", response.json()["error"])
        invalid_bodies = [
            ({"client": "unknown", "values": {"cli_version": "2.192.0"}}, "未知客户端"),
            ({"client": "cn-work", "values": {"client_version": "5.14.0"}}, "版本字段不完整"),
            ({"client": "cn-cli", "values": {"cli_version": "2.192.0", "client_version": "5.0.0"}},
             "版本字段不完整"),
            ({"client": "cn-cli", "values": {"cli_version": "bad"}}, "版本号格式无效"),
            ({"client": "cn-work", "values": {"client_version": 5, "cli_version": "2.186.0"}},
             "版本号格式无效"),
        ]
        for body, message in invalid_bodies:
            with self.subTest(body=body):
                response = self.client.post("/admin/client-versions/update",
                                            json=body, headers=self.headers)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn(message, response.json()["error"]["message"])
        self.assertFalse(self.override_path.exists())
        self.assertEqual(len(self.requests), 0)
        checked = self.client.post("/admin/client-versions/check", headers=self.headers)
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertEqual(len(self.requests), 1)
        updated = self.client.post("/admin/client-versions/update",
                                   json={"client": "cn-work",
                                         "values": {"client_version": "5.14.0", "cli_version": "2.186.0"}},
                                   headers=self.headers)
        self.assertEqual(updated.status_code, 200, updated.text)
        view = updated.json()
        work = next(row for row in view["clients"] if row["id"] == "cn-work")
        self.assertEqual(work["local"], {"client_version": "5.14.0", "cli_version": "2.186.0"})
        self.assertFalse(work["update_available"])
        self.assertTrue(work["different"])
        self.assertEqual(work["status"], "different")
        self.assertEqual(view["checked_at"], 1234.0)
        self.assertIsNone(view["error"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.audit.event.call_args.args[1:],
                         ("client_versions.updated", {
                             "client": "cn-work",
                             "from": "5.13.1:2.185.0",
                             "to": "5.14.0:2.186.0",
                         }))
        updated = self.client.post("/admin/client-versions/update",
                                   json={"client": "cn-cli", "values": {"cli_version": "2.192.0"}},
                                   headers=self.headers)
        self.assertEqual(updated.status_code, 200, updated.text)
        view = updated.json()
        cli = next(row for row in view["clients"] if row["id"] == "cn-cli")
        self.assertEqual(cli["local"], {"cli_version": "2.192.0"})
        self.assertFalse(cli["update_available"])
        self.assertFalse(cli["different"])
        self.assertEqual(cli["status"], "current")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(self.override_path.read_text(encoding="utf-8"))["clients"], {
            "cn-work": {"client_version": "5.14.0", "cli_version": "2.186.0"},
            "cn-cli": {"cli_version": "2.192.0"},
        })

    def test_update_route_reports_bad_override_and_recovers_after_fix(self):
        self.override_path.parent.mkdir(parents=True)
        self.override_path.write_text("{bad", encoding="utf-8")
        failed = self.client.post("/admin/client-versions/update",
                                  json={"client": "cn-cli", "values": {"cli_version": "2.192.0"}},
                                  headers=self.headers)
        self.assertEqual(failed.status_code, 422, failed.text)
        self.assertIn("覆盖配置无效", failed.json()["error"]["message"])
        self.assertEqual(self.override_path.read_text(encoding="utf-8"), "{bad")
        write_json(self.override_path, {"schema": 1, "clients": {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"}}})
        fixed = self.client.post("/admin/client-versions/update",
                                 json={"client": "cn-cli", "values": {"cli_version": "2.192.0"}},
                                 headers=self.headers)
        self.assertEqual(fixed.status_code, 200, fixed.text)
        self.assertIsNone(fixed.json()["local_error"])
        self.assertEqual(json.loads(self.override_path.read_text(encoding="utf-8"))["clients"], {
            "intl-work": {"client_version": "5.13.0", "cli_version": "2.182.0"},
            "cn-cli": {"cli_version": "2.192.0"},
        })

    def test_missing_service_maps_to_clear_error(self):
        app = FastAPI()
        config = dict(self.config)
        config.pop("client_versions")
        store = ControlStore(self.root / "other.sqlite3")
        self.addCleanup(store.close)
        admin_account.save(store, admin_account.new("admin", "synthetic-key", "user"))
        config["control_store"] = store
        config["session_path"] = self.root / "other-sessions.json"
        install_admin(app, config, SimpleNamespace())
        client = self.enterContext(TestClient(app))
        headers = session_login(client)
        response = client.get("/admin/client-versions", headers=headers)
        self.assertEqual(response.status_code, 422)
        self.assertIn("客户端版本服务未启用", response.json()["error"]["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
