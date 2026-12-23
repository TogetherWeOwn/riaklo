import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock
from urllib.error import URLError


script = Path(__file__).with_name("reapply-erasures.py")
spec = importlib.util.spec_from_file_location("recovery", script)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)

SUB = "s" * 43
WINDOW = "w" * 43
ID = "i" * 42 + "A"
TARGET = "00000000-0000-4000-8000-000000000000"


class Database:
    database = "fixture"

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        migrations = script.parents[1] / "workers/api/migrations"
        for migration in sorted(migrations.glob("*.sql")):
            self.conn.executescript(migration.read_text())
        self.query("INSERT INTO accounts VALUES (?, 'closed@example.invalid', 1)", SUB)
        self.query("INSERT INTO auth_sessions VALUES ('session', ?, 1, 300)", SUB)
        self.query("INSERT INTO signin_flows VALUES ('flow', NULL, NULL, 400)")
        self.query("INSERT INTO magic_links VALUES ('link', 'flow', 'closed@example.invalid', 100)")
        self.query("INSERT INTO accounts VALUES (?, 'window@example.invalid', 1)", WINDOW)
        self.query("INSERT INTO auth_sessions VALUES ('revoked-before-restore', ?, 1, 300)", WINDOW)

    def query(self, sql, *params):
        return [dict(row) for row in self.conn.execute(sql, params)]


class ReapplyErasures(unittest.TestCase):
    def test_completed_erasure_and_pending_window_survive_restore(self):
        before_restore = Database()
        before_restore.query("DELETE FROM accounts WHERE sub = ?", SUB)
        before_restore.query("INSERT INTO account_closure_windows VALUES (?, ?, 500, 200)", ID, WINDOW)
        manifest = recovery.capture(before_restore)
        recovery.validate(manifest, before_restore.database)

        restored = Database()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(recovery.check(restored, manifest["closures"], 400))
            for _ in range(2):
                recovery.replay(restored, manifest["closures"], {"drive"}, True, 400)
            self.assertFalse(recovery.check(restored, manifest["closures"], 400))
            self.assertEqual(restored.query("SELECT sub FROM accounts"), [{"sub": WINDOW}])
            self.assertEqual(restored.query("SELECT * FROM auth_sessions"), [])
            self.assertEqual(restored.query("SELECT * FROM magic_links"), [])
            self.assertEqual(restored.query("SELECT client_id FROM account_closure_deliveries"), [{"client_id": "drive"}])
            self.assertEqual(restored.query("SELECT delete_after, account_closed_at FROM account_closure_windows"),
                             [{"delete_after": 500, "account_closed_at": 200}])
            restored.query("DELETE FROM account_closure_deliveries")
            restored.query("UPDATE account_closure_window_deliveries SET announced = 1")
            self.assertTrue(recovery.check(restored, manifest["closures"], 400))
            self.assertFalse(recovery.check(restored, manifest["closures"], 500))
            self.assertEqual(restored.query("SELECT sub FROM account_tombstones"), [{"sub": SUB}])

    def test_pending_purge_keeps_its_id_and_known_closure_date(self):
        def pending(db):
            db.query("INSERT INTO account_closures VALUES (?, ?, 300, 100)", ID, SUB)
            db.query("INSERT INTO account_closure_deliveries VALUES (?, 'drive')", ID)
            return db

        def replayed(manifest, db):
            recovery.validate(manifest, "fixture")
            for _ in range(2):
                recovery.replay(db, manifest["closures"], {"drive"}, True, 400)
            return db.query("SELECT id, closed_at, account_closed_at FROM account_closures")

        erased_pending = pending(Database())
        erased_pending.query("DELETE FROM accounts WHERE sub = ?", SUB)
        dated = [{"id": ID, "closed_at": 300, "account_closed_at": 100}]
        manifest = recovery.capture(erased_pending)
        self.assertEqual(replayed(manifest, Database()), dated)
        self.assertEqual(replayed(manifest, erased_pending), dated)

        acknowledged = pending(Database())
        acknowledged.query("DELETE FROM accounts WHERE sub = ?", SUB)
        acknowledged.query("DELETE FROM account_closure_deliveries")
        manifest = recovery.capture(acknowledged)
        self.assertEqual(replayed(manifest, pending(Database())), dated)
        self.assertEqual(replayed(manifest, Database()),
                         [{"id": recovery.purge_id(SUB), "closed_at": 1, "account_closed_at": None}])

    def test_core_restore_check_rejects_resurrected_credentials_without_closures(self):
        db = Database()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(recovery.check(db, [], 400, True))
            db.query("DELETE FROM auth_sessions")
            self.assertFalse(recovery.check(db, [], 400, True))
            recovery.replay(db, [], set(), True, 400)
            self.assertTrue(recovery.check(db, [], 400, True))

    def test_deleted_row_check_fails_if_data_returns_or_key_is_wrong(self):
        db = Database()
        row = {"table": "accounts", "key": {"sub": SUB}}
        receipt = {"target_database": db.database, "deletions": [row]}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(recovery.check_deleted_rows(db, receipt))
            db.query("DELETE FROM accounts WHERE sub = ?", SUB)
            self.assertTrue(recovery.check_deleted_rows(db, receipt))
            row["key"] = {"misspelled_column": SUB}
            with self.assertRaises(sqlite3.OperationalError):
                recovery.check_deleted_rows(db, receipt)

    def test_failure_output_names_only_the_error_type(self):
        provider_error = URLError(f"D1 rejected sub={SUB} id={ID} with token provider-secret")
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp, "receipts.json")
            receipts.write_text(json.dumps({"target_database": TARGET,
                                            "deletions": [{"table": "accounts", "key": {"sub": SUB}}]}))
            env = {"CLOUDFLARE_ACCOUNT_ID": "a" * 32, "CLOUDFLARE_API_TOKEN": "provider-secret"}
            with mock.patch.dict(os.environ, env), mock.patch.object(recovery, "urlopen", side_effect=provider_error):
                message = recovery.run(["verify-deleted", "--target-db", TARGET, "--manifest", str(receipts)])
        self.assertIn("URLError", message)
        for private in (SUB, ID, "provider-secret"):
            self.assertNotIn(private, message)


if __name__ == "__main__":
    unittest.main()
