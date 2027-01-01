"""Per-account automation preferences and runtime gates use only isolated fixtures."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from fastapi import HTTPException
import converter
from app import checkin, credits, daily_chat, growth_tasks, model_policy
from app.control_store import ControlStore
from app.gateway_management import Management
from tests.test_growth_admin import finished_growth_job
from tests import test_credential_actions as fixtures
from tests.admin_session import credentials


class AutomationTests(unittest.TestCase):
    add_account = fixtures.CredentialActionBase.add_account
    configure = fixtures.CredentialActionBase.configure
    handle_upstream = fixtures.CredentialActionBase.handle_upstream
    def setUp(self):
        fixtures.CredentialActionBase.setUp(self)
        management = SimpleNamespace(gateway=SimpleNamespace(invalidate_model_table=lambda: None))
        self.enterContext(patch.dict(converter.CONFIG, {"management": management}))

    def preference(self, entry, field, enabled):
        response = self.client.patch('/admin/credentials/' + entry['account_key'], json={field: enabled})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIs(response.json()[field], enabled)

    def post(self, entry, action):
        response = self.client.post('/admin/credentials/' + entry['account_key'] + '/' + action)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['results'][0]

    def periodic(self, entry):
        with patch.object(credits, 'fetch_credits', return_value={'credits': 10, 'intl': entry['profile'].startswith('intl')}):
            return converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())

    def test_check_in_defaults_follow_personal_accounts_and_travel_stays_domestic(self):
        self.add_account('enterprise-tenant', 'cn-cli', enterprise='fylzonuezfnk')
        self.configure(profiles=('cn-cli', 'intl-work', 'enterprise-tenant'))
        entry = self.entries['enterprise-tenant']
        self.assertTrue(entry['enterprise'])
        self.assertFalse(model_policy.credential_auto_checkin(converter.CONFIG, entry))
        rows = self.client.get('/admin/credentials').json()['credentials']
        for row in rows:
            domestic = row['profile'].startswith('cn-')
            personal = row['name'] != 'enterprise-tenant.info'
            self.assertIs(row['auto_checkin'], personal)
            self.assertIs(row['auto_travel'], domestic and personal)
            self.assertIs(row['travel_supported'], domestic and personal)
            self.assertEqual(row['checkin']['state'], 'unknown')
        self.preference(entry, 'auto_checkin', True)
        self.assertTrue(model_policy.credential_auto_checkin(converter.CONFIG, entry))

    def test_settings_persist_without_claiming_and_preserve_account_disable(self):
        entry = self.entries['intl-work']
        self.preference(entry, 'enabled', False)
        self.preference(entry, 'auto_checkin', True)
        reopened = ControlStore(self.root / 'control.sqlite3')
        self.addCleanup(reopened.close)
        meta = reopened.snapshot()['credentials'][entry['account_key']]
        self.assertEqual(meta, {'enabled': False, 'auto_checkin': True})
        self.status_query.assert_not_called()
        self.travel_mock.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_routing_veto_persists_across_enable_and_still_checks_in(self):
        entry = self.entry
        key = entry["account_key"]
        model = "cn-cli-only"
        self.assertIs(self.pool.pick("session", model), entry["cm"])
        self.assertTrue(all(row["routing_enabled"] for row in self.client.get(
            "/admin/credentials").json()["credentials"]))
        self.preference(entry, "routing_enabled", False)
        self.assertNotIn("session", self.pool._sticky)
        self.assertIsNone(self.pool.pick("session", model))
        self.assertFalse(model_policy.route_allowed(converter.CONFIG, entry, model,
                                                    rule={"credential_ids": [key]}))
        self.assertIsNone(self.pool.pick(None, "shared-model", region="cn",
                                         tried=[self.entries["cn-work"]["cm"]]))
        self.assertIs(self.pool.pick(None, "shared-model", region="cn"), self.entries["cn-work"]["cm"])
        self.assertNotIn(model, converter.current_models())
        with self.assertRaises(HTTPException) as error:
            converter._media_bound_cred(key)
        self.assertEqual(error.exception.detail["error"]["code"], "account_not_routable")
        with patch.object(credits, "daily_checkin", return_value={"ok": True}) as claim:
            self.periodic(entry)
            claim.assert_called_once()
        self.preference(entry, "enabled", False)
        self.preference(entry, "enabled", True)
        self.assertIsNone(self.pool.pick(None, model))
        reopened = ControlStore(self.root / "control.sqlite3")
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.snapshot()["credentials"][key]["routing_enabled"])
        self.preference(entry, "routing_enabled", True)
        self.assertIs(self.pool.pick(None, model), entry["cm"])

    def test_exclusion_blocks_all_fallbacks_and_automated_turns(self):
        selectors = ((converter._embedding_cred_for, "shared-model", "no_embedding_account"),
                     (converter._media_cred_for, converter.media_generation.IMAGE_TEXT_MODELS[0], "no_media_account"))
        for select, model, _ in selectors:
            lease, _headers = select(model)
            lease.release()
        for entry in self.entries.values():
            self.preference(entry, "routing_enabled", False)
        self.assertIsNone(self.pool.headers_for(None, "shared-model"))
        self.assertEqual(converter._miora_source_entries(), [])
        for select, model, code in selectors:
            with self.assertRaises(HTTPException) as error:
                select(model)
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(error.exception.detail["error"]["code"], code)
        self.assertEqual(self.requests, [])
        entry = self.entries["intl-work"]
        self.preference(entry, "auto_daily_chat", True)
        with patch.object(daily_chat, "is_due", return_value=True), patch.object(daily_chat, "perform") as chat, \
                patch.object(credits, "daily_checkin", return_value={"ok": True}) as claim:
            self.periodic(entry)
            chat.assert_not_called()
            claim.assert_called_once()

    def test_exclusion_during_header_acquisition_rejects_a_stale_decision(self):
        cm = self.entry["cm"]
        original = cm.get_headers
        def change():
            self.control.set_routing_enabled(self.entry["account_key"], False)
            return original()
        with patch.object(cm, "get_headers", side_effect=change):
            self.assertIsNone(self.pool.headers_for(None, "cn-cli-only"))

    def test_bound_media_rechecks_routing_after_refresh(self):
        cm, key = self.entry["cm"], self.entry["account_key"]
        original = cm.get_headers

        def refresh():
            headers = original()
            self.control.set_routing_enabled(key, False)
            return headers

        with patch.object(cm, "get_headers", side_effect=refresh), self.assertRaises(HTTPException) as error:
            converter._media_bound_cred(key)
        self.assertEqual(error.exception.detail["error"]["code"], "account_not_routable")

    def test_manual_chat_rechecks_routing_before_write(self):
        entry = self.entries["intl-work"]
        checks = []

        def perform(*args, can_write, **kwargs):
            checks.append(can_write())
            self.control.set_routing_enabled(entry["account_key"], False)
            checks.append(can_write())
            return {"ok": False, "state": "changed"}

        with patch.object(daily_chat, "perform", side_effect=perform):
            self.post(entry, "daily-chat")
        self.assertEqual(checks, [True, False])

    def test_running_growth_chains_observe_opt_out(self):
        entry = self.entry
        key = entry["account_key"]
        self.control.set_auto_checkin(key, False)
        self.control.set_auto_travel(key, False)
        self.control.set_growth_auto(key, {"skill_1": True})
        checks = []

        def run(code, ctx):
            checks.append(ctx.access())
            self.control.set_routing_enabled(key, False)
            checks.append(ctx.access())
            growth_tasks.check_access(write=True)
            return {"outcome": "success"}

        with patch.object(converter.growth_chains, "run", side_effect=run), patch.object(
                growth_tasks, "list_tasks", return_value=[]):
            ctx = Management(converter)._growth_chain_context(key)
            manual = converter.growth_chains.execute("skill_1", ctx)
            self.control.set_routing_enabled(key, True)
            self.periodic(entry)
            # Read-only task listing and normal maintenance remain available.
            Management(converter)._growth_prepare(key, "manual_list", ())
        self.assertEqual(checks, [None, "unavailable", None, "unavailable"])
        self.assertEqual(manual["outcome"], "skipped")

    def test_failed_excluded_import_restores_previous_settings(self):
        self.add_account("new-primary", "cn-work")
        path = self.root / "new-primary.info"
        payload = path.read_bytes()
        path.unlink()
        key = converter._credential_identity(self.credentials["new-primary"])
        for previous in (None, True, False):
            if previous is not None:
                self.control.set_auto_travel(key, False)
                self.control.set_routing_enabled(key, previous)
            before = self.control.snapshot()["credentials"].get(key)
            with patch.object(converter, "atomic_write_credential", side_effect=OSError("disk full")), \
                    self.assertRaises(OSError):
                converter._store_credential(self.root, path.name, payload, "new-primary", exclude_from_routing=True)
            self.assertFalse(path.exists())
            self.assertEqual(self.control.snapshot()["credentials"].get(key), before)
        self.control.set_routing_enabled(key, True)
        converter._store_credential(self.root, path.name, payload, "new-primary")
        with patch.object(converter, "atomic_write_credential", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            converter._store_credential(self.root, path.name, payload, "new-primary", exclude_from_routing=True)
        self.assertEqual(path.read_bytes(), payload)
        self.assertTrue(model_policy.credential_routable(converter.CONFIG, {"account_key": key}))
        self.assertFalse(self.control.snapshot()["credentials"][key]["auto_travel"])

    def test_failed_import_keeps_operator_opt_out_during_file_write(self):
        entry = self.entry
        key = entry["account_key"]
        path = Path(entry["id"])
        payload = path.read_bytes()
        other = ControlStore(self.root / "control.sqlite3")
        self.addCleanup(other.close)
        self.assertIs(self.pool.pick(None, "cn-cli-only"), entry["cm"])

        def fail_write(*args):
            other.set_routing_enabled(key, False)
            raise OSError("disk full")

        with patch.object(converter, "atomic_write_credential", side_effect=fail_write), \
                self.assertRaisesRegex(OSError, "disk full"):
            converter._store_credential(self.root, path.name, payload, "cn-cli", exclude_from_routing=True)
        self.assertEqual(path.read_bytes(), payload)
        self.assertTrue(model_policy.credential_enabled(converter.CONFIG, entry))
        self.assertIsNone(self.pool.pick(None, "cn-cli-only"))
        self.assertEqual(self.control.revision, other.revision)

    def test_inline_routing_preference_is_migrated_on_open(self):
        path = self.root / "early-routing.sqlite3"
        store = ControlStore(path)
        record = {"enabled": True, "routing_enabled": False, "auto_checkin": True}
        payload = {"settings": {}, "models": {}, "credentials": {"primary": record}}
        store._db.execute("UPDATE control SET payload=?", (json.dumps(payload),))
        store.close()
        for _ in range(2):
            store = ControlStore(path)
            try:
                self.assertEqual(store.snapshot()["credentials"]["primary"], record)
                raw = json.loads(store._db.execute("SELECT payload FROM control").fetchone()[0])
                self.assertEqual(raw["credentials"]["primary"], {"enabled": False, "auto_checkin": True})
            finally:
                store.close()

    def test_routing_storage_keeps_legacy_reader_safe(self):
        key = self.entry["account_key"]
        self.control.set_routing_enabled(key, False)
        self.control.set_auto_travel(key, False)
        raw = json.loads(self.control._db.execute("SELECT payload FROM control").fetchone()[0])
        self.assertEqual(raw["credentials"][key], {"enabled": False, "auto_travel": False})
        reopened = ControlStore(self.root / "control.sqlite3")
        self.addCleanup(reopened.close)
        record = reopened.snapshot()["credentials"][key]
        self.assertTrue(record["enabled"])
        self.assertFalse(record["routing_enabled"])
        reopened.set_routing_enabled(key, True)
        raw = json.loads(reopened._db.execute("SELECT payload FROM control").fetchone()[0])
        self.assertEqual(raw["credentials"][key], {"enabled": True, "auto_travel": False})

    def test_excluded_import_is_never_routable_and_reimport_preserves_veto(self):
        self.add_account("new-primary", "cn-work")
        path = self.root / "new-primary.info"
        payload = path.read_bytes()
        path.unlink()
        store = converter.atomic_write_credential

        def write(*args):
            key = converter._credential_identity(self.credentials["new-primary"])
            self.assertFalse(self.control.snapshot()["credentials"][key]["routing_enabled"])
            return store(*args)

        with patch.object(converter, "atomic_write_credential", side_effect=write):
            converter._store_credential(self.root, path.name, payload, "new-primary", exclude_from_routing=True)
            converter._store_credential(self.root, path.name, payload, "new-primary")
        entry = self.pool.entry_by_id(str(path))
        self.assertTrue(model_policy.credential_enabled(converter.CONFIG, entry))
        self.assertFalse(model_policy.credential_routable(converter.CONFIG, entry))

    def test_invalid_values_never_change_revision(self):
        before = self.control.snapshot()['revision']
        for data in ({}, {'routing_enabled': 0}, {'routing_enabled': 'false'}, {'auto_checkin': 1}, {'auto_travel': 'true'}, {'auto_checkin': None},
                     {'enabled': False, 'auto_checkin': True}, {'bad': True}):
            with self.subTest(data=data):
                self.assertEqual(self.client.patch(self.url, json=data).status_code, 400)
        self.assertEqual(self.control.snapshot()['revision'], before)
        self.assertEqual(self.client.patch('/admin/credentials/unknown', json={'auto_checkin': True}).status_code, 404)

    def test_international_check_in_switch_is_independent_of_travel(self):
        entry = self.entries['intl-work']
        with patch.object(credits, 'daily_checkin', return_value={'ok': True}) as claim:
            self.preference(entry, 'auto_checkin', False)
            self.periodic(entry)
            self.status_query.assert_not_called()
            claim.assert_not_called()
            self.preference(entry, 'auto_checkin', True)
            self.periodic(entry)
            claim.assert_called_once()
        self.travel_mock.assert_not_called()
        response = self.client.patch('/admin/credentials/' + entry['account_key'], json={'auto_travel': True})
        self.assertEqual(response.status_code, 400)

    def test_separate_switches_preserve_checkin_then_travel_order(self):
        events = []
        self.status_query.side_effect = lambda *a, **kw: events.append('status') or {'state': 'available'}
        self.travel_mock.side_effect = lambda *a, **kw: events.append('travel') or {'ok': True, 'message': '旅行中'}
        with patch.object(credits, 'daily_checkin', side_effect=lambda *a, **kw: events.append('checkin') or {'ok': True}):
            self.periodic(self.entry)
        self.assertEqual(events, ['status', 'checkin', 'travel'])
        events.clear()
        self.preference(self.entry, 'auto_checkin', False)
        self.periodic(self.entry)
        self.assertEqual(events, ['travel'])
        events.clear()
        self.preference(self.entry, 'auto_travel', False)
        self.periodic(self.entry)
        self.assertEqual(events, [])

    def test_disabling_during_status_query_cancels_unsent_claim_not_balance(self):
        def status(*args, **kwargs):
            self.control.set_auto_checkin(self.entry['account_key'], False)
            return {'state': 'available'}
        self.status_query.side_effect = status
        with patch.object(credits, 'daily_checkin') as claim:
            self.assertIsNotNone(self.periodic(self.entry))
            claim.assert_not_called()
        self.assertEqual(self.ledger.entry(self.entry['id'])['credits']['credits'], 10)

    def test_manual_checkin_is_not_blocked_by_auto_switch_and_can_follow_travel(self):
        self.preference(self.entry, 'auto_checkin', False)
        with patch.object(credits, 'daily_checkin', return_value={'ok': True}) as claim:
            r = self.client.post(self.url + '/checkin')
            self.assertTrue(r.json()['results'][0]['ok'], r.text)
            claim.assert_called_once()
            self.travel_mock.assert_called_once()
        self.travel_mock.reset_mock()
        self.preference(self.entry, 'auto_travel', False)
        self.client.post(self.url + '/checkin')
        self.travel_mock.assert_not_called()

    def test_inactive_checkin_is_visible_but_does_not_block_travel(self):
        self.status_query.return_value = {'ok': False, 'state': 'inactive', 'code': 10001}
        with patch.object(credits, 'daily_checkin') as claim:
            response = self.client.post(self.url + '/checkin')
            result = response.json()['results'][0]
            self.assertFalse(result['ok'])
            self.assertIn('未开放', result['message'])
            claim.assert_not_called()
            self.travel_mock.assert_called_once()
        row = next(r for r in self.client.get('/admin/credentials').json()['credentials'] if r['id'] == self.entry['account_key'])
        self.assertEqual(row['checkin']['state'], 'inactive')

    def test_sync_does_not_run_automations_and_travel_is_scoped(self):
        with patch.object(credits, 'fetch_credits', return_value={'credits': 10, 'intl': False}), \
             patch.object(credits, 'fetch_request_usage', return_value={'by_day': {}, 'total_credits': 0, 'requests': 0}):
            self.client.post(self.url + '/sync')
        self.status_query.assert_not_called()
        self.travel_mock.assert_not_called()
        result = self.client.post(self.url + '/travel').json()['results'][0]
        self.assertTrue(result['ok'])
        self.assertEqual(self.travel_mock.call_args.args[1], 'cn-cli')
        self.assertIn('travel', self.ledger.entry(self.entry['id']))
        self.travel_mock.reset_mock()
        for action in ('travel', 'travel-status'):
            response = self.client.post('/admin/credentials/' + self.entries['intl-work']['account_key'] + '/' + action)
            self.assertTrue(response.json()['results'][0]['skipped'])
        self.travel_mock.assert_not_called()

    def test_old_lease_during_preflight_stops_both_claim_and_followup(self):
        def status(*args, **kwargs):
            self.entry['cm'].invalidate()
            return {'state': 'available'}
        self.status_query.side_effect = status
        with patch.object(credits, 'daily_checkin') as claim:
            result = self.client.post(self.url + '/checkin').json()['results'][0]
            self.assertFalse(result['ok'])
            claim.assert_not_called()
            self.travel_mock.assert_not_called()

    def test_unexpected_followup_failure_preserves_partial_not_false_success(self):
        with patch.object(credits, 'daily_checkin', return_value={'ok': True}):
            self.travel_mock.side_effect = OSError('synthetic-secret')
            result = self.client.post(self.url + '/checkin').json()['results'][0]
        self.assertFalse(result['ok'])
        self.assertTrue(result['checkin_ok'])
        self.assertNotIn('synthetic-secret', result['message'])

    def test_old_automatic_lease_stops_balance_and_trial_after_preflight(self):
        entry = self.entries['intl-work']
        self.preference(entry, 'auto_checkin', True)
        def status(*args, **kwargs):
            entry['cm'].invalidate()
            return {'state': 'available'}
        self.status_query.side_effect = status
        with patch.object(credits, 'daily_checkin') as claim, patch.object(credits, 'fetch_credits') as balance, \
             patch.object(converter.trial_rewards, 'claim_trial') as trial:
            failed = set()
            self.assertIsNone(converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=failed))
            self.assertIn(entry['id'], failed)
            claim.assert_not_called()
            balance.assert_not_called()
            trial.assert_not_called()


    def test_checkin_restriction_disables_account_and_stops_followup(self):
        entry = self.entry
        self.status_query.return_value = {"state": "available"}
        with patch.object(credits, "daily_checkin", return_value={"ok": False, "code": 11140}),              patch.object(growth_tasks, "sweep_account") as growth,              patch.object(credits, "fetch_credits") as balance:
            result = converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
        self.assertIsNone(result)
        self.assertTrue(self.pool._index_cm[entry["cm"]]["auto_disabled"])
        self.assertFalse(model_policy.credential_enabled(converter.CONFIG, entry))
        self.travel_mock.assert_not_called()
        growth.assert_not_called()
        balance.assert_not_called()

    def test_daily_chat_restriction_disables_account_and_skips_balance(self):
        entry = self.entries["intl-work"]
        self.preference(entry, "auto_daily_chat", True)
        with patch.object(daily_chat, "is_due", return_value=True),              patch.object(daily_chat, "perform", return_value={
                 "ok": False, "state": "rejected", "http_status": 403, "code": 11140}),              patch.object(credits, "fetch_credits") as balance:
            result = converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
        self.assertIsNone(result)
        self.assertTrue(self.pool._index_cm[entry["cm"]]["auto_disabled"])
        self.assertFalse(model_policy.credential_enabled(converter.CONFIG, entry))
        balance.assert_not_called()

    def test_busy_growth_credential_does_not_block_another_account(self):
        a = self.entry["cm"]
        b = self.entries["cn-work"]["cm"]
        identity = self.entry["account_key"]

        def manual_check():
            try:
                Management(converter)._growth_chain_context(identity)
            except growth_tasks.AccessStopped as error:
                return error.details["error_kind"]
            return None

        for name, method, check in (
                ("outbound", "summary", lambda: self.pool.growth_block(a, a._generation)),
                ("manual", "get_headers", manual_check)):
            read = getattr(a, method)
            entered, release = threading.Event(), threading.Event()

            def busy_read(*args, **kwargs):
                with a._lock:
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("credential was not released")
                    return read(*args, **kwargs)

            with (self.subTest(entry=name), patch.object(a, method, side_effect=busy_read),
                  ThreadPoolExecutor(2) as workers):
                waiting = workers.submit(check)
                try:
                    self.assertTrue(entered.wait(2))
                    other = workers.submit(self.pool.growth_block, b, b._generation)
                    self.assertIsNone(other.result(timeout=1))
                    with self.pool._lock:
                        self.pool.entry_for(a)["restricted"] = True
                finally:
                    release.set()
                try:
                    self.assertEqual(waiting.result(timeout=2), "restricted")
                finally:
                    with self.pool._lock:
                        self.pool.entry_for(a)["restricted"] = False
        self.assertFalse(self.requests)

    def test_growth_context_rechecks_token_expiry_without_refresh(self):
        cm = self.entry["cm"]
        with patch.object(cm, "_is_expired", side_effect=[False, True]), patch.object(cm, "_refresh") as refresh:
            with self.assertRaises(growth_tasks.AccessStopped):
                Management(converter)._growth_chain_context(self.entry["account_key"])
        refresh.assert_not_called()
        self.assertFalse(self.requests)

    def test_growth_guard_checks_expiry_at_final_authorization(self):
        cm = self.entry["cm"]
        now = [converter.time.time()]
        read = cm.summary

        def delayed_read():
            summary = read()
            now[0] = summary["token_expires_at"] / 1000 - 59
            return summary

        with patch.object(converter.time, "time", side_effect=lambda: now[0]), patch.object(cm, "summary", delayed_read):
            self.assertEqual(self.pool.growth_block(cm, cm._generation), "unavailable")
        self.assertFalse(self.requests)

    def test_manual_growth_restriction_stops_batch_and_honors_generation(self):
        management = Management(converter)
        entry = self.entry
        identity = entry["account_key"]
        self.control.set_growth_auto(identity, {"skill_1": True, "chat_5": True})
        for stale in (True, False):
            posts = []

            def restrict(client, token, uid, domain, method, path, **kwargs):
                if method == "GET":
                    return {"tasks": [{"task_code": code, "accept_status": "accepted", "locked": False,
                                       "current": 1, "target": 1} for code in ("skill_1", "chat_5")]}
                posts.append(path)
                if stale:
                    entry["cm"].invalidate()
                raise growth_tasks.Failure("http", 403, 11140, "private-fixture-msg")

            with self.subTest(stale=stale), patch.object(growth_tasks, "_growth_request", side_effect=restrict):
                management.admin_growth_auto_all(identity)
                job = finished_growth_job(identity)
                self.assertEqual(len(posts), 1)
                self.assertEqual([r["outcome"] for r in job["results"]], ["failed", "skipped"])
                self.assertEqual(bool(self.pool._index_cm[entry["cm"]].get("restricted")), not stale)
                self.assertNotIn("private-fixture-msg", str(job))
        records = [r["details"] for r in self.audit.list_records("admin")["items"] if r["action"] == "growth.result"]
        self.assertEqual(sorted(r["outcome"] for r in records), ["failed", "failed", "skipped", "skipped"])
        self.assertTrue(all(r["source"] == "manual_batch" and r["restricted"] for r in records))

    def test_manual_growth_restricted_list_never_starts_action(self):
        identity = self.entry["account_key"]
        with patch.object(growth_tasks, "list_tasks", side_effect=growth_tasks.Failure("http", 403, 11140)) as read:
            with self.assertRaises(HTTPException) as error:
                Management(converter).admin_growth_auto_all(identity)
        self.assertEqual(error.exception.status_code, 403)
        read.assert_called_once()
        self.assertTrue(self.pool._index_cm[self.entry["cm"]]["restricted"])
        row, = [r["details"] for r in self.audit.list_records("admin")["items"] if r["action"] == "growth.result"]
        self.assertEqual((row["operation"], row["outcome"], row["restricted"]), ("list", "failed", True))

    def test_hourly_chain_does_not_replay_an_unconfirmed_sweep_claim(self):
        entry = self.entry
        self.preference(entry, "auto_checkin", False)
        self.preference(entry, "auto_travel", False)
        self.control.set_growth_auto(entry["account_key"], {"skill_1": True})
        task = growth_tasks._parse_task({"task_code": "skill_1", "current": 1, "target": 1,
                                         "accept_status": "accepted", "locked": False})
        with patch.object(growth_tasks, "list_tasks", return_value=[task]), patch.object(
                growth_tasks, "claim_reward", side_effect=growth_tasks.Failure("claim_unconfirmed")) as claim:
            self.periodic(entry)
        claim.assert_called_once()
        records = [r["details"] for r in self.audit.list_records("runtime")["items"] if r["action"] == "growth.result"]
        self.assertEqual([(r["source"], r["outcome"]) for r in reversed(records)],
                         [("sweep", "pending"), ("scheduled", "skipped")])

    def test_hourly_growth_401_stops_account_sync_without_disabling_account(self):
        entry = self.entry
        identity = entry["account_key"]
        self.control.set_auto_checkin(identity, False)
        self.control.set_auto_travel(identity, False)
        self.control.set_growth_auto(identity, {"skill_1": True})
        with (patch.object(httpx.MockTransport, "handle_request", autospec=True,
                           return_value=httpx.Response(401, json={})) as upstream,
              patch.object(credits, "fetch_credits") as balance):
            ref = converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
        upstream.assert_called_once()
        request = upstream.call_args.args[1]
        self.assertEqual((request.method, request.url.path), ("GET", growth_tasks.TASKS_PATH))
        balance.assert_not_called()
        self.assertIsNone(ref)
        self.assertFalse(self.pool.entry_for(entry["cm"]).get("restricted"))
        reopened = ControlStore(self.root / "control.sqlite3")
        self.addCleanup(reopened.close)
        settings = reopened.snapshot()["credentials"][identity]
        self.assertTrue(settings.get("enabled", True))
        self.assertFalse(settings.get("auto_disabled"))

    def test_hourly_growth_restriction_stops_chains_and_balance(self):
        entry = self.entry
        self.preference(entry, "auto_checkin", False)
        self.preference(entry, "auto_travel", False)
        self.control.set_growth_auto(entry["account_key"], {"chat_5": True, "skill_1": True})
        with patch.object(growth_tasks, "list_tasks", return_value=[]), patch.object(
                converter.growth_chains, "run", side_effect=growth_tasks.Failure("http", 403, 11140)) as run, patch.object(
                credits, "fetch_credits") as balance:
            converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
        run.assert_called_once()
        balance.assert_not_called()
        self.assertTrue(self.pool._index_cm[entry["cm"]]["restricted"])
        results = [r["details"] for r in self.audit.list_records("runtime")["items"] if r["action"] == "growth.result"]
        self.assertEqual([(r["source"], r["outcome"]) for r in reversed(results)],
                         [("sweep", "empty"), ("scheduled", "failed"), ("scheduled", "skipped")])

    def test_disabled_lease_blocks_claim_after_list(self):
        entry = self.entry
        ctx = Management(converter)._growth_chain_context(entry["account_key"])

        def read(ctx, code):
            self.control.set_credential(entry["account_key"], False)
            return growth_tasks._parse_task({"task_code": code, "current": 1, "target": 1,
                                             "accept_status": "accepted", "locked": False})

        with patch.object(converter.growth_chains, "_read_task", side_effect=read), patch.object(
                growth_tasks.httpx.Client, "stream", side_effect=AssertionError("unexpected request")) as send:
            result = converter.growth_chains.execute("skill_1", ctx)
        send.assert_not_called()
        self.assertEqual(result["outcome"], "skipped")

    def test_rejected_token_stops_batch_without_official_restriction(self):
        identity = self.entry["account_key"]
        self.control.set_growth_auto(identity, {"skill_1": True, "chat_5": True})
        with patch.object(growth_tasks, "list_tasks", side_effect=growth_tasks.Failure("http", 401)) as read, \
                patch.object(Management, "_growth_task_list", return_value=[]):
            Management(converter).admin_growth_auto_all(identity)
            job = finished_growth_job(identity)
        read.assert_called_once()
        self.assertEqual([r["outcome"] for r in job["results"]], ["failed", "skipped"])
        self.assertFalse(self.pool._index_cm[self.entry["cm"]].get("restricted"))

    def test_growth_exception_restriction_disables_account_and_skips_balance(self):
        entry = self.entry
        self.preference(entry, "auto_checkin", False)
        self.preference(entry, "auto_travel", False)
        self.preference(entry, "auto_growth", True)
        with patch.object(growth_tasks, "sweep_account",
                          side_effect=growth_tasks.Failure("business", 403, 11140)) as growth,              patch.object(credits, "fetch_credits") as balance:
            result = converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
        self.assertIsNone(result)
        self.assertTrue(self.pool._index_cm[entry["cm"]]["auto_disabled"])
        self.assertFalse(model_policy.credential_enabled(converter.CONFIG, entry))
        growth.assert_called_once()
        balance.assert_not_called()

    def test_background_nonrestriction_errors_do_not_disable_or_cool(self):
        entry = self.entry
        self.preference(entry, "auto_checkin", False)
        self.preference(entry, "auto_travel", False)
        self.preference(entry, "auto_growth", True)
        for code in (1001, 11134):
            with self.subTest(code=code), \
                 patch.object(growth_tasks, "sweep_account",
                              side_effect=growth_tasks.Failure("business", 403, code)), \
                 patch.object(credits, "fetch_credits", return_value={"credits": 10, "intl": False}):
                result = converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
            self.assertIsNotNone(result)
            internal = self.pool._index_cm[entry["cm"]]
            self.assertIsNone(internal.get("auto_disabled"))
            self.assertEqual(internal["fail_until"], 0.0)
            self.assertTrue(model_policy.credential_enabled(converter.CONFIG, entry))

    def test_cookie_preferences_require_csrf(self):
        self.client.headers.pop('authorization', None)
        self.client.cookies.clear()
        self.assertEqual(self.client.patch(self.url, json={'auto_checkin': False}).status_code, 401)
        r = self.client.post('/admin/session', json=credentials('synthetic-management-key'), headers={'Origin': 'https://testserver'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.patch(self.url, json={'auto_checkin': False}).status_code, 403)
        self.client.headers.update({'Origin': 'https://testserver', 'X-CSRF-Token': r.json()['csrf_token']})
        self.preference(self.entry, 'auto_checkin', False)


    def test_enterprise_travel_is_exempt_and_no_longer_reports_an_upstream_403(self):
        """Replays the reported symptom: an enterprise card stuck on 阶段：状态查询 · HTTP 403.

        The growth center is personal-only, so the account must be recognised as exempt
        before any request is made, and the stale refusal must be cleared from the ledger
        so the dashboard stops presenting a permanent bound as the current travel state.
        """
        self.add_account('enterprise-tenant', 'cn-cli', enterprise='fylzonuezfnk')
        # A tenant is a separate identity, so the pool must be rebuilt around both files.
        self.configure(profiles=('cn-cli', 'enterprise-tenant'))
        entry = self.entries['enterprise-tenant']
        # Seed the exact failure the operator saw.
        self.ledger.update_travel(entry['id'], {'ok': False, 'state': 'unknown', 'phase': 'status',
                                                'error_kind': 'http', 'http_status': 403, 'code': 403,
                                                'message': '状态查询失败，未执行写操作'})
        self.assertTrue(entry['enterprise'])
        self.assertFalse(model_policy.credential_auto_travel(converter.CONFIG, entry))
        # The periodic sweep clears the stale refusal instead of replaying it.
        with patch.object(credits, 'fetch_credits', return_value={'credits': 10, 'intl': False}):
            converter._sync_credits(self.pool, self.ledger, entry, checkin=True, failed=set())
        travel_row = self.ledger.entry(entry['id'])['travel']
        self.assertEqual(travel_row['state'], 'unavailable')
        self.assertIsNone(travel_row.get('http_status'))
        self.assertIsNone(travel_row.get('error_kind'))
        self.assertIn('企业账号', travel_row['message'])
        # The admin row and the manual action both report the exemption without any request.
        rows = self.client.get('/admin/credentials').json()['credentials']
        row = next(r for r in rows if r['name'] == 'enterprise-tenant.info')
        self.assertIs(row['travel_supported'], False)
        self.assertIs(row['auto_travel'], False)
        self.assertEqual(row['travel']['state'], 'unavailable')
        self.travel_mock.reset_mock()
        self.requests.clear()
        result = self.post(entry, 'travel')
        self.assertTrue(result['skipped'])
        self.assertIn('企业账号', result['message'])
        self.travel_mock.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_a_manual_sync_also_clears_the_stale_travel_refusal(self):
        """The sync button runs with checkin=False, so the cleanup must not depend on it.

        Otherwise the operator can press 同步 repeatedly and the stale 403 stays on the
        card until the next full sweep, which is exactly the state that was reported.
        """
        self.add_account('enterprise-tenant', 'cn-cli', enterprise='fylzonuezfnk')
        self.configure(profiles=('cn-cli', 'enterprise-tenant'))
        entry = self.entries['enterprise-tenant']
        stale = {'ok': False, 'state': 'unknown', 'phase': 'status', 'error_kind': 'http',
                 'http_status': 403, 'code': 403, 'message': '状态查询失败，未执行写操作'}
        self.ledger.update_travel(entry['id'], dict(stale))
        with patch.object(credits, 'fetch_credits', return_value={'credits': 10, 'intl': False}):
            converter._sync_credits(self.pool, self.ledger, entry, checkin=False, failed=set())
        travel_row = self.ledger.entry(entry['id'])['travel']
        self.assertEqual(travel_row['state'], 'unavailable')
        self.assertIsNone(travel_row.get('http_status'))
        self.assertIn('企业账号', travel_row['message'])
        # A second sync must not rewrite the same notice, so an exempt account stays quiet.
        revision = self.ledger.revision
        with patch.object(credits, 'fetch_credits', return_value={'credits': 10, 'intl': False}):
            converter._sync_credits(self.pool, self.ledger, entry, checkin=False, failed=set())
        self.assertEqual(self.ledger.entry(entry['id'])['travel'], travel_row)
        self.assertGreaterEqual(revision, 0)

    def test_a_personal_account_keeps_travelling(self):
        entry = self.entries['cn-cli']
        self.assertFalse(entry.get('enterprise') is True)
        self.assertTrue(model_policy.credential_auto_travel(converter.CONFIG, entry))
        self.assertTrue(self.post(entry, 'travel')['ok'])
        self.travel_mock.assert_called_once()


class CheckinProtocolTests(unittest.TestCase):
    def test_status_requires_active_and_explicit_today_flag(self):
        cases = [({}, 'unknown'), ({'active': True}, 'unknown'), ({'active': 'true', 'today_checked_in': False}, 'unknown'),
                 ({'active': False}, 'inactive'), ({'active': True, 'today_checked_in': False}, 'available'),
                 ({'active': True, 'today_checked_in': True}, 'already')]
        for data, expected in cases:
            with self.subTest(data=data), patch.object(credits, '_checkin_request', return_value=(200, {'code': 0, 'data': data}, '')):
                self.assertEqual(credits.fetch_checkin_status('synthetic')['state'], expected)

    def test_service_failures_are_not_already_checked_in(self):
        for status in (0, 401, 403, 404, 429, 500, 503):
            with self.subTest(status=status), patch.object(credits, '_checkin_request', return_value=(status, {'code': 1001}, '')):
                self.assertFalse(credits.daily_checkin('synthetic')['ok'])
                self.assertEqual(credits.fetch_checkin_status('synthetic')['state'], 'unknown')

    def test_business_code_mapping_and_untrusted_messages(self):
        for code, message, expected in [(1001, '', 'already'), (1002, '', 'not_eligible'), (1003, '', 'inactive'),
                (10001, '活动未开启', 'inactive'), (10001, '今日已签到', 'already'), (10001, 'synthetic-secret', 'error'),
                (None, '', 'error'), (False, '', 'error'), (0.1, '', 'error')]:
            with self.subTest(code=code, message=message):
                r = checkin.normalize(credits.classify_checkin_result(True, code, message))
                self.assertEqual(r['state'], expected)
                self.assertNotIn('synthetic-secret', r['message'])
        self.assertEqual(checkin.view({'ok': False, 'code': 10001, 'message': '签到活动未开启或已过期'})['state'], 'inactive')
        self.assertEqual(checkin.view({'ok': False, 'code': 1001})['state'], 'unknown')

    def test_unknown_status_never_claims(self):
        with patch.object(credits, 'fetch_checkin_status', return_value={'state': 'unknown'}), patch.object(credits, 'daily_checkin') as claim:
            result = checkin.perform('synthetic')
            self.assertFalse(result['ok'])
            claim.assert_not_called()

    def test_concurrent_check_ins_for_one_account_claim_once(self):
        entered, release = threading.Event(), threading.Event()
        statuses, claims = [], []

        def status(*args, **kwargs):
            statuses.append(threading.current_thread().name)
            if len(statuses) == 1:
                entered.set()
                release.wait(5)
            return {'state': 'already', 'already': True} if claims else {'state': 'available'}

        def claim(*args, **kwargs):
            claims.append(threading.current_thread().name)
            return {'ok': True}

        with patch.object(credits, 'fetch_checkin_status', side_effect=status), \
                patch.object(credits, 'daily_checkin', side_effect=claim):
            first = threading.Thread(target=checkin.perform, args=('synthetic',), kwargs={'key': 'account'})
            first.start()
            self.assertTrue(entered.wait(5))
            second = threading.Thread(target=checkin.perform, args=('synthetic',), kwargs={'key': 'account'})
            second.start()
            second.join(0.2)
            # The second caller waits for the first claim instead of querying alongside it.
            self.assertEqual(len(statuses), 1)
            release.set()
            for thread in (first, second):
                thread.join(5)
        self.assertEqual(len(claims), 1)
        self.assertEqual(len(statuses), 2)

if __name__ == '__main__':
    unittest.main()
