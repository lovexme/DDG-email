#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读取恢复邮箱收件箱，提取微软验证码。

恢复邮箱地址统一配置在本目录 config.py 的 RECOVERY_EMAIL
（单一配置源，勿在本文件硬编码）。
"""
import json
import re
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
    print("codes: []")
    sys.exit(0)

try:
    data = duck_pool._outlook_refresh_access_token(row[2], row[1], duck_pool.OUTLOOK_GRAPH_SCOPE)
    at = data["access_token"]
except Exception as e:
    print(f"codes: []  # token err {e}")
    sys.exit(0)

params = urllib.parse.urlencode({
    "$top": "8", "$orderby": "receivedDateTime DESC",
    "$select": "subject,from,receivedDateTime,body,bodyPreview",
})
req = urllib.request.Request(
    f"https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?{params}",
    headers={"Authorization": f"Bearer {at}"},
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        msgs = json.loads(resp.read().decode()).get("value") or []
except Exception:
    print("codes: []")
    sys.exit(0)

for m in msgs:
    frm = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "")
    subj = m.get("subject", "")
    rdt = m.get("receivedDateTime", "")
    # 只接受最近 8 分钟内的验证码邮件（旧码会过期）
    from datetime import datetime, timezone, timedelta
    try:
        ts = datetime.fromisoformat(rdt.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        if (now - ts) > timedelta(minutes=8):
            continue
    except Exception:
        continue
    # 支持基线时间过滤：只读 since_ts（ISO）之后的邮件，避免读到上一个账号的残留码
    since_ts = None
    if len(sys.argv) > 2 and sys.argv[2]:
        try:
            since_ts = datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
        except Exception:
            since_ts = None
    if since_ts is not None:
        try:
            ts2 = datetime.fromisoformat(rdt.replace("Z", "+00:00"))
            if ts2 <= since_ts:
                continue
        except Exception:
            pass
    if "accountprotection.microsoft.com" in frm:
        body = (m.get("body") or {}).get("content", "")
        text = re.sub(r"<[^>]+>", " ", body)
        codes = re.findall(r"\b\d{5,8}\b", text)
        # 第一个 5-8 位数字就是 security code
        if codes:
            print(f"codes: [{codes[0]}]")
            sys.exit(0)
print("codes: []")
