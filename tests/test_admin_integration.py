"""Use the production ASGI app with synthetic, local-only state."""
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

PASSWORD = "offline-test-only-admin-secret-long"
BASE = "http://127.0.0.1:5910"


class AdminIntegration(unittest.TestCase):
    def test_admin_boundary_with_local_asgi_client(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"DDG_ADMIN_PASSWORD": PASSWORD}),
            patch.object(socket.socket, "connect", side_effect=AssertionError("Network disabled")),
        ):
            import duck_webui as web

            db = Path(directory, "test.sqlite")
            cfg = Path(directory, "test.json")
            cfg.write_text('{"proxies":["credential-like-test-value"],"custom_secret":"test-value"}')
            with patch.object(web.admin_storage, "DB_PATH", str(db)), patch.object(web, "CONFIG_PATH", str(cfg)):
                with TestClient(web.app, base_url=BASE) as client:
                    self.assertEqual(client.get("/api/health").status_code, 503)
                    self.assertFalse(db.exists(), "readiness must not create the database")
                    response = client.get("/")
                    self.assertEqual(response.status_code, 401)
                    self.assertIn("Basic", response.headers["WWW-Authenticate"])
                    auth = ("admin", PASSWORD)
                    page = client.get("/", auth=auth)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("DDG 地址管理", page.text)
                    self.assertEqual(page.headers["Cache-Control"], "no-store")
                    config = client.get("/api/config", auth=auth).json()
                    self.assertEqual(config, {"ok": True, "mode": "local_admin", "config_writable": False})
                    self.assertEqual(client.get("/api/addresses", auth=auth).status_code, 503)
                    self.assertFalse(db.exists(), "a list request must never create an empty archive")
                    web.admin_storage.prepare(db, create=True)
                    self.assertEqual(client.get("/api/addresses", auth=auth).json()["items"], [])
                    self.assertEqual(client.get("/api/health").json(), {"ok": True})
                    for path in ("/api/addresses/demo@example.invalid/inbox", "/openapi.json"):
                        self.assertEqual(client.get(path, auth=auth).status_code, 410)
                    denied = client.post("/api/addresses/delete", auth=auth, json={"addresses": []})
                    self.assertEqual(denied.status_code, 403)
                    allowed = client.post("/api/addresses/delete", auth=auth, headers={"Origin": BASE},
                                          json={"addresses": []})
                    self.assertEqual(allowed.status_code, 200)
