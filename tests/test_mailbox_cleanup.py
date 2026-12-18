"""All data in this suite is synthetic. No mail services or network listeners."""
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import admin_storage as storage
import duck_webui as web

BASE = "http://127.0.0.1:5910"
DOMAIN = {"channel": "cf", "domain": "EXAMPLE.test", "target": "both"}


class Cleanup(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        path = tmp / "archive.sqlite"
        pw = "synthetic-local-password-for-tests"
        stack.enter_context(patch.dict(os.environ, DDG_ADMIN_PASSWORD=pw, CF_DOMAINS="", CF_DOMAIN=""))
        stack.enter_context(patch.object(storage, "DB_PATH", str(path)))
        stack.enter_context(patch.object(web, "CONFIG_PATH", str(tmp / "test.json")))
        storage.prepare(path, create=True)
        self.db = stack.enter_context(closing(sqlite3.connect(path)))
        with self.db:
            self.db.executescript("""
                CREATE TABLE bind_mailboxes(email TEXT PRIMARY KEY,source TEXT,credential TEXT);
                CREATE TABLE attempts(username TEXT,email TEXT,mail_source TEXT);
                INSERT INTO accounts(username,email) VALUES ('a','Alice@example.test'),
                    ('b','bob@EXAMPLE.TEST'),('c','outside@sub.example.test'),
                    ('d','work@example.test'),('e','mystery@example.test');
                INSERT INTO bind_mailboxes VALUES ('alice@example.test','cf','private-field'),
                    ('outside@sub.example.test','cf',''),('work@example.test','outlook','');
                INSERT INTO attempts VALUES ('b','bob@example.test','cf'),('e','old@example.test','cf');
                INSERT INTO addresses(address,username,used_for,remark) VALUES
                    ('used','a','project','keep'),('old','a','deleted:old',''),
                    ('bb','b','',''),('cc','c','',''),('dd','d','',''),
                    ('ee','e','',''),('orphan','missing','','');
            """)
            self.db.executemany("INSERT INTO addresses(address,username) VALUES (?,'a')",
                                [(f"a{i}@duck.com",) for i in range(513)])
        self.c = stack.enter_context(TestClient(web.app, base_url=BASE))
        self.c.auth = ("admin", pw)
        self.c.headers["Origin"] = BASE

    def preview(self, **overrides):
        scope = {**DOMAIN, **overrides}
        r = self.c.post("/api/cleanup/preview", json=scope)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        return d, dict(scope, token=d["token"], confirm=d["confirm"])

    def apply(self, body, status=200):
        r = self.c.post("/api/cleanup/apply", json=body)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_exact_scope_across_pages_and_recovery(self):
        plan, body = self.preview()
        self.assertEqual((plan["parents"], plan["children"], plan["used"]), (2,515,1))
        self.assertFalse(storage.has_cleared(self.db))
        result = self.apply(body)
        self.assertEqual({r["username"] for r in self.c.get("/api/accounts").json()["items"]},
                         {"c", "d", "e"})
        self.assertEqual({r["address"] for r in self.c.get("/api/addresses").json()["items"]},
                         {"cc","dd","ee","orphan","old"})
        self.assertEqual(self.c.post("/api/addresses/a0@duck.com/mark",
                                     json={"used_for":"oops"}).status_code, 409)
        self.assertEqual(self.c.post("/api/addresses/delete",
                                     json={"addresses":["a1@duck.com"]}).json()["deleted"], 0)
        self.assertEqual(self.c.post("/api/addresses/used/meta",json={"note":"oops"}).status_code,404)
        self.assertEqual(self.c.get("/api/cleanup/history").json()["items"][0]["batch"],result["batch"])
        r = self.c.post("/api/cleanup/restore",json={"batch":result["batch"]})
        self.assertEqual(r.json()["restored"], 517)
        self.apply(body,409)  # restoring cannot reactivate the old confirmation
        self.assertEqual(self.c.get("/api/addresses").json()["total"], 520)
        self.assertEqual(self.db.execute("SELECT used_for,remark FROM addresses WHERE address='used'").fetchone(),
                         ("project","keep"))
        self.assertEqual(self.c.get("/api/cleanup/history").json()["items"], [])

    def test_single_owner_and_parent_only(self):
        plan, body = self.preview(username="a", target="children")
        self.assertEqual(plan["confirm"], "Alice@example.test")
        self.assertEqual(plan["children"],514)
        self.apply(body)
        self.assertEqual(self.c.get("/api/accounts").json()["total"],5)
        self.assertEqual(self.c.get("/api/addresses?search=bb").json()["total"],1)
        _, body = self.preview(target="parents")
        self.apply(body)
        self.assertEqual(self.c.get("/api/accounts").json()["total"],3)
        self.assertEqual(self.c.get("/api/addresses?search=bb").json()["total"],1)

    def test_no_wildcard_no_broadening_and_no_replay(self):
        for bad in ["", "%", "*.test", "@example.test"]:
            r=self.c.post("/api/cleanup/preview",json=dict(DOMAIN,domain=bad))
            self.assertEqual(r.status_code,422)
        _, body = self.preview(username="a",target="children")
        self.apply(dict(body,confirm="wrong"),422)
        self.apply(dict(body,username=""),409)
        self.apply(dict(body,target="both"),409)
        self.apply(body)
        self.apply(body,409)

    def test_changed_membership_same_count_and_expiry(self):
        _, body=self.preview()
        with self.db:
            self.db.execute("UPDATE addresses SET address='changed' WHERE address='bb'")
        self.apply(body,409)
        _, body=self.preview()
        with patch("mailbox_cleanup.time.time",return_value=9999999999):
            self.apply(body,409)
        self.assertFalse(storage.has_cleared(self.db))

    def test_permissions_and_minimal_data(self):
        self.assertNotIn("private-field",self.c.get("/api/accounts").text)
        self.assertNotIn("private-field",self.c.get("/api/cleanup/options").text)
        del self.c.headers["Origin"]
        for route in ("preview","apply","restore"):
            self.assertEqual(self.c.post("/api/cleanup/"+route,json=DOMAIN).status_code,403)
        self.c.auth=None
        self.assertEqual(self.c.get("/api/cleanup/history").status_code,401)

    def test_conflicting_sources_and_legacy_without_bindings(self):
        with self.db:
            self.db.execute("INSERT INTO attempts VALUES ('a','alice@example.test','outlook')")
        self.assertEqual(self.preview()[0]["parents"],1)
        with self.db:
            self.db.executescript("DROP TABLE attempts; DROP TABLE bind_mailboxes;")
        self.assertEqual(self.preview(channel="unknown")[0]["parents"],4)
        Path(web.CONFIG_PATH).write_text('{"cf_domains":"example.test"}')
        self.assertEqual(self.preview()[0]["parents"],4)

    def test_failed_batch_rolls_back(self):
        self.apply(self.preview(target="children",username="b")[1])
        with self.db:
            self.db.execute("""CREATE TRIGGER fault BEFORE INSERT ON admin_cleared
                               WHEN NEW.item='used' BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        self.apply(self.preview()[1],500)
        self.assertEqual(self.db.execute("SELECT item FROM admin_cleared").fetchall(),[("bb",)])
