#!/usr/bin/env python3
"""Miora capability image endpoints, validation, task lifecycle and preview simulation."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio
import base64
import concurrent.futures
import copy
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpcore
import httpx
from fastapi.testclient import TestClient

import converter
from app import client_profiles, credits, media_generation, media_store, miora_media
from app.control_store import ControlStore
from app.inference_resources import RequestResources
from tests import test_media_generation as media_tests
from tests import test_region_routing as fixtures
from tests.test_region_routing import DOMAINS, PROFILES, catalogs

COS = media_tests.COS
PNG_BYTES = media_tests.PNG_BYTES
DATA_URI = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


def static_caps():
    return {"code": 0, "msg": "ok", "requestId": "req-caps",
            "data": {"capabilities": [miora_media.static_image_capability_payload("cn")]}}


class MioraFixture(unittest.TestCase):
    """Media endpoint fixture without the inherited chat-routing test methods."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"CODEBUDDY_AUTH_DIR": str(self.root)}))
        self.enterContext(patch.dict(converter.CONFIG, {
            "api_key": "", "cred": None, "cred_pool": None, "ledger": None,
            "model_catalogs": {}, "account_catalogs": None, "model_cache": None, "model_guard": True,
            "models_remote": None, "models_intl": None,
            "max_images": 16, "image_policy": "truncate",
            "max_request_bytes": 32 * 1024 * 1024, "log_body_limit": 65536,
            "log_path": None, "desensitize": False, "no_compact": False,
        }))
        self.addCleanup(converter.invalidate_model_table)
        self.requests = []
        self.allowed_profiles = set()
        self.response_status = 200
        self.sequence = 0
        self.fixture_sequence = 0
        self.credentials = {}
        self.account_profiles = {}
        self.dns_requests = []
        self.dns_queue = []
        self.dns_map = {}
        self.async_client_calls = 0
        self.pinned_transports = []
        self.async_client_options = []
        for profile in PROFILES:
            self.add_account(profile, profile)
        transport = httpx.MockTransport(self.handle_upstream)
        real_sync, real_async = httpx.Client, httpx.AsyncClient

        def sync_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_sync(*args, **kwargs)

        def async_client(*args, **kwargs):
            self.async_client_calls += 1
            options = dict(kwargs)
            self.async_client_options.append(options)
            provided = options.get("transport")
            if isinstance(provided, httpx.AsyncHTTPTransport):
                self.pinned_transports.append(provided)
            kwargs["transport"] = transport
            return real_async(*args, **kwargs)

        self.enterContext(patch.object(httpx, "Client", side_effect=sync_client))
        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=async_client))
        self.enterContext(patch.object(socket, "getaddrinfo", side_effect=self.fake_getaddrinfo))
        self.configure()
        self.client = self.enterContext(TestClient(converter.app))

    def fake_getaddrinfo(self, host, port, *args, **kwargs):
        self.dns_requests.append((host, port))
        if self.dns_queue:
            action = self.dns_queue.pop(0)
            if isinstance(action, BaseException):
                raise action
            infos = action
        else:
            address = self.dns_map.get(str(host).lower().rstrip("."), "93.184.216.34")
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            infos = [(family, socket.SOCK_STREAM, 6, "", (address, int(port)))]
        return infos

    def add_account(self, uid, profile, enterprise=""):
        now = time.time()
        account = {"uid": uid}
        if enterprise:
            account["enterpriseId"] = enterprise
        value = {"account": account,
                 "auth": {"domain": DOMAINS[profile], "accessToken": "synthetic-access-" + uid,
                          "refreshToken": "synthetic-refresh-" + uid,
                          "expiresAt": (now + 86400) * 1000, "lastRefreshTime": now * 1000}}
        self.account_profiles[uid] = profile
        self.credentials[uid] = value
        (self.root / (uid + ".info")).write_text(json.dumps(value), encoding="utf-8")

    def configure(self, profiles=PROFILES, tables=None, balances=None, guard=True):
        self.fixture_sequence += 1
        self.pool = converter.CredentialPool([self.root / (p + ".info") for p in profiles])
        self.entries = {entry["cm"].summary()["uid"]: entry for entry in self.pool.entries()}
        self.ledger = credits.CreditLedger(self.root / f"ledger-{self.fixture_sequence}.json")
        self.pool.set_ledger(self.ledger)
        for uid, entry in self.entries.items():
            balance = (balances or {}).get(uid, 100)
            if balance is not None:
                self.ledger.update_credits(entry["id"], {
                    "credits": balance, "intl": self.account_profiles[uid].startswith("intl-"),
                    "segments": [], "soonest_expiry": None,
                })
        converter.CONFIG.update(cred_pool=self.pool, ledger=self.ledger,
                                model_catalogs=deepcopy(catalogs() if tables is None else tables),
                                model_guard=guard, model_cache=None, account_catalogs=None)
        converter.invalidate_model_table()

    def account_catalogs(self, tables, serves=None):
        serves = serves or {}
        converter.CONFIG["account_catalogs"] = {
            self.entries[uid]["account_key"]: {"profile": self.account_profiles[uid],
                                               "models": items, "serves": serves.get(uid)}
            for uid, items in tables.items()
        }
        converter.invalidate_model_table()

    def handle_upstream(self, request):
        return httpx.Response(501, json={"code": 501, "msg": "unexpected request"})


class MioraImageTests(MioraFixture):
    def setUp(self):
        super().setUp()
        self.configure(profiles=("cn-cli",))
        self.allowed_profiles = set(fixtures.PROFILES)
        self.requests = []
        self.media_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = media_store.MediaStore(self.media_root)
        self.caps_queue = []
        self.capability_gate = None
        self.capability_started = None
        self.download_routes = {}
        self.download_route_requests = []
        self.addCleanup(self.store.close)
        self.media_requests = []
        self.image_status = 200
        self.image_statuses = []
        self.image_envelope_error = False
        self.image_urls = None
        self.media_replies = []
        self.cos_handlers = []
        self.downloads = 0
        self.enterContext(patch.dict(converter.CONFIG, {
            "media_store": self.store, "media_public_base_url": "",
            "media_max_total_mb": 1024, "media_ttl_hours": 72}))
        self.enterContext(patch.object(converter, "_log", side_effect=lambda *a, **k: None))
        self.caps_payload = static_caps()
        self.caps_mode = "ok"
        self.caps_status = 503
        self.capability_requests = []
        self.miora_upload_requests = []
        self.miora_put_requests = []
        self.miora_submit_requests = []
        self.miora_batch_requests = []
        self.miora_cancel_requests = []
        self.upload_mode = "ok"
        self.upload_queue = []
        self.put_queue = []
        self.submit_queue = []
        self.poll_queue = []
        self.cancel_queue = []
        self.submit_payload = None
        self.upload_payload = None
        self.task_counter = 0
        self.sleep = AsyncMock()
        self.enterContext(patch.object(converter, "_miora_sleep", self.sleep))

    def entry_state(self, uid):
        return next(entry for entry in self.pool.entries()
                    if entry["cm"].summary()["uid"] == uid)

    def configure_media(self, *, profiles=("cn-cli", "cn-work", "intl-cli", "intl-work"), **kwargs):
        self.configure(profiles=profiles, **kwargs)

    def install_policy(self):
        store = ControlStore(self.root / f"media-policy-{self.fixture_sequence}.sqlite3")
        self.addCleanup(store.close)
        self.enterContext(patch.dict(converter.CONFIG, {"control_store": store}))
        converter.invalidate_model_table()
        return store

    def handle_legacy_upstream(self, request):
        path = request.url.path
        if request.url.host == "cos.example":
            self.downloads += 1
            for suffix, status, *payload in self.cos_handlers:
                if path.endswith(suffix):
                    if status == 200:
                        content = payload[0] if payload else PNG_BYTES
                        return httpx.Response(200, content=content)
                    return httpx.Response(status, json={"error": {"message": "cos refused"}})
            return httpx.Response(200, content=PNG_BYTES)
        if path in ("/v2/images/generations", "/v2/images/edits"):
            self.media_requests.append(request)
            if self.media_replies:
                status, payload = self.media_replies.pop(0)
                return httpx.Response(status, json=payload)
            if self.image_envelope_error:
                return httpx.Response(200, json={"code": 10001, "msg": "route refused"})
            status = self.image_statuses.pop(0) if self.image_statuses else self.image_status
            if status != 200:
                return httpx.Response(status, json={"error": {"message": "synthetic media failure"}})
            urls = self.image_urls or [f"{COS}/image-0.png"]
            return httpx.Response(200, json={"data": {"data": [
                {"url": url, "revised_prompt": "synthetic"} for url in urls],
                "usage": {"credit": None}}})
        return httpx.Response(501, json={"code": 501, "msg": f"unexpected {path}"})

    def capability_model_raw(self, model_id):
        row = self.caps_payload["data"]["capabilities"][0]
        for model in row["models"]:
            if model["model_id"] == model_id:
                return model
        return None

    def configure_capability_model(self, model_id, **fields):
        model = self.capability_model_raw(model_id)
        self.assertIsNotNone(model, model_id)
        model["capabilities"].update(fields)
        converter.CONFIG["miora_capability_cache"] = None

    def remove_capability_model(self, model_id):
        row = self.caps_payload["data"]["capabilities"][0]
        row["models"] = [model for model in row["models"] if model["model_id"] != model_id]
        converter.CONFIG["miora_capability_cache"] = None

    def assert_miora_account(self, request):
        uid = request.headers.get("x-user-id")
        self.assertIn(uid, self.account_profiles)
        profile = self.account_profiles[uid]
        self.assertEqual(request.url.host, fixtures.HOSTS[profile])
        self.assertEqual(request.headers["authorization"], f"Bearer synthetic-access-{uid}")
        self.assertEqual(request.headers["x-domain"], self.credentials[uid]["auth"]["domain"])
        for name, value in client_profiles.identity_headers(profile).items():
            self.assertEqual(request.headers[name], value, (profile, name))
        self.assertEqual(request.headers["x-ide-type"],
                         "CLI" if profile.endswith("-cli") else "WorkBuddy")
        for name in ("x-conversation-id", "x-request-id", "x-conversation-message-id",
                     "traceparent"):
            self.assertTrue(request.headers.get(name), (request.url.path, name))

    def action(self, queue, default=None):
        if queue:
            return queue.pop(0)
        return default

    def handle_upstream(self, request):
        path = request.url.path
        route = self.download_routes.get((request.url.host, path))
        if route is not None:
            self.download_route_requests.append(request)
            return route(request)
        if path == "/redirect.png" and request.url.host in fixtures.HOSTS.values():
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/private.png"})
        if path == "/miora/v1/capabilities":
            self.capability_requests.append(request)
            self.assert_miora_account(request)
            if self.capability_gate is not None:
                if self.capability_started is not None:
                    self.capability_started.set()
                self.capability_gate.wait(2)
            if self.caps_queue:
                action = self.caps_queue.pop(0)
                if isinstance(action, BaseException):
                    raise action
                status, payload, *rest = action
                return httpx.Response(status, json=payload,
                                      headers=rest[0] if rest else None)
            if self.caps_mode == "http_error":
                return httpx.Response(self.caps_status, json={
                    "code": self.caps_status, "msg": "capabilities unavailable",
                    "error_code": "CAP_DOWN", "requestId": "req-down"})
            if self.caps_mode == "invalid_json":
                return httpx.Response(200, content=b"not-json")
            if self.caps_mode == "envelope":
                return httpx.Response(200, json={"code": 10086, "msg": "能力目录拒绝",
                                                  "error_code": "CAP_REFUSED"})
            return httpx.Response(200, json=self.caps_payload)
        if path.startswith("/miora/uploads/"):
            self.miora_put_requests.append((request, request.read()))
            action = self.action(self.put_queue)
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, tuple):
                return httpx.Response(action[0], json=action[1])
            return httpx.Response(200, json={"uploaded": True})
        if path == "/miora/v1/uploads":
            body = json.loads(request.read() or b"{}")
            self.miora_upload_requests.append((request, body))
            self.assert_miora_account(request)
            action = self.action(self.upload_queue)
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, tuple):
                return httpx.Response(action[0], json=action[1])
            if isinstance(action, dict):
                return httpx.Response(200, json=action)
            if self.upload_payload is not None:
                return httpx.Response(200, json=self.upload_payload)
            digest = str(body.get("sha256") or "")
            key = "fk_" + digest[:16]
            reused = self.upload_mode == "reused"
            data = {"file_key": key, "reused": reused}
            if not reused:
                data["upload"] = {
                    "url": f"https://{request.url.host}/miora/uploads/{key}",
                    "method": "PUT", "headers": {"X-Upload-Token": "synthetic-up"}}
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": data})
        if path == "/miora/v1/tasks":
            body = json.loads(request.read() or b"{}")
            self.miora_submit_requests.append((request, body))
            self.assert_miora_account(request)
            action = self.action(self.submit_queue)
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, tuple):
                return httpx.Response(action[0], json=action[1])
            if isinstance(action, dict):
                return httpx.Response(200, json=action)
            if self.submit_payload is not None:
                return httpx.Response(200, json=self.submit_payload)
            self.task_counter += 1
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {
                "task_id": f"task-{self.task_counter}", "status": "processing",
                "next_poll_after_ms": 100}})
        if path == "/miora/v1/tasks/batch-get":
            body = json.loads(request.read() or b"{}")
            self.miora_batch_requests.append((request, body))
            self.assert_miora_account(request)
            task_id = (body.get("task_ids") or [None])[0]
            action = self.action(self.poll_queue)
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, tuple):
                return httpx.Response(action[0], json=action[1])
            if isinstance(action, dict):
                task = action
            else:
                task = {
                    "task_id": task_id, "status": "succeeded",
                    "artifacts": [{"kind": "image", "url": f"{COS}/miora-result.png",
                                   "mime_type": "image/png"}],
                    "billing": {"actual_credit": 2.5},
                }
            if task.get("task_id") is None:
                task = {**task, "task_id": task_id}
            encoded = json.dumps({"code": 0, "msg": "ok", "data": {"tasks": [task]}}).encode()
            return httpx.Response(200, content=encoded,
                                  headers={"Content-Type": "application/json"})
        match = path.startswith("/miora/v1/tasks/") and path.endswith("/cancel")
        if match:
            body = json.loads(request.read() or b"{}")
            self.miora_cancel_requests.append((request, body))
            self.assert_miora_account(request)
            action = self.action(self.cancel_queue)
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, tuple):
                return httpx.Response(action[0], json=action[1])
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})
        return self.handle_legacy_upstream(request)

    # -- pure contracts and cache -------------------------------------------------------

    def test_capability_parser_and_static_models(self):
        payload = static_caps()
        payload["data"]["capabilities"][0]["models"].extend(
            miora_media.static_image_capability_payload("intl")["models"])
        parsed = miora_media.parse_capabilities(payload)
        info = parsed["image.generate"]["models"]["hy-image-3.5"]
        self.assertEqual(parsed["image.generate"]["default_model"], "hy-image-3.5")
        self.assertEqual(info["allowed_resolutions"], ("2K",))
        self.assertEqual(info["max_reference_images"], 5)
        self.assertFalse(info["supports_background"])
        self.assertEqual(info["size_constraint"]["maxPixels"], 4194304)
        preview = parsed["image.generate"]["models"]["hy-image-3.5-preview"]
        self.assertEqual(preview["max_reference_images"], 10)
        self.assertEqual(preview["allowed_resolutions"], ("1K", "1.5K", "2K"))
        f = parsed["image.generate"]["models"]["hy-image-3.5-f"]
        self.assertEqual(f["max_reference_images"], 20)
        self.assertIn("16:9", f["aspect_ratios"])
        official = parsed["image.generate"]["models"]["hy-image-3.5-official"]
        self.assertEqual(official["max_reference_images"], 5)
        # aspectRatioSizes is retained for resolution/aspect validation.
        sized = copy.deepcopy(payload)
        raw = sized["data"]["capabilities"][0]["models"][0]
        raw["capabilities"]["aspectRatioSizes"] = {"1:1": {"2K": "2048x2048"}}
        parsed_sized = miora_media.parse_capabilities(sized)
        self.assertEqual(parsed_sized["image.generate"]["models"]["hy-image-3.5"]
                         ["aspect_ratio_sizes"]["1:1"]["2K"], "2048x2048")
        with self.assertRaises(miora_media.MioraUpstreamError) as caught:
            miora_media.parse_capabilities({"code": 10001, "msg": "拒绝", "error_code": "E1"})
        self.assertEqual(caught.exception.upstream_code, "E1")
        self.assertEqual(caught.exception.message, "拒绝")

    def test_capability_cache_success_ttl_and_failure_backoff(self):
        now = [10.0]
        cache = miora_media.CapabilityCache(ttl_seconds=60, clock=lambda: now[0],
                                            failure_ttl_seconds=15)
        cache.put("cn-cli:acct", {"ok": True})
        self.assertEqual(cache.get("cn-cli:acct"), {"ok": True})
        now[0] += 59.9
        self.assertIsNotNone(cache.get("cn-cli:acct"))
        now[0] += 0.2
        self.assertIsNone(cache.get("cn-cli:acct"))
        # Failed lookups use a short negative cache and a later success clears it.
        failure = RuntimeError("capabilities down")
        cache.put_failure("cn-cli:acct", failure)
        self.assertIs(cache.get_failure("cn-cli:acct"), failure)
        now[0] += 14.9
        self.assertIs(cache.get_failure("cn-cli:acct"), failure)
        now[0] += 0.2
        self.assertIsNone(cache.get_failure("cn-cli:acct"))
        cache.put_failure("cn-cli:acct", failure)
        cache.put("cn-cli:acct", {"ok": True})
        self.assertIsNone(cache.get_failure("cn-cli:acct"))
        self.assertEqual(cache.get("cn-cli:acct"), {"ok": True})
        self.assertGreaterEqual(miora_media.CAPABILITY_FAILURE_BACKOFF_SECONDS, 15.0)
        self.assertLessEqual(miora_media.CAPABILITY_FAILURE_BACKOFF_SECONDS, 30.0)

    def test_normalization_and_reference_params_contract(self):
        self.assertEqual(miora_media.normalize_size(" 2048 x 2048 "), "2048x2048")
        self.assertEqual(miora_media.normalize_size("2048×2048"), "2048x2048")
        self.assertEqual(miora_media.normalize_size("2048*2048"), "2048x2048")
        self.assertEqual(miora_media.normalize_size("02048x02048"), "2048x2048")
        self.assertEqual(miora_media.normalize_size("8x8"), "8x8")
        self.assertEqual(miora_media.normalize_size(" 8 x 8 "), "8x8")
        self.assertEqual(miora_media.normalize_resolution("2k", ("2K",)), "2K")
        self.assertEqual(
            miora_media.normalize_resolution("1.5k", ("1K", "1.5K", "2K")), "1.5K")
        self.assertEqual(miora_media.normalize_resolution("1440p", ("2K",)), "2K")
        for value, expected in (
                ("16/9", "16:9"), ("16：9", "16:9"), (" 16 × 9 ", "16:9"),
                ("16x9", "16:9"), ("16X9", "16:9"), ("16*9", "16:9"),
                ("32:18", "16:9"), (" 4 : 5 ", "4:5"), ("1.5:1", "1.5:1")):
            allowed = ("1.5:1",) if value == "1.5:1" else (
                "1:1", "4:5", "16:9", "21:9")
            self.assertEqual(miora_media.normalize_aspect_ratio(value, allowed),
                             expected, value)
        info = miora_media.static_image_model_info("hy-image-3.5")
        params = miora_media.validate_image_params(
            info, "x", tool="edit_image",
            references=["fk_a", {"file_key": " fk_b "}])
        self.assertEqual(params["references"],
                         [{"file_key": "fk_a"}, {"file_key": "fk_b"}])
        self.assertEqual(miora_media.reference_params(info, [" fk_1 "]),
                         [{"file_key": "fk_1"}])
        for bad in ([{}], [{"file_key": "  "}], ["", "fk_a"]):
            with self.assertRaises(ValueError):
                miora_media.reference_params(info, bad)

    def test_reference_dns_failure_is_rejected_without_request(self):
        before_clients = self.async_client_calls
        self.dns_queue = [socket.gaierror("synthetic dns failure")]
        failed = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": "https://missing.example/ref.png"}]})
        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertIn("域名解析", failed.json()["error"]["message"])
        self.assertEqual(self.async_client_calls, before_clients)
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.dns_requests[-1], ("missing.example", 443))
        self.dns_queue = [[]]
        empty = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": "https://empty.example/ref.png"}]})
        self.assertEqual(empty.status_code, 400, empty.text)
        self.assertIn("域名解析", empty.json()["error"]["message"])
        self.assertEqual(self.async_client_calls, before_clients)
        self.assertEqual(self.miora_upload_requests, [])

    def test_reference_dns_private_addresses_are_rejected_without_request(self):
        before_clients = self.async_client_calls
        self.dns_queue = [[(socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                            ("::ffff:127.0.0.1", 443))]]
        mapped = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": "https://nip.example/ref.png"}]})
        self.assertEqual(mapped.status_code, 400, mapped.text)
        self.assertIn("内网地址", mapped.json()["error"]["message"])
        self.assertEqual(self.async_client_calls, before_clients)
        # Every resolved address is checked, not only the first one.
        self.dns_queue = [[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443)),
        ]]
        mixed = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": "https://mixed.example/ref.png"}]})
        self.assertEqual(mixed.status_code, 400, mixed.text)
        self.assertIn("内网地址", mixed.json()["error"]["message"])
        self.assertEqual(self.async_client_calls, before_clients)
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.download_route_requests, [])

    def test_reference_dns_multicast_and_reserved_addresses_are_rejected(self):
        before_clients = self.async_client_calls
        for raw in ("224.0.0.1", "ff02::1", "64:ff9b::127.0.0.1"):
            self.dns_queue = [[
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (raw, 443, 0, 0)),
            ]]
            result = self.client.post("/v1/images/edits", json={
                "prompt": "edit",
                "images": [{"image_url": "https://blocked.example/ref.png"}]})
            self.assertEqual(result.status_code, 400, (raw, result.text))
            self.assertIn("内网地址", result.json()["error"]["message"])
        self.assertEqual(self.async_client_calls, before_clients)
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.download_route_requests, [])

    def test_reference_download_shares_deadline_across_redirects(self):
        clock = {"now": 100.0}
        dns_timeouts, http_timeouts = [], []
        info = miora_media.static_image_model_info("hy-image-3.5")
        replies = [
            (301, {"location": "https://second.example/final.png"}),
            (200, {}),
        ]

        class FakeResponse:
            def __init__(self, status, headers):
                self.status_code = status
                self.headers = headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                yield PNG_BYTES

        class FakeClient:
            def __init__(self, **kwargs):
                http_timeouts.append(kwargs["timeout"])

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                status, headers = replies.pop(0)
                if status == 301:
                    clock["now"] += 2.5
                return FakeResponse(status, headers)

        async def fake_resolve(host, port, timeout=None):
            dns_timeouts.append(timeout)
            return "93.184.216.34"

        with patch.object(converter, "MEDIA_REFERENCE_TIMEOUT", 4.0), \
                patch.object(converter.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(converter, "_miora_resolve_reference_host",
                             side_effect=fake_resolve), \
                patch.object(converter, "_miora_reference_transport", return_value=object()), \
                patch.object(converter.httpx, "AsyncClient", FakeClient):
            data, mime_type = asyncio.run(converter._miora_reference_bytes(
                "https://first.example/start.png", info, ""))
        self.assertEqual(data, PNG_BYTES)
        self.assertEqual(mime_type, "image/png")
        self.assertEqual(dns_timeouts, [2.5, 1.5])
        self.assertEqual(http_timeouts, [4.0, 1.5])

    def test_reference_download_deadline_expires_between_hops(self):
        clock = {"now": 200.0}
        calls = []
        info = miora_media.static_image_model_info("hy-image-3.5")
        replies = [(301, {"location": "https://second.example/final.png"})]

        class FakeResponse:
            def __init__(self, status, headers):
                self.status_code = status
                self.headers = headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                yield PNG_BYTES

        class FakeClient:
            def __init__(self, **kwargs):
                calls.append(("client", kwargs["timeout"]))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                status, headers = replies.pop(0)
                clock["now"] += 4.0
                return FakeResponse(status, headers)

        async def fake_resolve(host, port, timeout=None):
            calls.append(("dns", timeout))
            return "93.184.216.34"

        with patch.object(converter, "MEDIA_REFERENCE_TIMEOUT", 3.0), \
                patch.object(converter.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(converter, "_miora_resolve_reference_host",
                             side_effect=fake_resolve), \
                patch.object(converter, "_miora_reference_transport", return_value=object()), \
                patch.object(converter.httpx, "AsyncClient", FakeClient):
            with self.assertRaises(converter.HTTPException) as caught:
                asyncio.run(converter._miora_reference_bytes(
                    "https://first.example/start.png", info, ""))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("下载超时", caught.exception.detail["error"]["message"])
        self.assertEqual(calls, [("dns", 2.5), ("client", 3.0)])

    def test_reference_chunk_read_timeout_uses_shared_deadline(self):
        info = miora_media.static_image_model_info("hy-image-3.5")
        started = []

        class SlowResponse:
            status_code = 200
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self, size):
                started.append(True)
                await asyncio.sleep(1.0)
                yield PNG_BYTES

        class FakeClient:
            def __init__(self, **kwargs):
                self.timeout = kwargs["timeout"]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                return SlowResponse()

        async def fake_resolve(host, port, timeout=None):
            return "93.184.216.34"

        with patch.object(converter, "MEDIA_REFERENCE_TIMEOUT", 0.1), \
                patch.object(converter, "_miora_resolve_reference_host",
                             side_effect=fake_resolve), \
                patch.object(converter, "_miora_reference_transport", return_value=object()), \
                patch.object(converter.httpx, "AsyncClient", FakeClient):
            with self.assertRaises(converter.HTTPException) as caught:
                asyncio.run(converter._miora_reference_bytes(
                    "https://slow.example/ref.png", info, ""))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("下载超时", caught.exception.detail["error"]["message"])
        self.assertTrue(started)

    def test_reference_dns_resolves_once_and_pins_connection_ip(self):
        self.dns_map = {"ref.example": "93.184.216.34"}
        self.download_routes[("ref.example", "/ref.png")] = (
            lambda request: httpx.Response(200, content=PNG_BYTES))
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": "https://ref.example/ref.png"}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.dns_requests, [("ref.example", 443)])
        self.assertEqual(len(self.pinned_transports), 1)
        transport = self.pinned_transports[0]
        self.assertIsInstance(transport, httpx.AsyncHTTPTransport)
        self.assertIsInstance(transport._pool, httpcore.AsyncConnectionPool)
        backend = transport._pool._network_backend
        self.assertIsInstance(backend, converter._MioraPinnedBackend)
        self.assertEqual((backend.host, backend.address), ("ref.example", "93.184.216.34"))
        pinned_options = [item for item in self.async_client_options
                          if isinstance(item.get("transport"), httpx.AsyncHTTPTransport)]
        self.assertEqual(len(pinned_options), 1)
        self.assertFalse(pinned_options[0]["trust_env"])
        # The HTTP layer receives the verified IP, never the hostname.
        async def connect():
            with patch.object(converter.httpcore.AnyIOBackend, "connect_tcp",
                              new=AsyncMock(return_value="stream")) as connect_mock:
                outcome = await backend.connect_tcp("ref.example", 443)
                self.assertEqual(outcome, "stream")
                self.assertEqual(connect_mock.await_args.args[0], "93.184.216.34")
                with self.assertRaises(httpcore.ConnectError):
                    await backend.connect_tcp("other.example", 443)
        asyncio.run(connect())

    def test_reference_redirect_re_resolves_and_pins_each_hop(self):
        self.dns_map = {"first.example": "93.184.216.34", "second.example": "8.8.8.8"}
        self.download_routes[("first.example", "/start.png")] = (
            lambda request: httpx.Response(302, headers={
                "Location": "https://second.example/final.png"}))
        self.download_routes[("second.example", "/final.png")] = (
            lambda request: httpx.Response(200, content=PNG_BYTES))
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit",
            "images": [{"image_url": "https://first.example/start.png"}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.dns_requests, [("first.example", 443), ("second.example", 443)])
        self.assertEqual(len(self.pinned_transports), 2)
        backends = [item._pool._network_backend for item in self.pinned_transports]
        self.assertEqual([(item.host, item.address) for item in backends],
                         [("first.example", "93.184.216.34"), ("second.example", "8.8.8.8")])
        self.assertEqual([item.url.host for item in self.download_route_requests],
                         ["first.example", "second.example"])
        self.assertEqual(self.miora_upload_requests[-1][0].url.host, "copilot.tencent.com")

    def test_reference_data_uri_scheme_is_case_insensitive(self):
        upper = "DATA:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": upper}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(self.miora_upload_requests), 1)
        self.assertEqual(self.dns_requests, [])

    def test_reference_invalid_port_is_rejected_without_dns(self):
        self.dns_requests.clear()
        for url in ("https://ref.example:99999/ref.png", "https://ref.example:0/ref.png"):
            result = self.client.post("/v1/images/edits", json={
                "prompt": "edit", "images": [{"image_url": url}]})
            self.assertEqual(result.status_code, 400, result.text)
            self.assertIn("端口", result.json()["error"]["message"])
        self.assertEqual(self.dns_requests, [])

    def test_request_shaping_legacy_vs_capability_and_defaults(self):
        self.assertEqual(media_generation.DEFAULT_IMAGE_MODEL, "hy-image-3.5")
        self.assertEqual(media_generation.DEFAULT_IMAGE_EDIT_MODEL, "hy-image-3.5")
        # Legacy static model keeps /v2/images and the old 1024 default; no capability fetch.
        legacy = self.client.post("/v1/images/generations",
                                  json={"model": "hunyuan-image-v3.0", "prompt": "a cat"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(self.capability_requests, [])
        self.assertEqual(self.media_requests[-1].url.path, "/v2/images/generations")
        sent = json.loads(self.media_requests[-1].read())
        self.assertEqual(sent["size"], "1024x1024")
        self.assertEqual(sent["model"], "hunyuan-image-v3.0")
        # Default capability model omits size/resolution/aspect and uses Miora tasks.
        default = self.client.post("/v1/images/generations", json={"prompt": "a cat"})
        self.assertEqual(default.status_code, 200, default.text)
        self.assertEqual(len(self.capability_requests), 1)
        submit = self.miora_submit_requests[-1]
        body = submit[1]
        self.assertEqual(body["capability"], "image.generate")
        self.assertEqual(body["model"], "hy-image-3.5")
        self.assertEqual(body["params"], {"prompt": "a cat"})
        self.assertTrue(submit[0].headers.get("idempotency-key"))
        result = default.json()
        self.assertEqual(result["usage"], {"credit": 2.5})
        self.assertEqual(result["data"][0]["revised_prompt"] if "revised_prompt" in result["data"][0] else None, None)
        self.assertEqual(self.store.list_assets(ttl_hours=72)["items"][0]["model"], "hy-image-3.5")

    def test_capability_resolution_aspect_size_validation(self):
        for payload, expected in (
                ({"prompt": "x", "resolution": "2K", "aspect_ratio": "1:1"},
                 {"prompt": "x", "resolution": "2K", "aspect_ratio": "1:1"}),
                ({"prompt": "x", "resolution": "2k", "aspect_ratio": "16/9"},
                 {"prompt": "x", "resolution": "2K", "aspect_ratio": "16:9"}),
                ({"prompt": "x", "resolution": "2K", "aspect_ratio": "16：9"},
                 {"prompt": "x", "resolution": "2K", "aspect_ratio": "16:9"}),
                ({"prompt": "x", "resolution": "2K", "aspect_ratio": " 32 / 18 "},
                 {"prompt": "x", "resolution": "2K", "aspect_ratio": "16:9"}),
                ({"prompt": "x", "size": "2048x2048"},
                 {"prompt": "x", "size": "2048x2048"}),
                ({"prompt": "x", "size": " 2048 x 2048 "},
                 {"prompt": "x", "size": "2048x2048"}),
                ({"prompt": "x", "size": "2048×2048"},
                 {"prompt": "x", "size": "2048x2048"}),
                ({"prompt": "x", "size": "2048*2048"},
                 {"prompt": "x", "size": "2048x2048"}),
                ({"prompt": "x", "quality": "high"},
                 {"prompt": "x", "quality": "high"})):
            before = len(self.miora_submit_requests)
            result = self.client.post("/v1/images/generations", json=payload)
            self.assertEqual(result.status_code, 200, (payload, result.text))
            self.assertEqual(len(self.miora_submit_requests), before + 1)
            self.assertEqual(self.miora_submit_requests[-1][1]["params"], expected)
        invalid = [
            {"prompt": "x", "resolution": "1K"},
            {"prompt": "x", "aspect_ratio": "99:1"},
            {"prompt": "x", "aspect_ratio": "16/0"},
            {"prompt": "x", "size": "1024x1024"},
            {"prompt": "x", "size": "0x0"},
            {"prompt": "x", "size": "2048x2048", "resolution": "2K"},
            {"prompt": "x", "size": "2048x2048", "aspect_ratio": "1:1"},
            {"prompt": "x", "background": "opaque"},
            {"prompt": "x", "background": "transparent"},
            {"prompt": "x", "size": "bad"},
        ]
        before = len(self.miora_submit_requests)
        for payload in invalid:
            result = self.client.post("/v1/images/generations", json=payload)
            self.assertEqual(result.status_code, 400, (payload, result.text))
            self.assertIn("error", result.json())
        self.assertEqual(len(self.miora_submit_requests), before)
        # A model advertising background support accepts transparent.
        self.configure_capability_model("hy-image-3.5", supportsBackground=True)
        ok = self.client.post("/v1/images/generations",
                              json={"prompt": "x", "background": "transparent"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self.miora_submit_requests[-1][1]["params"]["background"], "transparent")

    def test_models_listing_includes_capability_models(self):
        expected = {
            "hy-image-3.5", "hy-image-3.5-preview", "hy-image-3.5-f", "hy-image-3.5-official",
            "minimax-image-h3", "minimax-image-h3-highspeed", "kling-image-v4",
            "seedream-image-v5.5", "seedream-5.0-pro", "nano-banana-3", "nano-banana-2.1",
            "midjourney-v7", "midjourney-v8.1", "midjourney-v8.2",
        }
        public = {item["id"]: item for item in self.client.get("/v1/models").json()["data"]}
        self.assertTrue(expected <= set(public))
        for model in expected:
            self.assertEqual(public[model]["media_kinds"], ["image", "edit"])
        details = {item["id"]: item for item in converter.media_model_details()}
        self.assertTrue(expected <= set(details))
        self.assertEqual(details["hy-image-3.5"]["media_defaults"], ["image", "edit"])
        self.assertEqual(details["hy-image-3.5-preview"]["media_sources"], ["static"])

    def test_capability_model_absent_from_account_catalog_is_accepted(self):
        self.account_catalogs({"cn-cli": []}, serves={"cn-cli": []})
        result = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.miora_submit_requests[-1][1]["model"], "hy-image-3.5-preview")
        self.assertEqual(self.capability_requests[-1].url.path, "/miora/v1/capabilities")

    def test_dynamic_catalog_image_model_uses_discovered_capabilities(self):
        # A catalog-only image model takes the capability path when upstream advertises it.
        payload = static_caps()
        payload["data"]["capabilities"][0]["models"].append({
            "model_id": "future-image", "label": "Future Image", "content_type": "image",
            "default": False,
            "capabilities": {
                "allowedResolutions": ["1K"], "aspectRatios": ["1:1"],
                "defaultResolution": "1K", "defaultAspectRatio": "1:1",
                "supportedTools": ["text_to_image"], "supportsReferenceImages": False,
                "maxReferenceImages": 0, "referenceImagesRange": {"min": 0, "max": 0},
            },
        })
        self.caps_payload = payload
        converter.CONFIG["miora_capability_cache"] = None
        self.account_catalogs({"cn-cli": [fixtures.model("shared-model")]},
                              serves={"cn-cli": [{"id": "future-image", "tags": ["text-to-image"]}]})
        result = self.client.post("/v1/images/generations",
                                  json={"model": "future-image", "prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.miora_submit_requests[-1][1]["model"], "future-image")
        self.assertEqual(self.miora_submit_requests[-1][1]["params"], {"prompt": "x"})
        self.assertEqual(self.media_requests, [])

    def test_dynamic_catalog_image_model_falls_back_when_capability_unlisted_or_fails(self):
        self.account_catalogs({"cn-cli": [fixtures.model("shared-model")]},
                              serves={"cn-cli": [{"id": "future-image",
                                                  "tags": ["text-to-image"]}]})
        unlisted = self.client.post("/v1/images/generations",
                                    json={"model": "future-image", "prompt": "x"})
        self.assertEqual(unlisted.status_code, 200, unlisted.text)
        self.assertEqual(self.media_requests[-1].url.path, "/v2/images/generations")
        self.assertEqual(json.loads(self.media_requests[-1].read())["model"], "future-image")
        self.assertEqual(self.miora_submit_requests, [])
        self.assertEqual(len(self.capability_requests), 1)
        converter.CONFIG["miora_capability_cache"] = None
        self.caps_mode = "http_error"
        failed = self.client.post("/v1/images/generations",
                                  json={"model": "future-image", "prompt": "x"})
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(self.media_requests[-1].url.path, "/v2/images/generations")
        self.assertEqual(self.miora_submit_requests, [])
        self.assertEqual(len(self.capability_requests), 2)

    def test_capability_only_models_fail_when_capability_is_unavailable(self):
        self.caps_mode = "http_error"
        before = len(self.media_requests)
        for model in ("hy-image-3.5-preview", "hy-image-3.5-f", "hy-image-3.5-official"):
            result = self.client.post("/v1/images/generations",
                                      json={"model": model, "prompt": "x"})
            self.assertEqual(result.status_code, 503, (model, result.text))
        self.assertEqual(len(self.media_requests), before)
        self.assertEqual(self.miora_submit_requests, [])

    def test_capability_fetch_cache_and_failure_backoff(self):
        now = [0.0]
        converter.CONFIG["miora_capability_cache"] = miora_media.CapabilityCache(
            clock=lambda: now[0])
        self.client.post("/v1/images/generations", json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.client.post("/v1/images/generations", json={"model": "hy-image-3.5-preview", "prompt": "y"})
        self.assertEqual(len(self.capability_requests), 1)
        self.assertEqual(len(self.miora_submit_requests), 2)
        self.capability_requests.clear()
        self.miora_submit_requests.clear()
        converter.CONFIG["miora_capability_cache"] = miora_media.CapabilityCache(
            clock=lambda: now[0])
        self.caps_mode = "http_error"
        failed = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertEqual(failed.json()["error"]["upstream_code"], "CAP_DOWN")
        self.assertIn("capabilities unavailable", failed.json()["error"]["message"])
        self.assertEqual(len(self.capability_requests), 1)
        # Within the short backoff even a now-healthy endpoint is not queried again.
        self.caps_mode = "ok"
        still = self.client.post("/v1/images/generations",
                                 json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(still.status_code, 503, still.text)
        self.assertEqual(len(self.capability_requests), 1)
        # Legacy fallback models also use the cached failure without another wait.
        legacy = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5", "prompt": "x"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(self.media_requests[-1].url.path, "/v2/images/generations")
        self.assertEqual(len(self.capability_requests), 1)
        self.assertEqual(self.miora_submit_requests, [])
        # After the backoff expires capability discovery recovers.
        now[0] += miora_media.CAPABILITY_FAILURE_BACKOFF_SECONDS
        ok = self.client.post("/v1/images/generations",
                              json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(len(self.capability_requests), 2)
        cached = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(cached.status_code, 200, cached.text)
        self.assertEqual(len(self.capability_requests), 2)

    def test_capability_failure_backoff_with_multiple_accounts(self):
        self.add_account("cn2", "cn-cli")
        self.configure_media(profiles=("cn-cli", "cn2"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        now = [0.0]
        converter.CONFIG["miora_capability_cache"] = miora_media.CapabilityCache(
            clock=lambda: now[0])
        self.caps_mode = "http_error"
        first = self.client.post("/v1/images/generations",
                                 json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(first.status_code, 503, first.text)
        self.assertEqual(len(self.capability_requests), 2)
        self.caps_mode = "ok"
        second = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(second.status_code, 503, second.text)
        self.assertEqual(len(self.capability_requests), 2)
        now[0] += miora_media.CAPABILITY_FAILURE_BACKOFF_SECONDS
        third = self.client.post("/v1/images/generations",
                                 json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(third.status_code, 200, third.text)
        self.assertEqual(len(self.capability_requests), 3)

    def test_capability_auth_failures_are_not_cached_and_recover_after_auth(self):
        self.assertTrue(converter._miora_capability_failure_cacheable(
            converter.UpstreamHTTPError(503, b'{"code":503,"msg":"down"}')))
        self.assertFalse(converter._miora_capability_failure_cacheable(
            converter.UpstreamHTTPError(401, b'{"code":401,"msg":"auth"}')))
        self.assertFalse(converter._miora_capability_failure_cacheable(
            converter.UpstreamHTTPError(403, b'{"code":403,"msg":"auth"}')))
        self.assertFalse(converter._miora_capability_failure_cacheable(
            converter.UpstreamHTTPError(403, b'{"code":11140,"msg":"restricted"}')))
        self.caps_queue = [(401, {"code": 401, "msg": "token expired"})]
        first = self.client.post("/v1/images/generations",
                                 json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(first.status_code, 401, first.text)
        self.assertEqual(len(self.capability_requests), 1)
        cache = converter._miora_capability_cache()
        key = converter._miora_cache_key("cn-cli", self.entries["cn-cli"]["cm"].get_headers())
        self.assertIsNone(cache.get_failure(key))
        cm = self.entries["cn-cli"]["cm"]
        self.pool.clear_cooldowns(cm)
        second = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(len(self.capability_requests), 2)
        self.assertEqual(len(self.miora_submit_requests), 1)

    def test_cached_capability_failure_skips_health_and_preserves_error(self):
        converter.CONFIG["miora_capability_cache"] = miora_media.CapabilityCache()
        self.caps_mode = "http_error"
        with patch.object(converter, "_miora_capability_error_health",
                          wraps=converter._miora_capability_error_health) as health:
            first = self.client.post("/v1/images/generations",
                                     json={"model": "hy-image-3.5-preview", "prompt": "x"})
            self.assertEqual(first.status_code, 503, first.text)
            second = self.client.post("/v1/images/generations",
                                      json={"model": "hy-image-3.5-preview", "prompt": "x"})
            self.assertEqual(second.status_code, 503, second.text)
            self.assertEqual(health.call_count, 1)
        self.assertEqual(len(self.capability_requests), 1)
        self.assertEqual(second.json()["error"]["upstream_code"], "CAP_DOWN")
        self.assertIn("capabilities unavailable", second.json()["error"]["message"])

    def test_capability_single_flight_on_cold_cache(self):
        converter.CONFIG["miora_capability_cache"] = miora_media.CapabilityCache()
        headers = self.entries["cn-cli"]["cm"].get_headers()
        self.capability_gate = threading.Event()
        self.capability_started = threading.Event()
        try:
            with patch.object(self, "assert_miora_account", lambda request: None):
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    first = pool.submit(converter._fetch_miora_capabilities,
                                        headers, "cn-cli", "")
                    self.assertTrue(self.capability_started.wait(2))
                    second = pool.submit(converter._fetch_miora_capabilities,
                                         headers, "cn-cli", "")
                    self.capability_gate.set()
                    results = [first.result(timeout=5), second.result(timeout=5)]
        finally:
            self.capability_gate = None
            self.capability_started = None
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.capability_requests), 1)

    def test_capability_rate_limit_preserves_retry_after(self):
        converter.CONFIG["miora_capability_cache"] = miora_media.CapabilityCache()
        self.caps_queue = [(429, {"code": 429, "msg": "rate limited", "error_code": "RATE"},
                            {"Retry-After": "12"})]
        first = self.client.post("/v1/images/generations",
                                 json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(first.status_code, 429, first.text)
        self.assertEqual(first.headers.get("retry-after"), "12")
        error = first.json()["error"]
        self.assertEqual(error["upstream_code"], "RATE")
        self.assertEqual(error["retry_after_seconds"], 12)
        # The negative cache also preserves Retry-After and the original fields.
        second = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(second.status_code, 429, second.text)
        self.assertEqual(second.headers.get("retry-after"), "12")
        self.assertEqual(second.json()["error"]["retry_after_seconds"], 12)
        self.assertEqual(second.json()["error"]["upstream_code"], "RATE")
        self.assertEqual(len(self.capability_requests), 1)

    def test_capability_credential_refresh_failure_is_503(self):
        cm = self.entries["cn-cli"]["cm"]
        with patch.object(cm, "get_headers", side_effect=RuntimeError("refresh failed")):
            pooled = self.client.post("/v1/images/generations",
                                      json={"model": "hy-image-3.5-preview", "prompt": "x"})
            self.assertEqual(pooled.status_code, 503, pooled.text)
            self.assertIn("令牌刷新失败", pooled.json()["error"]["message"])
            self.assertEqual(self.capability_requests, [])
            with patch.dict(converter.CONFIG, {"cred": cm, "cred_pool": None}):
                single = self.client.post("/v1/images/generations",
                                          json={"model": "hy-image-3.5-preview", "prompt": "x"})
                self.assertEqual(single.status_code, 503, single.text)
                self.assertIn("令牌刷新失败", single.json()["error"]["message"])
        self.assertEqual(self.capability_requests, [])

    def test_legacy_fallback_rejects_capability_only_params(self):
        self.caps_mode = "http_error"
        for field, value in (("resolution", "2K"), ("aspect_ratio", "16:9"),
                             ("background", "transparent")):
            before_media = len(self.media_requests)
            result = self.client.post("/v1/images/generations", json={
                "model": "hy-image-3.5", "prompt": "x", field: value})
            self.assertEqual(result.status_code, 400, (field, result.text))
            self.assertIn("resolution", result.json()["error"]["message"])
            self.assertEqual(len(self.media_requests), before_media)
        self.assertEqual(self.miora_submit_requests, [])

    def test_dynamic_catalog_fallback_rejects_capability_only_params(self):
        self.account_catalogs({"cn-cli": [fixtures.model("shared-model")]},
                              serves={"cn-cli": [{"id": "future-image",
                                                  "tags": ["text-to-image"]}]})
        before_media = len(self.media_requests)
        for field, value in (("resolution", "2K"), ("aspect_ratio", "16:9"),
                             ("background", "transparent")):
            result = self.client.post("/v1/images/generations", json={
                "model": "future-image", "prompt": "x", field: value})
            self.assertEqual(result.status_code, 400, (field, result.text))
            self.assertEqual(len(self.media_requests), before_media)
        self.assertEqual(self.miora_submit_requests, [])
        # Without capability-only params the legacy fallback remains available.
        ok = self.client.post("/v1/images/generations", json={
            "model": "future-image", "prompt": "x"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(len(self.media_requests), before_media + 1)

    def test_capability_tool_support_is_required(self):
        self.configure_capability_model("hy-image-3.5-preview", supportedTools=["text_to_image"])
        result = self.client.post("/v1/images/edits", json={
            "model": "hy-image-3.5-preview", "prompt": "edit",
            "images": [{"image_url": DATA_URI}]})
        self.assertEqual(result.status_code, 400, result.text)
        self.assertEqual(result.json()["error"]["code"], "model_tool_not_supported")
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.miora_submit_requests, [])

    def test_new_capability_model_requires_capability_discovery(self):
        self.caps_mode = "http_error"
        before = len(self.media_requests)
        result = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(result.status_code, 503, result.text)
        self.assertEqual(result.json()["error"]["upstream_code"], "CAP_DOWN")
        self.assertEqual(len(self.media_requests), before)
        self.assertEqual(self.miora_submit_requests, [])

    def test_legacy_static_model_falls_back_when_capability_fetch_fails(self):
        self.caps_mode = "http_error"
        result = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5", "prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.capability_requests[-1].url.path, "/miora/v1/capabilities")
        self.assertEqual(self.media_requests[-1].url.path, "/v2/images/generations")
        sent = json.loads(self.media_requests[-1].read())
        self.assertEqual(sent["model"], "hy-image-3.5")
        self.assertEqual(sent["size"], "1024x1024")
        self.assertEqual(self.miora_submit_requests, [])

    def test_unadvertised_legacy_model_falls_back_but_new_model_fails(self):
        self.remove_capability_model("hy-image-3.5")
        self.remove_capability_model("hy-image-3.5-preview")
        legacy = self.client.post("/v1/images/generations",
                                  json={"model": "hy-image-3.5", "prompt": "x"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(self.media_requests[-1].url.path, "/v2/images/generations")
        before = len(self.media_requests)
        missing = self.client.post("/v1/images/generations",
                                   json={"model": "hy-image-3.5-preview", "prompt": "x"})
        self.assertEqual(missing.status_code, 503, missing.text)
        self.assertEqual(missing.json()["error"]["code"], "capability_model_unavailable")
        self.assertEqual(len(self.media_requests), before)
        self.assertEqual(self.miora_submit_requests, [])

    def test_capability_n_gt_one_rejected_and_legacy_n_kept(self):
        rejected = self.client.post("/v1/images/generations",
                                    json={"prompt": "x", "n": 2})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertIn("n 必须为 1", rejected.json()["error"]["message"])
        self.assertEqual(self.miora_submit_requests, [])
        legacy = self.client.post("/v1/images/generations",
                                  json={"model": "hunyuan-image-v3.0", "prompt": "x", "n": 2})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(json.loads(self.media_requests[-1].read())["n"], 2)

    def test_capability_edits_references_upload_and_limits(self):
        five = [{"image_url": f"{COS}/ref-{index}.png"} for index in range(5)]
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": five[:1] + [{"image_url": DATA_URI}] * 4})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(self.miora_upload_requests), 5)
        for request, body in self.miora_upload_requests:
            self.assertEqual(request.extensions["timeout"]["read"], 60)
            self.assertEqual(body["mime_type"], "image/png")
            self.assertEqual(body["bytes"], len(PNG_BYTES))
            self.assertEqual(body["sha256"], hashlib.sha256(PNG_BYTES).hexdigest())
        self.assertEqual(len(self.miora_put_requests), 5)
        for request, content in self.miora_put_requests:
            self.assertEqual(request.method, "PUT")
            self.assertEqual(request.extensions["timeout"]["write"], 60)
            self.assertEqual(request.headers["x-upload-token"], "synthetic-up")
            self.assertEqual(content, PNG_BYTES)
        references = self.miora_submit_requests[-1][1]["params"]["references"]
        self.assertEqual(len(references), 5)
        self.assertTrue(all(isinstance(item, dict) and list(item) == ["file_key"]
                            and item["file_key"].startswith("fk_") for item in references))
        self.assertGreater(self.downloads, 0)
        # Official cap is 5: a sixth reference is rejected before upload/queue.
        uploads = len(self.miora_upload_requests)
        submits = len(self.miora_submit_requests)
        too_many = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": five + [{"image_url": DATA_URI}]})
        self.assertEqual(too_many.status_code, 400, too_many.text)
        self.assertIn("最多支持 5 张", too_many.json()["error"]["message"])
        self.assertEqual(len(self.miora_upload_requests), uploads)
        self.assertEqual(len(self.miora_submit_requests), submits)
        # Preview and intl variants advertise larger reference ranges in static metadata.
        self.assertEqual(miora_media.static_image_model_info("hy-image-3.5-preview")
                         ["max_reference_images"], 10)
        self.assertEqual(miora_media.static_image_model_info("hy-image-3.5-f")
                         ["max_reference_images"], 20)

    def test_capability_edits_reused_upload_skips_put(self):
        self.upload_mode = "reused"
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": DATA_URI}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(self.miora_upload_requests), 1)
        self.assertEqual(self.miora_put_requests, [])
        refs = self.miora_submit_requests[-1][1]["params"]["references"]
        digest = hashlib.sha256(PNG_BYTES).hexdigest()
        self.assertEqual(refs, [{"file_key": "fk_" + digest[:16]}])

    def test_reference_size_format_and_ssrf_rejections(self):
        # Data URI too large for a model whose preprocess cap is tiny.
        self.configure_capability_model("hy-image-3.5", referenceImagePreprocess={"maxSizeBytes": 32})
        for payload in (
                {"prompt": "edit", "images": [{"image_url": DATA_URI}]},
                {"prompt": "edit", "images": [{"image_url": "data:image/gif;base64,R0lGODlhAQABAAAAACw="}]},
                {"prompt": "edit", "images": [{"image_url": "http://127.0.0.1/private.png"}]},
                {"prompt": "edit", "images": [{"image_url": "http://169.254.169.254/latest/meta-data"}]},
                {"prompt": "edit", "images": [{"image_url": "data:image/png;base64,@@@"}]},
                {"prompt": "edit", "images": [{"image_url": "data:image/jpeg;base64," +
                                                           base64.b64encode(PNG_BYTES).decode("ascii")}]},
        ):
            result = self.client.post("/v1/images/edits", json=payload)
            self.assertEqual(result.status_code, 400, (payload, result.text))
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.miora_submit_requests, [])
        # A redirected reference may not point at an internal address.
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit",
            "images": [{"image_url": "https://copilot.tencent.com/redirect.png"}]})
        self.assertEqual(result.status_code, 400, result.text)
        self.assertIn("内网地址", result.json()["error"]["message"])
        self.assertEqual(self.miora_upload_requests, [])

    def test_reference_format_whitelist_and_download_failure(self):
        self.cos_handlers = [("bad.png", 200, b"<html>not image</html>")]
        bad = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": f"{COS}/bad.png"}]})
        self.assertEqual(bad.status_code, 400, bad.text)
        self.assertIn("PNG/JPEG/WebP", bad.json()["error"]["message"])
        self.cos_handlers = [("gone.png", 404)]
        gone = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": f"{COS}/gone.png"}]})
        self.assertEqual(gone.status_code, 502, gone.text)
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.miora_submit_requests, [])

    def test_capability_unsupported_fields_rejected(self):
        cases = [
            ("/v1/images/generations", {"prompt": "x", "foo": 1}),
            ("/v1/images/generations", {"prompt": "x", "input_fidelity": "high"}),
            ("/v1/images/edits", {"prompt": "x", "images": [{"image_url": DATA_URI}],
                                   "input_fidelity": "high"}),
            ("/v1/images/edits", {"prompt": "x", "images": [{"image_url": DATA_URI}],
                                   "mask": "x"}),
        ]
        for path, payload in cases:
            result = self.client.post(path, json=payload)
            self.assertEqual(result.status_code, 400, (path, payload, result.text))
        self.assertEqual(self.miora_upload_requests, [])
        self.assertEqual(self.miora_submit_requests, [])
        # Legacy edits still accept input_fidelity.
        legacy = self.client.post("/v1/images/edits", json={
            "model": "hunyuan-image-v2.0-general-edit", "prompt": "x",
            "images": [{"image_url": f"{COS}/source.png"}], "input_fidelity": "high"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertEqual(json.loads(self.media_requests[-1].read())["input_fidelity"], "high")

    def test_task_polling_success_delay_and_credit(self):
        self.poll_queue = [
            {"status": "processing", "next_poll_after_ms": 15000},
            {"status": "succeeded", "next_poll_after_ms": 10,
             "artifacts": [{"kind": "image", "url": f"{COS}/result.png",
                            "mime_type": "image/png"}],
             "billing": {"actual_credit": 1.25}},
        ]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertEqual(body["usage"], {"credit": 1.25})
        self.assertTrue(base64.b64decode(body["data"][0]["b64_json"]).startswith(b"\x89PNG"))
        self.assertEqual(len(self.miora_batch_requests), 2)
        delays = [call.args[0] for call in self.sleep.await_args_list]
        self.assertEqual(delays, [0.5, 10.0])

    def test_task_polling_success_persists_with_public_base_url(self):
        self.enterContext(patch.dict(converter.CONFIG, {
            "media_public_base_url": "https://media.example.com"}))
        result = self.client.post("/v1/images/generations",
                                  json={"prompt": "x", "response_format": "url"})
        self.assertEqual(result.status_code, 200, result.text)
        item = result.json()["data"][0]
        self.assertTrue(item["url"].startswith("https://media.example.com/v1/media/images/img_"))
        # Explicit b64_json skips persistence.
        before = self.store.usage(ttl_hours=72)["images"]["count"]
        explicit = self.client.post("/v1/images/generations",
                                    json={"prompt": "x", "response_format": "b64_json"})
        self.assertEqual(explicit.status_code, 200, explicit.text)
        self.assertIn("b64_json", explicit.json()["data"][0])
        self.assertEqual(self.store.usage(ttl_hours=72)["images"]["count"], before)

    def test_task_failure_cancelled_and_expired_artifacts_never_regenerate(self):
        self.poll_queue = [{"status": "failed", "error": {"message": "内容审核未通过",
                                                           "code": "CONTENT_BLOCKED"}}]
        failed = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(failed.status_code, 502, failed.text)
        self.assertIn("内容审核未通过", failed.json()["error"]["message"])
        self.assertEqual(failed.json()["error"]["upstream_code"], "CONTENT_BLOCKED")
        self.assertEqual(len(self.miora_submit_requests), 1)
        self.poll_queue = [{"status": "cancelled"}]
        cancelled = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(cancelled.status_code, 502, cancelled.text)
        self.assertEqual(cancelled.json()["error"]["code"], "task_cancelled")
        self.assertEqual(len(self.miora_submit_requests), 2)
        self.poll_queue = [{"status": "succeeded", "artifacts": [{
            "kind": "image", "url": f"{COS}/expired.png", "expired": True}]}]
        downloads_before = self.downloads
        expired = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(expired.status_code, 502, expired.text)
        self.assertEqual(expired.json()["error"]["code"], "artifact_expired")
        self.assertIn("过期", expired.json()["error"]["message"])
        self.assertEqual(self.downloads, downloads_before)
        self.assertEqual(len(self.miora_submit_requests), 3)

    def test_task_artifact_download_size_limit_and_credit_rules(self):
        # Artifact bytes over the 32 MiB cap fail without persistence.
        with patch.object(miora_media, "DEFAULT_ARTIFACT_MAX_BYTES", len(PNG_BYTES) - 1):
            too_big = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(too_big.status_code, 502, too_big.text)
        self.assertIn("大小上限", too_big.json()["error"]["message"])
        self.assertEqual(self.store.usage(ttl_hours=72)["images"]["count"], 0)
        # Non-finite or negative billing values are omitted; zero is preserved.
        for value, expected in ((float("nan"), None), (-1, None), (0, 0.0), (3, 3.0)):
            self.poll_queue = [{"status": "succeeded",
                                "artifacts": [{"kind": "image", "url": f"{COS}/a.png"}],
                                "billing": {"actual_credit": value}}]
            result = self.client.post("/v1/images/generations", json={"prompt": "x"})
            self.assertEqual(result.status_code, 200, result.text)
            if expected is None:
                self.assertNotIn("usage", result.json())
            else:
                self.assertEqual(result.json()["usage"], {"credit": expected})

    def test_task_timeout_cancels_across_the_wire(self):
        clock = [0.0]

        async def advance(delay):
            clock[0] += delay

        self.poll_queue = [{"status": "processing", "next_poll_after_ms": 2000}]
        with patch.object(converter, "MIORA_IMAGE_TIMEOUT", 1.0), \
                patch.object(converter, "_miora_sleep", side_effect=advance), \
                patch.object(converter.time, "monotonic", side_effect=lambda: clock[0]):
            result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 504, result.text)
        self.assertIn("超时", result.json()["error"]["message"])
        self.assertEqual(len(self.miora_submit_requests), 1)
        self.assertEqual(len(self.miora_cancel_requests), 1)
        cancel_request, cancel_body = self.miora_cancel_requests[0]
        self.assertEqual(cancel_request.method, "POST")
        self.assertEqual(cancel_request.extensions["timeout"]["read"], 10)
        self.assertTrue(cancel_request.url.path.endswith("/cancel"))
        self.assertEqual(cancel_body, {})

    def test_task_poll_error_cancels_and_never_regenerates(self):
        self.poll_queue = [(500, {"code": 500, "msg": "poll exploded"})] * 3
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(result.json()["error"]["message"], "poll exploded")
        self.assertEqual(len(self.miora_submit_requests), 1)
        self.assertEqual(len(self.miora_batch_requests), 3)
        self.assertEqual(len(self.miora_cancel_requests), 1)

    def test_task_poll_transient_errors_recover_without_cancel(self):
        self.poll_queue = [
            httpx.ReadTimeout("synthetic timeout"),
            (503, {"code": 503, "msg": "busy"}),
            {"status": "succeeded",
             "artifacts": [{"kind": "image", "url": f"{COS}/recovered.png"}]},
        ]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(self.miora_batch_requests), 3)
        self.assertEqual(self.miora_cancel_requests, [])
        self.assertTrue(any(call.args[0] == converter.MEDIA_MIORA_POLL_RETRY_DELAY
                            for call in self.sleep.await_args_list))

    def test_task_poll_permanent_business_error_cancels_immediately(self):
        self.poll_queue = [(200, {"code": 12345, "msg": "account blocked",
                                  "error_code": "ACCOUNT_BLOCKED"})]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 502, result.text)
        self.assertEqual(result.json()["error"]["upstream_code"], "ACCOUNT_BLOCKED")
        self.assertEqual(len(self.miora_batch_requests), 1)
        self.assertEqual(len(self.miora_cancel_requests), 1)

    def test_task_idempotency_keys_are_unique_per_request(self):
        self.client.post("/v1/images/generations", json={"prompt": "one"})
        self.client.post("/v1/images/generations", json={"prompt": "two"})
        keys = [request.headers.get("idempotency-key") for request, _ in self.miora_submit_requests]
        self.assertEqual(len(set(keys)), 2)
        self.assertTrue(all(keys))

    def test_submit_transport_timeout_is_not_replayed(self):
        self.add_account("cn2", "cn-cli")
        self.configure_media(profiles=("cn-cli", "cn2"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.submit_queue = [httpx.ReadTimeout("synthetic timeout")]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 502, result.text)
        self.assertEqual(len(self.miora_submit_requests), 1)

    def test_submit_server_error_parse_error_and_business_error_are_not_replayed(self):
        self.add_account("cn2", "cn-cli")
        self.configure_media(profiles=("cn-cli", "cn2"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.submit_queue = [(500, {"code": 500, "msg": "server exploded"})]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 500, result.text)
        self.assertEqual(len(self.miora_submit_requests), 1)
        self.submit_queue = [(200, {"not": "a task"})]
        parsed = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(parsed.status_code, 502, parsed.text)
        self.assertEqual(len(self.miora_submit_requests), 2)
        envelope = {"code": 12345, "msg": "余额不足", "error_code": "INSUFFICIENT",
                    "retryable": True, "retry_after_seconds": 3, "requestId": "r-1"}
        self.submit_queue = [(200, envelope)]
        business = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(business.status_code, 502, business.text)
        error = business.json()["error"]
        self.assertEqual(error["upstream_code"], "INSUFFICIENT")
        self.assertIn("余额不足", error["message"])
        self.assertTrue(error["retryable"])
        self.assertEqual(error["retry_after_seconds"], 3)
        self.assertEqual(business.headers.get("retry-after"), "3")
        self.assertEqual(len(self.miora_submit_requests), 3)

    def test_submit_explicit_refusal_fails_over_with_new_idempotency_key(self):
        self.add_account("cn2", "cn-cli")
        self.configure_media(profiles=("cn-cli", "cn2"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.submit_queue = [(401, {"code": 401, "msg": "token invalid"})]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(self.miora_submit_requests), 2)
        uids = [request.headers["x-user-id"] for request, _ in self.miora_submit_requests]
        self.assertEqual(len(set(uids)), 2)
        keys = [request.headers["idempotency-key"] for request, _ in self.miora_submit_requests]
        self.assertEqual(len(set(keys)), 2)
        self.assertGreater(self.entry_state(uids[0])["fail_until"], time.time())

    def test_submit_pre_send_connect_failure_can_fail_over(self):
        self.add_account("cn2", "cn-cli")
        self.configure_media(profiles=("cn-cli", "cn2"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.submit_queue = [httpx.ConnectError("synthetic connect failure")]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(self.miora_submit_requests), 2)

    def test_submit_restriction_code_isolates_without_replay(self):
        self.add_account("cn2", "cn-cli")
        self.install_policy()
        management = SimpleNamespace(gateway=SimpleNamespace(invalidate_model_table=lambda: None))
        self.enterContext(patch.dict(converter.CONFIG, {"management": management}))
        self.configure_media(profiles=("cn-cli", "cn2"))
        self.enterContext(patch.dict(converter.CONFIG, {"failover_max": 2}))
        self.submit_queue = [(403, {"code": 11140, "msg": "request illegal"})]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 403, result.text)
        self.assertEqual(result.json()["error"]["upstream_code"], 11140)
        self.assertEqual(len(self.miora_submit_requests), 1)
        uid = self.miora_submit_requests[0][0].headers["x-user-id"]
        entry = self.entry_state(uid)
        self.assertGreater(entry["fail_until"], time.time())
        self.assertTrue(entry["auto_disabled"])
        self.assertFalse(converter.model_policy.credential_enabled(converter.CONFIG, entry))

    def test_upload_error_envelope_and_http_refusal(self):
        self.upload_queue = [(200, {"code": 10001, "msg": "上传被拒绝",
                                     "error_code": "UPLOAD_REFUSED"})]
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": DATA_URI}]})
        self.assertEqual(result.status_code, 502, result.text)
        error = result.json()["error"]
        self.assertEqual(error["upstream_code"], "UPLOAD_REFUSED")
        self.assertIn("上传被拒绝", error["message"])
        self.assertEqual(self.miora_submit_requests, [])
        # Signed upload PUT failure never submits the task.
        self.upload_queue = []
        self.put_queue = [(500, {"msg": "upload failed"})]
        result = self.client.post("/v1/images/edits", json={
            "prompt": "edit", "images": [{"image_url": DATA_URI}]})
        self.assertEqual(result.status_code, 502, result.text)
        self.assertEqual(self.miora_submit_requests, [])

    def test_miora_error_envelope_http_status_mapping(self):
        self.submit_queue = [(429, {"code": 429, "msg": "rate limited", "error_code": "RATE",
                                    "retryable": True, "retry_after_seconds": 7})]
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 429, result.text)
        error = result.json()["error"]
        self.assertEqual(error["message"], "rate limited")
        self.assertEqual(error["upstream_code"], "RATE")
        self.assertEqual(error["code"], "RATE")
        self.assertTrue(error["retryable"])
        self.assertEqual(error["retry_after_seconds"], 7)
        self.assertEqual(result.headers.get("retry-after"), "7")

    def test_max_n_validation_and_forwards_n_with_multiple_artifacts(self):
        info = copy.deepcopy(miora_media.static_image_model_info("hy-image-3.5"))
        info["max_n"] = 2
        self.assertEqual(miora_media.validate_image_params(
            info, "x", tool="text_to_image", n=2), {"prompt": "x", "n": 2})
        self.assertNotIn("n", miora_media.validate_image_params(
            info, "x", tool="text_to_image", n=1))
        with self.assertRaises(ValueError):
            miora_media.validate_image_params(info, "x", tool="text_to_image", n=3)
        with self.assertRaises(ValueError):
            miora_media.validate_image_params(
                miora_media.static_image_model_info("hy-image-3.5"), "x",
                tool="text_to_image", n=2)
        with self.assertRaises(ValueError):
            miora_media.validate_image_params(
                miora_media.static_image_model_info("kling-image-v4"), "x",
                tool="text_to_image", n=2)
        self.configure_capability_model("hy-image-3.5", maxN=2)
        self.poll_queue = [{
            "status": "succeeded",
            "artifacts": [
                {"kind": "image", "url": f"{COS}/first.png"},
                {"kind": "image", "url": f"{COS}/second.png"},
            ],
            "billing": {"actual_credit": 2.5},
        }]
        result = self.client.post("/v1/images/generations",
                                  json={"prompt": "x", "n": 2})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.miora_submit_requests[-1][1]["params"],
                         {"prompt": "x", "n": 2})
        self.assertEqual(len(result.json()["data"]), 2)
        self.assertTrue(all("b64_json" in item for item in result.json()["data"]))
        # kling declares max_n=1 and rejects n>1.
        rejected = self.client.post("/v1/images/generations", json={
            "model": "kling-image-v4", "prompt": "x", "n": 2})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(len(self.miora_submit_requests), 1)

    def test_miora_http_reuses_keepalive_client_when_enabled(self):
        calls = []
        created = []

        class FakeResponse:
            status_code = 200
            headers = {}

            async def aiter_bytes(self, chunk_size=0):
                yield b'{"code":0,"data":{}}'

        class StreamContext:
            async def __aenter__(self):
                return FakeResponse()

            async def __aexit__(self, *args):
                return False

        class SharedClient:
            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return StreamContext()

        class Clients:
            def __init__(self, shared):
                self.shared = shared

            def get(self, url):
                return self.shared

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                created.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return StreamContext()

        async def run(keepalive, shared):
            token = converter.request_resources.set(RequestResources(clients=Clients(shared)))
            try:
                with patch.dict(converter.CONFIG, {"upstream_keepalive": keepalive}), \
                        patch.object(converter.httpx, "AsyncClient", FakeAsyncClient):
                    return await converter._miora_http(
                        "GET", "https://copilot.tencent.com/miora/v1/capabilities",
                        {"Authorization": "Bearer x", "X-Domain": "www.codebuddy.cn"},
                        attempt_headers=False)
            finally:
                converter.request_resources.reset(token)

        shared = SharedClient()
        status, raw, _ = asyncio.run(run(True, shared))
        self.assertEqual((status, raw), (200, b'{"code":0,"data":{}}'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(created, [])
        created.clear()
        calls.clear()
        status, _, _ = asyncio.run(run(False, shared))
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0]["follow_redirects"])

    def test_scoped_context_miora_requests_carry_attempt_headers(self):
        self.enterContext(patch.dict(converter.CONFIG, {"request_context_mode": "scoped"}))
        result = self.client.post("/v1/images/generations", json={"prompt": "x"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(self.capability_requests)
        self.assertTrue(self.miora_submit_requests)
        self.assertTrue(self.miora_batch_requests)


class MioraPreviewContractTests(unittest.TestCase):
    """Check the preview capability and task simulation directly through the sandbox."""

    def test_preview_capabilities_upload_task_and_cancel(self):
        from preview import sandbox
        from preview.upstream import Upstream
        upstream = Upstream()
        restore = sandbox.install(upstream)
        self.addCleanup(restore)
        headers = {"Authorization": "Bearer preview-aurora-0"}
        caps = httpx.get("https://copilot.tencent.com/miora/v1/capabilities", headers=headers)
        self.assertEqual(caps.status_code, 200, caps.text)
        row = caps.json()["data"]["capabilities"][0]
        self.assertEqual(row["key"], "image.generate")
        self.assertEqual(row["default_model"], "hy-image-3.5")
        self.assertIn("hy-image-3.5", [model["model_id"] for model in row["models"]])
        upload = httpx.post("https://copilot.tencent.com/miora/v1/uploads", headers=headers,
                            json={"mime_type": "image/png", "bytes": len(PNG_BYTES),
                                  "sha256": hashlib.sha256(PNG_BYTES).hexdigest()})
        self.assertEqual(upload.status_code, 200, upload.text)
        data = upload.json()["data"]
        self.assertTrue(data["file_key"].startswith("fk_"))
        self.assertFalse(data["reused"])
        put = httpx.put(data["upload"]["url"], headers=data["upload"]["headers"],
                        content=PNG_BYTES)
        self.assertEqual(put.status_code, 200, put.text)
        reused = httpx.post("https://copilot.tencent.com/miora/v1/uploads", headers=headers,
                            json={"mime_type": "image/png", "bytes": len(PNG_BYTES),
                                  "sha256": hashlib.sha256(PNG_BYTES).hexdigest()})
        self.assertTrue(reused.json()["data"]["reused"])
        task_headers = {**headers, "Idempotency-Key": "preview-key-1"}
        bad_refs = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers=headers,
                              json={"capability": "image.generate", "model": "hy-image-3.5",
                                    "params": {"prompt": "a cat",
                                               "references": [data["file_key"]]}})
        self.assertEqual(bad_refs.status_code, 400, bad_refs.text)
        self.assertEqual(bad_refs.json()["code"], 10001)
        submitted = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers=task_headers,
                               json={"capability": "image.generate", "model": "hy-image-3.5",
                                     "params": {"prompt": "a cat",
                                                "references": [{"file_key": data["file_key"]}]}})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        task_id = submitted.json()["data"]["task_id"]
        repeat = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers=task_headers,
                            json={"capability": "image.generate", "model": "hy-image-3.5",
                                  "params": {"prompt": "a cat"}})
        self.assertEqual(repeat.json()["data"]["task_id"], task_id)
        done = httpx.post("https://copilot.tencent.com/miora/v1/tasks/batch-get", headers=headers,
                          json={"task_ids": [task_id]})
        self.assertEqual(done.status_code, 200, done.text)
        task = done.json()["data"]["tasks"][0]
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["artifacts"][0]["kind"], "image")
        self.assertTrue(task["artifacts"][0]["url"].startswith(
            "https://cos.preview.invalid/images/miora-"))
        image = httpx.get(task["artifacts"][0]["url"])
        self.assertEqual(image.status_code, 200)
        self.assertTrue(image.content.startswith(b"\x89PNG"))
        active = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers=headers,
                            json={"capability": "image.generate", "model": "hy-image-3.5",
                                  "params": {"prompt": "cancel me"}})
        cancel_id = active.json()["data"]["task_id"]
        cancelled = httpx.post(f"https://copilot.tencent.com/miora/v1/tasks/{cancel_id}/cancel",
                               headers=headers, json={})
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["code"], 0)
        state = upstream.states["aurora"]
        remaining = sum(package.remaining for package in state.packages)
        for _ in range(2):
            polled = httpx.post("https://copilot.tencent.com/miora/v1/tasks/batch-get",
                                headers=headers, json={"task_ids": [cancel_id]})
            row = polled.json()["data"]["tasks"][0]
            self.assertEqual(row["status"], "cancelled")
            self.assertNotIn("billing", row)
        self.assertEqual(sum(package.remaining for package in state.packages), remaining)
        # Succeeded tasks stay terminal and do not charge again on later polls.
        charged = sum(package.remaining for package in state.packages)
        for _ in range(2):
            repeat_done = httpx.post("https://copilot.tencent.com/miora/v1/tasks/batch-get",
                                     headers=headers, json={"task_ids": [task_id]})
            repeated = repeat_done.json()["data"]["tasks"][0]
            self.assertEqual(repeated["status"], "succeeded")
            self.assertEqual(repeated["billing"], {"actual_credit": 1.5})
        self.assertEqual(sum(package.remaining for package in state.packages), charged)

    def test_preview_task_n_returns_multiple_artifacts(self):
        from preview import sandbox
        from preview.upstream import Upstream
        upstream = Upstream()
        restore = sandbox.install(upstream)
        self.addCleanup(restore)
        headers = {"Authorization": "Bearer preview-aurora-0"}
        submitted = httpx.post("https://copilot.tencent.com/miora/v1/tasks", headers={
            **headers, "Idempotency-Key": "preview-n-two"}, json={
                "capability": "image.generate", "model": "hy-image-3.5",
                "params": {"prompt": "two cats", "n": 2}})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        task_id = submitted.json()["data"]["task_id"]
        done = httpx.post("https://copilot.tencent.com/miora/v1/tasks/batch-get",
                          headers=headers, json={"task_ids": [task_id]})
        self.assertEqual(done.status_code, 200, done.text)
        task = done.json()["data"]["tasks"][0]
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(len(task["artifacts"]), 2)
        self.assertEqual(len({item["url"] for item in task["artifacts"]}), 2)

    def test_preview_international_account_capabilities_and_task_region(self):
        from preview import sandbox
        from preview.upstream import Upstream
        upstream = Upstream()
        restore = sandbox.install(upstream)
        self.addCleanup(restore)
        headers = {"Authorization": "Bearer preview-dune-0"}
        caps = httpx.get("https://www.codebuddy.ai/miora/v1/capabilities", headers=headers)
        self.assertEqual(caps.status_code, 200, caps.text)
        row = caps.json()["data"]["capabilities"][0]
        self.assertEqual(row["default_model"], "hy-image-3.5-f")
        model_ids = {model["model_id"] for model in row["models"]}
        self.assertIn("hy-image-3.5-f", model_ids)
        self.assertIn("hy-image-3.5-official", model_ids)
        self.assertNotIn("hy-image-3.5", model_ids)
        head = {"Authorization": headers["Authorization"],
                "Idempotency-Key": "preview-intl-image"}
        submitted = httpx.post("https://www.codebuddy.ai/miora/v1/tasks", headers=head, json={
            "capability": "image.generate", "model": "hy-image-3.5-f",
            "params": {"prompt": "an intl cat", "resolution": "2K"}})
        self.assertEqual(submitted.status_code, 200, submitted.text)
        task_id = submitted.json()["data"]["task_id"]
        done = httpx.post("https://www.codebuddy.ai/miora/v1/tasks/batch-get",
                          headers=headers, json={"task_ids": [task_id]})
        self.assertEqual(done.status_code, 200, done.text)
        task = done.json()["data"]["tasks"][0]
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["artifacts"][0]["kind"], "image")
        rejected = httpx.post("https://www.codebuddy.ai/miora/v1/tasks", headers=headers, json={
            "capability": "image.generate", "model": "hy-image-3.5",
            "params": {"prompt": "domestic only"}})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["code"], 10001)


if __name__ == "__main__":
    unittest.main(verbosity=2)
