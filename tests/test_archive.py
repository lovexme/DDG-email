"""Local-only archive regressions, including fault injection on the second write."""
from contextlib import closing, ExitStack
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import admin_storage
import duck_webui

BASE = "http://127.0.0.1:5910"


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = folder / "archive #1.sqlite"
        self.config = folder / "config.json"
        password = "only-for-in-process-archive-tests"
        stack.enter_context(patch.dict(os.environ, DDG_ADMIN_PASSWORD=password))
        stack.enter_context(patch.object(admin_storage, "DB_PATH", str(self.path)))
        stack.enter_context(patch.object(duck_webui, "CONFIG_PATH", str(self.config)))
        self.client = stack.enter_context(TestClient(
            duck_webui.app, base_url=BASE, headers={"Origin": BASE}))
        self.client.auth = ("admin", password)
        admin_storage.prepare(self.path, create=True)
        self.conn = stack.enter_context(closing(sqlite3.connect(self.path, timeout=0.2)))
        with self.conn:
            self.conn.executemany(
                "INSERT INTO addresses(address,used_for,tags,remark) VALUES (?,?,?,?)", [
                    ("one", "", "a_b", "10% off"),
                    ("two", None, "axb", "hello_world"),
                    ("old", "deleted:time", "中文", "old note"),
                    ("taken", "extracted:time", "x, vip", ""),
                    ("special", "gpt_registered:time", "x", ""),
                    ("other", "work", "xx", "hello world"),
                ])
            self.conn.execute("INSERT INTO accounts(username) VALUES ('owner')")

    def rows(self, **params):
        result = self.client.get("/api/addresses", params=params)
        self.assertEqual(result.status_code, 200)
        return {row["address"]: row for row in result.json()["items"]}

    def post(self, path, **body):
        return self.client.post("/api/addresses/" + path, json=body)

    def test_failed_batch_cannot_commit_on_next_edit(self):
        self.conn.execute("""CREATE TRIGGER fault BEFORE UPDATE ON addresses
            WHEN OLD.address='two' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
        self.assertEqual(self.post("delete", addresses=["one", "two"]).status_code, 500)
        self.assertEqual(self.post("other/meta", note="new").status_code, 200)
        self.assertEqual(self.conn.execute(
            "SELECT used_for, remark FROM addresses WHERE address='one'").fetchone(),
            ("", "10% off"))

    def test_batch_limits_and_protection(self):
        self.assertEqual(self.post("delete", addresses=["one"] * 501).status_code, 422)
        result = self.post("delete", addresses=["one", "one", "other", "missing"]).json()
        self.assertEqual(result, {"ok": True, "deleted": 1, "skipped": 2})
        self.assertEqual(self.rows(filt="deleted")["one"]["note"], "10% off")
        self.assertEqual(self.post("one/meta", note="oops").status_code, 409)
        self.assertEqual(self.rows()["other"]["used_for"], "work")

    def test_account_deletion_is_idempotent(self):
        for expected in [1, 0]:
            response = self.client.post("/api/accounts/delete", json={"usernames": ["owner"]})
            self.assertEqual(response.json()["deleted"], expected)

    def test_meta_patch_and_stale_write(self):
        self.assertEqual(self.post("one/meta", tags="中文， vip, VIP").status_code, 200)
        self.assertEqual(self.rows()["one"]["note"], "10% off")
        self.assertEqual(self.post("one/meta", note="new").status_code, 200)
        self.assertEqual(self.post("one/meta", expected_note="10% off", note="lost").status_code, 409)
        row = self.rows()["one"]
        self.assertEqual((row["tags"], row["note"]), ("中文,vip", "new"))
        self.assertEqual(self.post("one/meta", note="").status_code, 200)
        self.assertEqual(self.rows()["one"]["note"], "")
        self.assertEqual(self.post("missing/meta", tags="x").status_code, 404)

    def test_literal_search_and_complete_tags(self):
        for key, term, names in [
            ("search", "%", {"one"}), ("search", "_", {"two"}),
            ("tag", "a_b", {"one"}), ("tag", "中文", {"old"}),
            ("tag", "VIP", {"taken"}), ("tag", "x", {"taken", "special"}),
        ]:
            with self.subTest(term=term):
                self.assertEqual(set(self.rows(**{key: term})), names)

    def test_disjoint_filters_and_stable_pages(self):
        expected = {"unused": {"one", "two"}, "used": {"other"}, "deleted": {"old"},
                    "gpt": {"special"}, "extracted": {"taken"}}
        for state, names in expected.items():
            self.assertEqual(set(self.rows(filt=state)), names)
        self.assertEqual(list(self.rows(limit=2, offset=2)), sorted(self.rows())[2:4])
        self.assertEqual(self.client.get("/api/addresses?filt=unknown").status_code, 422)

    def test_mark_distinguishes_invalid_used_and_missing(self):
        for text in ("  ", "deleted:fake", "gpt_registered:fake"):
            self.assertEqual(self.post("one/mark", used_for=text).status_code, 422)
        self.assertEqual(self.post("one/mark", used_for=" work ").status_code, 200)
        self.assertEqual(self.post("one/mark", used_for="again").status_code, 409)
        self.assertEqual(self.post("missing/mark", used_for="work").status_code, 404)
        self.assertEqual(self.rows()["one"]["used_for"], "work")

    def test_bad_config_or_incomplete_schema_not_ready(self):
        self.config.write_text("{")
        self.assertEqual(self.client.get("/api/health").status_code, 503)
        self.config.unlink()
        self.conn.execute("ALTER TABLE addresses RENAME COLUMN remark TO bad")
        for path in ("/api/health", "/api/addresses", "/api/accounts"):
            self.assertEqual(self.client.get(path).status_code, 503)
        with self.assertRaises(admin_storage.ArchiveUnavailable):
            admin_storage.prepare(self.path)

    def test_offline_upgrade_preserves_a_verified_pre_migration_backup(self):
        with self.assertRaises(FileExistsError):
            admin_storage.prepare(self.path, create=True)
        legacy = self.path.with_name("old.sqlite")
        with closing(sqlite3.connect(legacy)) as db:
            db.executescript("""
                CREATE TABLE accounts(username TEXT PRIMARY KEY,email TEXT,created_at TEXT);
                CREATE TABLE addresses(address TEXT PRIMARY KEY,username TEXT,created_at TEXT,
                    used_for TEXT,remark TEXT);
                INSERT INTO addresses(address,remark) VALUES ('archived','kept');
            """)
        backup = Path(admin_storage.prepare(legacy))
        if os.name == "posix":
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(backup)) as db:
            self.assertNotIn("tags", [r[1] for r in db.execute("PRAGMA table_info(addresses)")])
            self.assertEqual(db.execute("SELECT remark FROM addresses").fetchone(), ("kept",))
        with admin_storage.session(legacy) as db:
            self.assertEqual(db.execute("SELECT tags,remark FROM addresses").fetchone(), ("", "kept"))
            self.assertIn("admin_unused", [r[1] for r in db.execute("PRAGMA index_list(addresses)")])
