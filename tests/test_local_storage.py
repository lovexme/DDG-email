"""Exercise the source storage functions without importing server/network code."""
import ast
import copy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load_functions(file, names, env):
    tree = ast.parse((ROOT / file).read_text())
    subset = ast.Module(body=[
        node for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names
    ], type_ignores=[])
    exec(compile(subset, file, "exec"), env)
    return env


class LocalStorageTests(unittest.TestCase):
    def test_config_merges_unrelated_changes_and_leaves_corruption_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "settings.json")
            scope = load_functions("duck_webui.py", {
                "ConfigUnreadable", "ConfigSnapshot", "_reject_nonfinite",
                "validate_config", "load_config", "save_config",
            }, dict(copy=copy, json=json, tempfile=tempfile, os=os,
                    CONFIG_PATH=path, CONFIG_LOCK=threading.RLock(),
                    DEFAULT_CONFIG={"proxies": [], "mail_sources_enabled": {},
                                    "supply_min": 20, "prod_count": 30}))
            load, save = scope["load_config"], scope["save_config"]
            first, second = load(), load()
            first["supply_min"] = 12
            second["prod_count"] = 3
            save(first)
            save(second)
            self.assertEqual((load()["supply_min"], load()["prod_count"]), (12, 3))
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text("{broken")
            with self.assertRaises(scope["ConfigUnreadable"]):
                save(second)
            self.assertEqual(path.read_text(), "{broken")

    def test_db_migration_failure_rolls_back_and_next_open_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "fixture.db")
            scope = load_functions("duck_pool.py", {"_db", "_init_schema"},
                                   dict(sqlite3=sqlite3, os=os,
                                        Optional=__import__("typing").Optional,
                                        DB_PATH=path, _conn_local=threading.local(),
                                        _cf_domain_list=set, _cf_domain_match=lambda _: False))
            original = scope["_init_schema"]

            def fail(conn):
                conn.execute("CREATE TABLE doomed(id)")
                raise sqlite3.OperationalError("fixture")

            scope["_init_schema"] = fail
            with self.assertRaises(sqlite3.OperationalError):
                scope["_db"]()
            with sqlite3.connect(path) as probe:
                self.assertIsNone(probe.execute(
                    "SELECT name FROM sqlite_master WHERE name='doomed'").fetchone())
            scope["_init_schema"] = original
            conn = scope["_db"]()
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertIsNotNone(conn.execute("SELECT name FROM schema_migrations").fetchone())
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            conn.close()
