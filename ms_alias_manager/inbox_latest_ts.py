#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查恢复邮箱收件箱最新邮件时间（ISO UTC），作为发码基线。

恢复邮箱地址统一配置在本目录 config.py 的 RECOVERY_EMAIL
（单一配置源，勿在本文件硬编码）。
"""
import json
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
sys.path.insert(0, REPO_ROOT)
import duck_pool

sys.path.insert(0, HERE)
from config import RECOVERY_EMAIL

EMAIL = (sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else RECOVERY_EMAIL).lower()

conn = duck_pool._db()
row = conn.execute(
    "SELECT password, client_id, refresh_token FROM outlook_accounts WHERE email=?", (EMAIL,)
).fetchone()
conn.close()
if not row:
    print("")
    sys.exit(0)

try:
    data = duck_pool._outlook_refresh_access_token(row[2], row[1], duck_pool.OUTLOOK_GRAPH_SCOPE)
    at = data["access_token"]
except Exception:
    print("")
    sys.exit(0)

params = urllib.parse.urlencode({
    "$top": "1", "$orderby": "receivedDateTime DESC",
    "$select": "receivedDateTime",
})
req = urllib.request.Request(
    f"https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?{params}",
    headers={"Authorization": f"Bearer {at}"},
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        msgs = json.loads(resp.read().decode()).get("value") or []
    print(msgs[0].get("receivedDateTime", "") if msgs else "")
except Exception:
    print("")
