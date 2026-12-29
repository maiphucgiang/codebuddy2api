"""Managed gateway integration using the existing four-profile MockTransport fixture."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import converter
from app import admin_account
from app.admin_api import install_admin
from app.audit_store import AuditStore
from app.control_store import ControlStore
from app.gateway_management import Management, install_pages
from tests.admin_session import credentials, login as session_login
from app.model_policy import PolicyScopeMiddleware, default_rule
from app.observability import AuditMiddleware
from tests import test_region_routing as fixtures


class ManagedRoutingTests(fixtures.RegionRoutingBase):
    def setUp(self):
        super().setUp()
        self.control = ControlStore(self.root / "control.sqlite3")
        admin_account.save(self.control, admin_account.new("admin", "synthetic-management-key", "user"))
        self.audit = AuditStore(self.root / "logs.sqlite3")
        self.addCleanup(self.control.close)
        self.addCleanup(self.audit.close)
        converter.CONFIG.update(control_store=self.control, audit_store=self.audit, api_key="synthetic-management-key")
        self.management = Management(converter)
        converter.CONFIG["management"] = self.management
        application = FastAPI()
        application.router.routes = list(converter.app.router.routes)
        install_admin(application, converter.CONFIG, self.management)
        application.add_middleware(AuditMiddleware, config=converter.CONFIG)
        application.add_middleware(PolicyScopeMiddleware)
        self.assets = self.root / "web-dist"
        self.assets.mkdir()
        (self.assets / "index.html").write_text("<html>isolated management shell</html>")
        install_pages(application, self.assets)
        self.client = self.enterContext(TestClient(application, headers={"Authorization": "Bearer synthetic-management-key"},
                                                  base_url="https://testserver"))

        self.client.headers.update(session_login(
            self.client, origin="https://testserver", password="synthetic-management-key"))
    def policy(self, source="shared-model", **kwargs):
        rule = {**default_rule(source), **kwargs}
        self.control.update_model(source, rule, self.control.snapshot()["revision"],
                                  known_models=[item["id"] for item in self.management.admin_model_inventory()])
        return rule

    def test_media_models_share_admin_catalog_and_media_preview(self):
        self.configure(profiles=("cn-cli",))
        self.account_catalogs({"cn-cli": []}, serves={"cn-cli": []})
        rows = self.client.get("/admin/models").json()["models"]
        media = next(row for row in rows if row["id"] == "hy-image-3.5")
        self.assertEqual(media["media_kinds"], ["image", "edit"])
        self.assertTrue(media["available"])
        preview = self.client.post("/admin/models/hy-image-3.5/preview", json={})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(len(preview.json()["candidates"]), 1)
        public = {row["id"]: row for row in self.client.get("/v1/models").json()["data"]}
        self.assertEqual(public["hy-image-3.5"]["media_kinds"], ["image", "edit"])

    def test_model_metadata_respects_alias_and_draft_scope_without_exposing_identity(self):
        tables = {profile: [{**fixtures.model('shared-model', 'x0.00'), 'supportsImages': profile == 'cn-cli',
                            'descriptionZh': 'safe-' + profile, 'accessToken': 'metadata-secret-canary',
                            'uid': 'private-account'}] for profile in fixtures.PROFILES}
        self.account_catalogs(tables)
        self.policy(public_id='public-capabilities', profile='intl-work')
        published = next(m for m in self.client.get('/v1/models').json()['data'] if m['id'] == 'public-capabilities')
        self.assertEqual(set(published['metadata_by_profile']), {'intl-work'})
        self.assertEqual(published['capabilities']['images'], 'unsupported')
        self.assertNotIn('metadata-secret-canary', json.dumps(published))
        self.assertNotIn('private-account', json.dumps(published))
        response = self.client.post('/admin/models/shared-model/preview', json={
            'public_id': 'public-capabilities', 'upstream_id': 'shared-model', 'enabled': True,
            'keep_original': False, 'region': None, 'profile': 'cn-cli', 'credential_ids': []})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()['metadata_by_profile']), {'cn-cli'})
        self.assertEqual(response.json()['capabilities']['images'], 'supported')
        self.policy(public_id='public-capabilities', profile='intl-work', enabled=False)
        rows = self.client.get('/admin/models').json()['models']
        managed = next(row for row in rows if row['id'] == 'shared-model')
        self.assertFalse(managed['enabled'])
        self.assertEqual(set(managed['metadata_by_profile']), {'intl-work'})
        self.assertNotIn('metadata-secret-canary', json.dumps(managed))

    def test_managed_capability_guard_hot_toggle_does_not_remove_metadata(self):
        self.configure(profiles=('intl-work',))
        self.account_catalogs({'intl-work': [{**fixtures.model('shared-model', 'x0.00'), 'supportsImages': False}]})
        body = self.payload(text=[{'type': 'image_url', 'image_url': {'url': 'https://example.invalid/a.png'}}])
        response = self.client.post('/v1/chat/completions', json=body)
        self.assertEqual(response.status_code, 400, response.text)
        response = self.client.patch('/admin/settings', json={'revision': self.control.snapshot()['revision'],
                                                            'values': {'model_capability_guard': False}})
        self.assertEqual(response.status_code, 200, response.text)
        self.post_ok('chat/completions', body, {'intl-work'})
        data = self.client.get('/admin/models').json()
        self.assertFalse(data['model_capability_guard'])
        self.assertEqual(next(row for row in data['models'] if row['id'] == 'shared-model')['capabilities']['images'], 'unsupported')


    def test_managed_alias_all_protocols_strict_binding_and_response_names(self):
        identity = self.entries["intl-work"]["account_key"]
        self.policy(public_id="garden-fast", credential_ids=[identity])
        published = self.client.get("/v1/models").json()["data"]
        self.assertIn("garden-fast", [model["id"] for model in published])
        self.assertNotIn("shared-model", [model["id"] for model in published])
        for endpoint in fixtures.GENERATIONS:
            for stream in (False, True):
                with self.subTest(endpoint=endpoint, stream=stream):
                    request, body = self.post_ok(endpoint, self.payload(endpoint, "garden-fast", stream=stream), {"intl-work"})
                    self.assertEqual(body["model"], "shared-model")
                    response = self.client.post("/v1/" + endpoint, json=self.payload(endpoint, "garden-fast", stream=stream))
                    self.assertIn("garden-fast", response.text)
                    self.post_rejected(endpoint, self.payload(endpoint, "shared-model"), (404,))
        self.management.admin_set_credential_enabled(identity, False)
        self.post_rejected("chat/completions", self.payload(selected_model="garden-fast"), (503,))

    def test_managed_session_binding_is_scoped_to_policy_revision(self):
        self.policy(public_id="garden-fast")
        payload = self.payload(selected_model="garden-fast")
        first, _ = self.post_ok("chat/completions", payload, fixtures.PROFILES)
        repeat, _ = self.post_ok("chat/completions", payload, fixtures.PROFILES)
        self.assertEqual(first.headers["x-user-id"], repeat.headers["x-user-id"])
        self.assertTrue(first.headers["x-conversation-id"])
        self.assertEqual(first.headers["x-conversation-id"], repeat.headers["x-conversation-id"])

        # Publishing the original ID leaves the alias and its candidates unchanged.
        self.policy(public_id="garden-fast", keep_original=True)
        revised, _ = self.post_ok("chat/completions", payload, fixtures.PROFILES)
        self.assertNotEqual(first.headers["x-user-id"], revised.headers["x-user-id"])
        self.assertNotEqual(first.headers["x-conversation-id"], revised.headers["x-conversation-id"])

    def test_managed_sessions_rotate_across_allowed_regions(self):
        allowed = ("cn-cli", "intl-work")
        self.policy(credential_ids=[self.entries[uid]["account_key"] for uid in allowed])
        first, _ = self.post_ok("chat/completions", self.payload(), allowed)
        second, _ = self.post_ok("chat/completions", self.payload(), allowed)
        self.assertNotEqual(first.headers["x-user-id"], second.headers["x-user-id"])

    def test_managed_session_rebinds_when_the_free_account_changes(self):
        self.policy(public_id="garden-fast")
        payload = self.payload(selected_model="garden-fast")
        for free in ("intl-work", "cn-cli"):
            self.account_catalogs({
                profile: [fixtures.model("shared-model", "x0.00" if profile == free else "x0.03")]
                for profile in fixtures.PROFILES
            })
            request, _ = self.post_ok("chat/completions", payload, fixtures.PROFILES)
            self.assertEqual(request.headers["x-user-id"], free)

    def test_custom_models_keep_upstream_and_binding_independent(self):
        created = []
        for label, profile in (("studio-cn", "cn-work"), ("studio-intl", "intl-work")):
            response = self.client.post("/admin/models", json={
                "revision": self.control.snapshot()["revision"], "public_id": label,
                "upstream_id": "shared-model", "credential_ids": [self.entries[profile]["account_key"]]})
            self.assertEqual(response.status_code, 201, response.text)
            rule = response.json()["model"]
            self.assertTrue(rule["custom"])
            self.assertNotEqual(rule["id"], label)
            created.append(rule)
            for endpoint in fixtures.GENERATIONS:
                for stream in (False, True):
                    _, wire = self.post_ok(endpoint, self.payload(endpoint, label, stream=stream), {profile})
                    self.assertEqual(wire["model"], "shared-model")
        published = {row["id"] for row in self.client.get("/v1/models").json()["data"]}
        self.assertTrue({"studio-cn", "studio-intl", "shared-model"} <= published)
        self.assertTrue(all(row["id"] not in published for row in created))
        self.post_rejected("chat/completions", self.payload(selected_model=created[0]["id"]), (404,))
        bindings = {row["id"]: row["bindings"] for row in self.management.admin_credential_inventory()}
        self.assertEqual(bindings[self.entries["cn-work"]["account_key"]], ["studio-cn"])
        self.policy(enabled=False)  # Catalog toggles do not alter independent custom routes.
        published = {row["id"] for row in self.client.get("/v1/models").json()["data"]}
        self.assertNotIn("shared-model", published)
        self.assertTrue({"studio-cn", "studio-intl"} <= published)
        self.management.admin_set_credential_enabled(self.entries["cn-work"]["account_key"], False)
        self.post_rejected("chat/completions", self.payload(selected_model="studio-cn"), (503,))
        self.post_ok("chat/completions", self.payload(selected_model="studio-intl"), {"intl-work"})

    def test_custom_model_crud_preview_unknown_and_collisions(self):
        body = {"revision": 0, "public_id": "my-model", "upstream_id": "shared-model", "region": "cn"}
        preview = self.client.post("/admin/models/preview", json=body)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertTrue(preview.json()["candidates"])
        self.assertEqual(self.control.snapshot()["revision"], 0)
        created = self.client.post("/admin/models", json=body)
        self.assertEqual(created.status_code, 201, created.text)
        identifier = created.json()["model"]["id"]
        self.assertEqual(self.client.post("/admin/models", json={**body, "revision": 1}).status_code, 400)
        conflict = self.client.put("/admin/models/" + identifier, json={**body, "upstream_id": "missing"})
        self.assertEqual(conflict.status_code, 409)
        updated = self.client.put("/admin/models/" + identifier, json={**body, "revision": 1, "upstream_id": "cn-cli-only"})
        self.assertEqual(updated.status_code, 200, updated.text)
        _, wire = self.post_ok("chat/completions", self.payload(selected_model="my-model"), {"cn-cli"})
        self.assertEqual(wire["model"], "cn-cli-only")
        preview = self.client.post("/admin/models/preview", json={"public_id": "unready-model", "upstream_id": "missing"})
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["candidates"], [])
        missing = self.client.post("/admin/models", json={"revision": 2, "public_id": "unready-model", "upstream_id": "missing"})
        self.assertEqual(missing.status_code, 201, missing.text)
        self.post_rejected("chat/completions", self.payload(selected_model="unready-model"), (404,))
        self.assertNotIn("unready-model", [row["id"] for row in self.client.get("/v1/models").json()["data"]])
        deleted = self.client.request("DELETE", "/admin/models/" + identifier, json={"revision": 3})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(len(self.pool.entries()), 4)
        self.post_rejected("chat/completions", self.payload(selected_model="my-model"), (404,))

    def test_custom_auto_keeps_account_scope_through_backend_model_rewrite(self):
        tables = fixtures.catalogs()
        tables["intl-work"].append(fixtures.model("default-model", "x1"))
        self.account_catalogs(tables)
        identity = self.entries["intl-work"]["account_key"]
        response = self.client.post("/admin/models", json={"revision": 0, "public_id": "my-auto",
            "upstream_id": "auto", "credential_ids": [identity]})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn("my-auto", {row["id"] for row in self.client.get("/v1/models").json()["data"]})
        for endpoint in fixtures.GENERATIONS:
            with self.subTest(endpoint=endpoint):
                request, wire = self.post_ok(endpoint, self.payload(endpoint, "my-auto", stream=False), {"intl-work"})
                self.assertEqual(wire["model"], "default-model")
                self.assertEqual(request.headers["X-Domain"], "www.workbuddy.ai")
                self.assertEqual(request.headers["X-User-Id"], "intl-work")

    def test_custom_scope_conflicts_and_policy_changes_fail_closed(self):
        from app import model_policy
        identity = self.entries["intl-work"]["account_key"]
        for scope in ({"region": "intl"}, {"profile": "intl-work"}):
            response = self.client.post("/admin/models", json={
                "revision": 0, "public_id": "invalid-scope", "upstream_id": "shared-model",
                "credential_ids": [identity], **scope})
            self.assertEqual(response.status_code, 400)
        created = self.client.post("/admin/models", json={
            "revision": 0, "public_id": "frozen-policy", "upstream_id": "shared-model"}).json()["model"]
        missing_context = model_policy._request_policy.set(None)
        try:
            with self.assertRaises(HTTPException) as error:
                model_policy.resolve(converter.CONFIG, "frozen-policy")
            self.assertEqual(error.exception.status_code, 503)
        finally:
            model_policy._request_policy.reset(missing_context)
        token = model_policy._request_policy.set({})
        try:
            self.assertEqual(model_policy.resolve(converter.CONFIG, "frozen-policy"), "shared-model")
            self.control.update_model(created["id"], {**{k: v for k, v in created.items() if k != "id"},
                                      "upstream_id": "cn-cli-only"}, 1)
            with self.assertRaises(HTTPException) as changed:
                model_policy.check_resolved(converter.CONFIG, "shared-model")
            self.assertEqual(changed.exception.detail["error"]["code"], "model_policy_changed")
            self.assertFalse(model_policy.route_allowed(converter.CONFIG, self.entries["cn-cli"], "shared-model"))
        finally:
            model_policy._request_policy.reset(token)


    def test_managed_disabled_cannot_bypass_guard_or_alias(self):
        self.policy(public_id="garden-fast", enabled=False, keep_original=True)
        converter.CONFIG["model_guard"] = False
        for endpoint in fixtures.GENERATIONS:
            for name in ("shared-model", "garden-fast"):
                self.post_rejected(endpoint, self.payload(endpoint, name), (404,))

    def test_managed_disabled_maintenance_and_persistence(self):
        identity = self.entries["intl-work"]["account_key"]
        self.policy(credential_ids=[identity])
        self.management.admin_set_credential_enabled(identity, False)
        self.pool._queue_sync(self.entries["intl-work"]["id"])
        ids = self.pool.begin_sync(all_entries=True)
        self.assertNotIn(self.entries["intl-work"]["id"], ids)
        reopened = ControlStore(self.root / "control.sqlite3")
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.snapshot()["credentials"][identity]["enabled"])
        with self.assertRaises(Exception):
            self.management.admin_delete_guard("intl-work.info")
        self.management.admin_set_credential_enabled(identity, True)
        self.post_ok("chat/completions", self.payload(), {"intl-work"})

    def test_managed_log_clear_preserves_stats_and_full_clear_is_guarded(self):
        self.post_ok("chat/completions", self.payload(), fixtures.PROFILES)
        before = self.audit.dashboard(1)["summary"]["requests"]
        self.assertGreater(before, 0)
        result = self.client.post("/admin/logs/clear", json={"scope": "details"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.audit.dashboard(1)["summary"]["requests"], before)
        self.assertEqual(self.audit.list_records()["items"], [])
        denied = self.client.post("/admin/logs/clear", json={"scope": "all"})
        self.assertEqual(denied.status_code, 403)
        done = self.client.post("/admin/logs/clear", json={"scope": "all", "confirmation": "清空全部日志与统计",
                                                         "password": "synthetic-management-key"})
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(self.audit.dashboard(1)["summary"]["requests"], 0)
        self.assertEqual(len(list(self.root.glob("*.info"))), 4)

    def test_managed_pages_and_unknown_api_do_not_mix(self):
        for path in ("/", "/unknown-page", "/dashboard/not-a-page"):
            response = self.client.get(path, follow_redirects=False)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["location"], "/dashboard")
        for path in ("/dashboard", "/dashboard/models", "/dashboard/keys", "/dashboard/login"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("isolated management shell", response.text)
        for path in ("/v1/unknown", "/admin/unknown", "/dashboard/assets/missing.js"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("<html>", response.text)

    def test_managed_export_excludes_databases_and_tokens_never_reach_audit(self):
        identity = self.entries["intl-work"]["account_key"]
        response = self.client.post("/admin/credentials/export", json={"ids": [identity], "confirm": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["account"]["uid"], "intl-work")
        self.assertIn("no-store", response.headers["cache-control"])
        listing = self.client.get("/admin/credentials").text
        self.assertNotIn("synthetic-access", listing)
        self.assertNotIn(str(self.root), listing)
        for path in self.root.glob("logs.sqlite3*"):
            self.assertNotIn(b"synthetic-access", path.read_bytes())
            self.assertNotIn(b"synthetic-management-key", path.read_bytes())

    def test_managed_chat_catalog_effort_respects_environment_lock(self):
        key = 'chat_use_catalog_default_effort'
        response = self.client.patch('/admin/settings', json={
            'revision': self.control.revision, 'values': {key: True}})
        self.assertEqual(response.status_code, 200, response.text)
        item = next(item for item in response.json()['items'] if item['key'] == key)
        self.assertEqual((item['value'], item['source'], item['locked']), (True, 'management', False))
        self.assertIs(converter.CONFIG[key], True)
        with patch.dict(converter.CONFIG['settings_sources'], {key: 'environment'}):
            denied = self.client.patch('/admin/settings', json={
                'revision': self.control.revision, 'values': {key: False}})
            self.assertEqual(denied.status_code, 400, denied.text)
            self.assertIs(self.control.snapshot()['settings'][key], True)

    def test_managed_stream_mode_is_an_unlocked_hot_enum(self):
        revision = self.control.snapshot()['revision']
        response = self.client.patch('/admin/settings', json={
            'revision': revision, 'values': {'stream_mode': 'realtime'}})
        self.assertEqual(response.status_code, 200, response.text)
        item = next(value for value in response.json()['items'] if value['key'] == 'stream_mode')
        self.assertEqual((item['value'], item['source'], item['mode'], item['locked']), (
            'realtime', 'management', 'hot', False))
        self.assertEqual(item['choices'], ['compatible', 'realtime'])
        self.assertIn('不重生成工具参数', item['label'])
        invalid = self.client.patch('/admin/settings', json={
            'revision': self.control.snapshot()['revision'], 'values': {'stream_mode': 'invalid'}})
        self.assertEqual(invalid.status_code, 400, invalid.text)

    def test_managed_zero_price_setting_is_not_replaced_by_default(self):
        response = self.client.patch("/admin/settings", json={"revision": self.control.snapshot()["revision"],
                                                             "values": {"credit_price_cny": 0, "credit_price_usd": 0}})
        self.assertEqual(response.status_code, 200, response.text)
        totals = converter._billing_totals()
        self.assertEqual(totals["price_cny"], 0)
        self.assertEqual(totals["price_usd"], 0)

    def test_managed_no_overwrite_is_checked_under_file_lock(self):
        path = self.root / "intl-work.info"
        original = path.read_bytes()
        with self.assertRaises(converter.CredentialConflictError):
            converter._store_credential(self.root, path.name, original, "intl-work", replace_existing=False)
        self.assertEqual(path.read_bytes(), original)


    def test_managed_cookie_oauth_poll_without_browser_origin_still_requires_csrf(self):
        from unittest.mock import Mock
        origin = {"Origin": "https://testserver"}
        login = self.client.post("/admin/session", json=credentials("synthetic-management-key"), headers=origin)
        csrf = login.json()["csrf_token"]
        self.client.headers.pop("authorization")
        manager = Mock()
        manager.start.return_value = {"login_id": "isolated-oauth", "verification_uri": "https://www.codebuddy.cn/login?state=synthetic", "expires_in": 600}
        manager.poll.return_value = {"done": False}
        with patch.object(converter, "_OAUTH", manager):
            start = self.client.post("/admin/oauth/start", headers={**origin, "X-CSRF-Token": csrf})
            self.assertEqual(start.status_code, 200, start.text)
            url = "/admin/oauth/poll?login_id=isolated-oauth"
            good = self.client.get(url, headers={"Sec-Fetch-Site": "same-origin", "X-CSRF-Token": csrf})
            self.assertEqual(good.status_code, 200, good.text)
            denied = self.client.get(url, headers={"Sec-Fetch-Site": "same-origin"})
            self.assertEqual(denied.status_code, 403)
            cross = self.client.get(url, headers={"Origin": "https://untrusted.invalid", "X-CSRF-Token": csrf})
            self.assertEqual(cross.status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
