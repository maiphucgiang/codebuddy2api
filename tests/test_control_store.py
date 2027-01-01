"""Control metadata tests: isolated temporary databases only."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import tempfile
import unittest

from app.control_store import ConflictError, ControlStore
from app.settings import apply_persisted_settings, resolve_settings, validate_settings


class ControlStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "control.sqlite3"
        self.store = ControlStore(self.path)
        self.addCleanup(self.store.close)

    def test_reopen_and_schema(self):
        state = self.store.update_settings({"max_images": 3}, 0)
        self.assertEqual(state["revision"], 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], ControlStore.SCHEMA_VERSION)
        other = ControlStore(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.snapshot()["settings"], {"max_images": 3})

    def test_v2_database_upgrades_api_keys_schema(self):
        self.store.update_settings({"max_images": 3}, 0)
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX api_keys_single_admin")
            db.execute("DROP TABLE api_keys")
            db.execute("PRAGMA user_version=2")
        reopened = ControlStore(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.snapshot()["settings"], {"max_images": 3})
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIn("api_keys", {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")})
            self.assertTrue(db.execute(
                "SELECT 1 FROM pragma_index_list('api_keys') WHERE name='api_keys_single_admin' AND \"unique\"=1"
            ).fetchone())

    def test_corrupt_api_keys_schema_is_rejected_without_deleting_rows(self):
        from app.api_keys import KeyStore
        for mode in ("column", "index"):
            with self.subTest(mode=mode):
                path = self.root / f"corrupt-{mode}.sqlite3"
                store = ControlStore(path)
                KeyStore(store).create(name="preserved", kind="standard")
                store.close()
                with closing(sqlite3.connect(path)) as db, db:
                    if mode == "column":
                        db.execute("ALTER TABLE api_keys DROP COLUMN version")
                    else:
                        db.execute("DROP INDEX api_keys_single_admin")
                        db.execute("CREATE INDEX api_keys_single_admin ON api_keys(type)")
                with self.assertRaisesRegex(ValueError, "api_keys (表|索引)结构不匹配"):
                    ControlStore(path)
                with closing(sqlite3.connect(path)) as db, db:
                    self.assertEqual(db.execute("SELECT count(*) FROM api_keys").fetchone()[0], 1)

    def test_snapshot_is_detached(self):
        self.store.update_model("real", {"public_id": "public", "credential_ids": ["fingerprint"]}, 0)
        snapshot = self.store.snapshot()
        snapshot["models"]["real"]["credential_ids"].append("other")
        self.assertEqual(self.store.snapshot()["models"]["real"]["credential_ids"], ["fingerprint"])

    def test_atomic_revision_conflict(self):
        def update(value):
            try:
                self.store.update_settings({"max_images": value}, 0)
                return True
            except ConflictError:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(update, range(8))), 1)
        self.assertEqual(self.store.snapshot()["revision"], 1)

    def test_cross_connection_conflict(self):
        other = ControlStore(self.path)
        self.addCleanup(other.close)
        self.store.update_settings({"max_images": 2}, 0)
        with self.assertRaises(ConflictError):
            other.update_settings({"max_images": 5}, 0)

    def test_failed_import_respects_newer_routing_writes(self):
        other = ControlStore(self.path)
        self.addCleanup(other.close)
        for key, changes in (("same-value", [False]), ("reenabled", [True]),
                             ("toggled", [True, False])):
            with self.subTest(key=key):
                self.store.set_routing_enabled(key, True)
                with self.assertRaisesRegex(OSError, "disk full"):
                    with self.store.exclude_during_import(key):
                        self.assertFalse(self.store.snapshot()["credentials"][key]["routing_enabled"])
                        for value in changes:
                            other.set_routing_enabled(key, value)
                        raise OSError("disk full")
                reopened = ControlStore(self.path)
                self.addCleanup(reopened.close)
                for store in (self.store, reopened):
                    self.assertIs(store.snapshot()["credentials"][key].get("routing_enabled", True),
                                  changes[-1])
                    self.assertEqual(store.revision, other.revision)

    def test_failed_import_preserves_unrelated_edits_and_restores_routing(self):
        other = ControlStore(self.path)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(OSError, "disk full"):
            with self.store.exclude_during_import("primary"):
                other.set_auto_checkin("primary", False)
                other.set_routing_enabled("secondary", False)
                raise OSError("disk full")
        reopened = ControlStore(self.path)
        self.addCleanup(reopened.close)
        records = reopened.snapshot()["credentials"]
        self.assertEqual(records["primary"], {"enabled": True, "auto_checkin": False})
        self.assertFalse(records["secondary"]["routing_enabled"])

    def test_failed_import_cannot_undo_later_excluded_import(self):
        other = ControlStore(self.path)
        self.addCleanup(other.close)
        with self.assertRaisesRegex(OSError, "disk full"):
            with self.store.exclude_during_import("primary"):
                with other.exclude_during_import("primary"):
                    pass
                raise OSError("disk full")
        reopened = ControlStore(self.path)
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.snapshot()["credentials"]["primary"]["routing_enabled"])
        self.assertEqual(reopened.revision, other.revision)

    def test_invalid_rules_never_commit(self):
        for rule in ({"region": "cn", "profile": "intl-work"}, {"enabled": 1}, {"credential_ids": "id"},
                     {"public_id": "other"}, {"accessToken": "not-allowed"}):
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                self.store.update_model("real", rule, 0, known_models=["real", "other"])
        self.assertEqual(self.store.snapshot()["revision"], 0)

    def test_alias_collision_and_chains(self):
        self.store.update_model("real", {"public_id": "alias", "enabled": False}, 0)
        for source, rule in (("other", {"public_id": "alias"}), ("alias", {"public_id": "third"})):
            with self.assertRaises(ValueError):
                self.store.update_model(source, rule, 1)
        self.assertEqual(self.store.snapshot()["revision"], 1)

    def test_legacy_combined_scopes_load_without_widening_and_require_explicit_edit(self):
        from app import model_policy
        legacy = {"public_id": "legacy", "enabled": True, "keep_original": False,
                  "region": "cn", "profile": None, "credential_ids": ["cn-account", "intl-account"]}
        self.store._update(0, lambda state: state["models"].update({"real": legacy}))
        reopened = ControlStore(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.snapshot()["models"]["real"], legacy)
        config = {"control_store": reopened}
        self.assertTrue(model_policy.route_allowed(config, {"profile": "cn-cli", "account_key": "cn-account"}, "real"))
        self.assertFalse(model_policy.route_allowed(config, {"profile": "intl-cli", "account_key": "intl-account"}, "real"))
        with self.assertRaises(ValueError):
            reopened.update_model("real", legacy, 1)
        self.assertEqual(reopened.snapshot()["revision"], 1)


    def test_bulk_enabled_updates_only_flag_atomically(self):
        self.store.update_model("a", {"public_id": "alias-a", "keep_original": True,
                                      "credential_ids": ["fp"]}, 0, ["a", "b"])
        legacy = {"public_id": "legacy", "enabled": True, "keep_original": False,
                  "region": "cn", "profile": None, "credential_ids": ["cn-account"]}
        self.store._update(1, lambda state: state["models"].update({"legacy": legacy}))

        state = self.store.update_models_enabled(["a", "b", "legacy"], False, 2, ["a", "b", "legacy"])
        self.assertEqual(state["revision"], 3)  # One bump for the whole batch.
        self.assertFalse(state["models"]["a"]["enabled"])
        self.assertEqual(state["models"]["a"]["public_id"], "alias-a")
        self.assertTrue(state["models"]["a"]["keep_original"])
        self.assertEqual(state["models"]["a"]["credential_ids"], ["fp"])
        self.assertEqual(state["models"]["b"], {
            "public_id": "b", "upstream_id": "b", "custom": False, "enabled": False,
            "keep_original": False, "region": None, "profile": None, "credential_ids": [],
        })
        # Legacy scope intersections survive toggling enabled.
        self.assertFalse(state["models"]["legacy"]["enabled"])
        self.assertEqual(state["models"]["legacy"]["region"], "cn")
        self.assertEqual(state["models"]["legacy"]["credential_ids"], ["cn-account"])

        # An unknown id aborts the batch with no partial writes and no revision bump.
        with self.assertRaises(ValueError):
            self.store.update_models_enabled(["a", "ghost"], True, 3, ["a", "b", "legacy"])
        self.assertEqual(self.store.snapshot()["revision"], 3)
        self.assertFalse(self.store.snapshot()["models"]["a"]["enabled"])

        with self.assertRaises(ConflictError):
            self.store.update_models_enabled(["a"], True, 2, ["a"])
        for bad_sources, bad_enabled in (([], False), (["a", "a"], False), (("a",), False),
                                         (["a"], 1), (["a"], "false")):
            with self.assertRaises(ValueError):
                self.store.update_models_enabled(bad_sources, bad_enabled, 3, ["a"])
        self.assertEqual(self.store.snapshot()["revision"], 3)

        # Catalog-only alias collisions and restart reload must not block an enabled-only toggle.
        self.store.update_model("my-upstream", {"public_id": "new-model"}, 3, ["my-upstream"])
        state = self.store.update_models_enabled(["my-upstream"], False, 4, ["my-upstream", "new-model"])
        self.assertFalse(state["models"]["my-upstream"]["enabled"])
        self.assertEqual(state["models"]["my-upstream"]["public_id"], "new-model")
        reopened = ControlStore(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.snapshot()["models"]["my-upstream"]["public_id"], "new-model")
        self.assertFalse(reopened.snapshot()["models"]["my-upstream"]["enabled"])
        with self.assertRaises(ValueError):
            self.store.update_models_enabled(["a" * 161], False, 5, ["a" * 161])
        self.assertEqual(self.store.snapshot()["revision"], 5)

    def test_unbind_credential_removes_only_the_target_identity(self):
        self.store.update_model("real", {"public_id": "public", "credential_ids": ["fingerprint", "other"]}, 0)
        self.store.update_model("second", {"credential_ids": ["fingerprint"]}, 1)
        self.store.update_model("third", {"credential_ids": ["other"]}, 2)
        affected = self.store.unbind_credential("fingerprint")
        self.assertEqual(affected, {"real": ["fingerprint", "other"], "second": ["fingerprint"]})
        self.assertEqual(self.store.snapshot()["revision"], 4)  # Three setup bumps, then one for the unbind.
        self.assertEqual(self.store.snapshot()["models"]["real"]["credential_ids"], ["other"])
        self.assertEqual(self.store.snapshot()["models"]["second"]["credential_ids"], [])
        self.assertEqual(self.store.snapshot()["models"]["third"]["credential_ids"], ["other"])
        self.assertEqual(self.store.unbind_credential("unknown-identity"), {})  # No-op keeps the revision.
        self.assertEqual(self.store.snapshot()["revision"], 4)
        self.store.restore_bindings("fingerprint", affected)  # Rollback restores both rules in one bump.
        self.assertEqual(self.store.snapshot()["models"]["real"]["credential_ids"], ["fingerprint", "other"])
        self.assertEqual(self.store.snapshot()["models"]["second"]["credential_ids"], ["fingerprint"])
        self.assertEqual(self.store.snapshot()["revision"], 5)
        self.store.restore_bindings("fingerprint", affected)  # An already-restored state bumps nothing.
        self.assertEqual(self.store.snapshot()["revision"], 5)

    def test_rollback_keeps_concurrent_edits_and_deleted_rules(self):
        self.store.update_model("real", {"credential_ids": ["fingerprint", "other"]}, 0)
        self.store.update_model("gone", {"custom": True, "public_id": "gone-public", "credential_ids": ["fingerprint"]}, 1)
        affected = self.store.unbind_credential("fingerprint")
        revision = self.store.snapshot()["revision"]
        # Concurrent edits: one rule rebound elsewhere, another deleted outright.
        self.store.update_model("real", {"credential_ids": ["fresh"]}, revision)
        self.store.delete_model("gone", self.store.snapshot()["revision"])
        self.store.restore_bindings("fingerprint", affected)
        self.assertEqual(self.store.snapshot()["models"]["real"]["credential_ids"], ["fresh"])
        self.assertNotIn("gone", self.store.snapshot()["models"])
        with self.assertRaises(ValueError):
            self.store.unbind_credential("not a fingerprint")


    def test_credential_metadata_and_no_secret_settings(self):
        self.store.set_credential("account-fingerprint", False)
        self.assertEqual(self.store.snapshot()["credentials"], {"account-fingerprint": {"enabled": False}})
        for values in ({"api_key": "secret"}, {"auth_dir": "/private"}, {"accessToken": "secret"}, {"max_images": True}):
            with self.assertRaises(ValueError):
                self.store.update_settings(values, 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            raw = db.execute("SELECT payload FROM control").fetchone()[0]
        self.assertNotIn("secret", raw)
        self.assertEqual(self.store.snapshot()["revision"], 1)

    def test_corrupt_and_unknown_database_are_not_reinitialized(self):
        bad = self.root / "bad.sqlite3"
        bad.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            ControlStore(bad)
        empty = self.root / "empty.sqlite3"
        empty.touch()
        with self.assertRaises(ValueError):
            ControlStore(empty)
        unknown = self.root / "unknown.sqlite3"
        with closing(sqlite3.connect(unknown)) as db, db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaises(ValueError):
            ControlStore(unknown)
        with closing(sqlite3.connect(unknown)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 999)

    def test_setting_precedence_and_source_redaction(self):
        self.store.update_settings({"max_images": 3, "image_policy": "error", "port": 9000}, 0)
        config = {"control_store": self.store, "max_images": 7, "api_key": "synthetic-secret", "auth_dir": "/private"}
        apply_persisted_settings(config, explicit=["max_images"], environ={"CODEBUDDY2API_IMAGE_POLICY": "truncate"})
        self.assertEqual((config["max_images"], config["image_policy"], config["port"]), (7, "truncate", 9000))
        items = {item["key"]: item for item in resolve_settings(config)}
        self.assertEqual(items["max_images"]["source"], "cli")
        self.assertTrue(items["max_images"]["locked"])
        self.assertEqual(items["image_policy"]["source"], "environment")
        self.assertIsNone(items["api_key"]["value"])
        self.assertIsNone(items["auth_dir"]["value"])
        for invalid in ({"usd_rate": float("nan")}, {"port": 65536},
                        {"audit_diagnostic_bytes": 4 * 1024 * 1024 + 1}):
            with self.assertRaises(ValueError):
                validate_settings(invalid)

    def test_tool_metadata_persistence_precedence_and_locking(self):
        key = "keep_tool_metadata"
        env_key = "CODEBUDDY2API_KEEP_TOOL_METADATA"
        defaults = {"control_store": self.store}
        apply_persisted_settings(defaults, environ={})
        self.assertIs(defaults[key], False)
        initial = next(item for item in resolve_settings(defaults) if item["key"] == key)
        self.assertFalse(initial["locked"])
        self.assertEqual(initial["mode"], "hot")
        self.store.update_settings({key: True}, 0)
        reopened = ControlStore(self.path)
        self.addCleanup(reopened.close)
        for env, explicit, expected, source in (
            ({}, (), True, "management"),
            ({env_key: "false"}, (), False, "environment"),
            ({env_key: "true"}, (key,), False, "cli"),
        ):
            with self.subTest(env=env, explicit=explicit):
                config = {"control_store": reopened, key: False}
                apply_persisted_settings(config, explicit=explicit, environ=env)
                self.assertIs(config[key], expected)
                item = next(item for item in resolve_settings(config) if item["key"] == key)
                self.assertEqual(item["source"], source)
                self.assertEqual(item["locked"], source != "management")
                self.assertIs(item["stored"], True)
        for invalid in ("true", 1, None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_settings({key: invalid})


if __name__ == "__main__":
    unittest.main()
