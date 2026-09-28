#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""母号转发启用验证：注册后自动验证 DDG 转发是否真正启用。

原理：注册成功(access_token) ≠ 转发启用。用母号产 1 个测试子号，
163 发测试信到子号，45s 内读绑定 outlook 邮箱确认 forwarded 信到达
（到达 → forwarding_enabled=1 可提号；未到 → 保持 0，空壳不烧号）。

用法:
    python3 verify_forwarding.py <username>          # 验证单个母号
    python3 verify_forwarding.py --all               # 验证所有未打标母号
    python3 verify_forwarding.py --all --workers 4   # 并发批量

环境变量: SMTP163_AUTH 必填（163 授权码），SMTP163_FROM 可选(默认 13486580032@163.com)
"""
import os
import re
import sys
import time
import imaplib
import smtplib
import sqlite3
import ssl
import threading
from email.utils import parsedate_to_datetime, parseaddr
import email as _email

sys.path.insert(0, '/root/duck_pool')
import duck_pool

DB = '/root/duck_pool/duck_pool.db'
PROXIES = [f"socks5h://127.0.0.1:{p}" for p in range(1080, 1090)]
KEYWORD = "[ddg-fwd-verify]"
WAIT = 45          # 发信后等转发到达的秒数
TIMEOUT = 60       # 读信超时

SMTP_FROM = os.environ.get("SMTP163_FROM", "13486580032@163.com")
SMTP_AUTH = os.environ.get("SMTP163_AUTH", "").strip()
if not SMTP_AUTH:
    # 面板任务运行时无 env：从 duck_webui.json 读（与 CF/代理配置同源）
    try:
        import json as _json
        _cfg = _json.load(open("/root/duck_pool/duck_webui.json"))
        SMTP_AUTH = str(_cfg.get("smtp163_auth", "") or "").strip()
        SMTP_FROM = str(_cfg.get("smtp163_from") or SMTP_FROM).strip()
    except Exception:
        pass


def _load_account(username: str):
    conn = sqlite3.connect(DB)
    row = conn.execute(
        "SELECT username, email, access_token, fingerprint, forwarding_enabled "
        "FROM accounts WHERE username=?", (username,)).fetchone()
    conn.close()
    return row


def _outlook_creds(bind_email: str) -> tuple:
    """绑定邮箱凭据（+tag 剥离 或 outlook_aliases 正式别名反查基底）。"""
    local = bind_email.split("@")[0]
    base_local = local.split("+")[0]
    base = f"{base_local}@{bind_email.split('@')[-1]}"
    conn = sqlite3.connect(DB)
    if base_local == local:
        r2 = conn.execute(
            "SELECT base_email FROM outlook_aliases WHERE alias_email=?", (bind_email,)).fetchone()
        if r2 and r2[0]:
            base = r2[0]
    row = conn.execute(
        "SELECT client_id, refresh_token FROM outlook_accounts WHERE email=?", (base,)).fetchone()
    conn.close()
    return row


def _outlook_find_keyword(bind_email: str, creds: tuple, keyword: str,
                          after_ts: float, timeout: int = 60) -> bool:
    """IMAP XOAUTH2 读绑定箱 INBOX+Junk，找主题含 keyword 且 Date>=after_ts 的新信。"""
    if not creds:
        return False
    client_id, refresh = creds
    if not client_id or not refresh:
        return False
    deadline = time.time() + timeout
    cached_token, cached_at, cached_refresh = "", 0.0, refresh
    M = None
    while time.time() < deadline:
        try:
            if not cached_token or time.time() - cached_at > 2900:
                data = duck_pool._outlook_refresh_access_token(
                    cached_refresh, client_id, duck_pool.OUTLOOK_IMAP_SCOPE)
                cached_token, cached_at = data["access_token"], time.time()
                rot = data.get("refresh_token") or cached_refresh
                if rot != cached_refresh:
                    cached_refresh = rot
            for host in duck_pool.OUTLOOK_IMAP_SERVERS:
                try:
                    M = imaplib.IMAP4_SSL(host, 993, timeout=25)
                    auth = f"user={bind_email}\x01auth=Bearer {cached_token}\x01\x01"
                    M.authenticate("XOAUTH2", lambda _: auth.encode())
                    break
                except Exception:
                    try:
                        M.logout()
                    except Exception:
                        pass
                    M = None
            if not M:
                time.sleep(5)
                continue
            for folder in ("INBOX", "Junk", "Junk Email", "Spam"):
                try:
                    if M.select(f'"{folder}"', readonly=True)[0] != "OK":
                        continue
                    ids = M.search(None, "ALL")[1][0].split()
                except Exception:
                    continue
                for mid in reversed(ids[-15:]):
                    try:
                        msg = _email.message_from_bytes(
                            M.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (DATE FROM SUBJECT)])")[1][0][1])
                        subj = str(msg.get("Subject", ""))
                        if keyword not in subj:
                            continue
                        try:
                            ts = parsedate_to_datetime(msg.get("Date", "")).timestamp()
                        except Exception:
                            continue
                        if ts >= after_ts - 5:
                            return True
                    except Exception:
                        continue
            M.logout()
            M = None
        except Exception:
            pass
        time.sleep(4)
    return False


def verify_one(username: str, verbose: bool = True) -> dict:
    """验证单个母号转发是否启用。返回 {username, enabled, detail}。"""
    row = _load_account(username)
    if not row:
        return {"username": username, "enabled": False, "detail": "账号不存在"}
    _, bind_email, at, fp, cur_flag = row
    if cur_flag:
        return {"username": username, "enabled": True, "detail": "已打标"}
    if not SMTP_AUTH:
        return {"username": username, "enabled": False, "detail": "缺 SMTP163_AUTH"}
    if not at:
        return {"username": username, "enabled": False, "detail": "无 access_token"}

    # 1) 产测试子号
    http = duck_pool._HTTP(PROXIES[threading.get_ident() % len(PROXIES)], imp=(fp or None))
    code, d = duck_pool.api_generate_address(http, at)
    http.close()
    if code != 201 or not d.get("address"):
        return {"username": username, "enabled": False, "detail": f"产号失败 {code} {str(d)[:80]}"}
    test_addr = d["address"] + "@duck.com"

    # 2) 163 发测试信
    msg_id = time.strftime("%Y%m%d%H%M%S%f")
    subject = f"{KEYWORD} {msg_id}"
    body = (
        f"From: {SMTP_FROM}\r\nTo: {test_addr}\r\nSubject: {subject}\r\n"
        f"Date: {time.strftime('%a, %d %b %Y %H:%M:%S +0800')}\r\n"
        f"Message-ID: <{msg_id}@fwd-verify>\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"DDG forward verify {msg_id}\r\n"
    )
    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.163.com", 465, timeout=20, context=ctx) as M:
            M.login(SMTP_FROM, SMTP_AUTH)
            M.sendmail(SMTP_FROM, [test_addr], body.encode("utf-8"))
    except Exception as e:
        return {"username": username, "enabled": False, "detail": f"发信失败 {type(e).__name__}: {e}"}

    # 3) 等转发 + 读绑定箱
    sent_ts = time.time()
    time.sleep(WAIT)
    creds = _outlook_creds(bind_email)
    ok = _outlook_find_keyword(bind_email, creds, KEYWORD, sent_ts, timeout=TIMEOUT - WAIT)

    # 4) 打标
    conn = sqlite3.connect(DB)
    if ok:
        conn.execute("UPDATE accounts SET forwarding_enabled=1 WHERE username=?", (username,))
    conn.commit()
    conn.close()
    # 测试子号标记（防重复测试/防误提）
    conn = sqlite3.connect(DB)
    conn.execute(
        "UPDATE addresses SET used_for='verify-fwd', remark=? WHERE address=? AND (used_for IS NULL OR used_for='')",
        (username, test_addr))
    conn.commit()
    conn.close()
    detail = "✅ 转发已启用（测试信到达绑定箱）" if ok else "❌ 未启用（45s 内绑定箱无转发信）"
    if verbose:
        print(f"[{username}] {test_addr} -> {detail}")
    return {"username": username, "enabled": ok, "detail": detail, "test_addr": test_addr}


def main():
    args = sys.argv[1:]
    if "--all" in args:
        conn = sqlite3.connect(DB)
        rows = conn.execute(
            "SELECT username FROM accounts WHERE COALESCE(forwarding_enabled,0)=0 "
            "AND access_token IS NOT NULL AND access_token!=''").fetchall()
        conn.close()
        targets = [r[0] for r in rows]
        workers = 1
        if "--workers" in args:
            i = args.index("--workers")
            workers = int(args[i + 1])
        print(f"待验证母号: {len(targets)} 个 (workers={workers})")
        pool = list(targets)
        results = []
        lock = threading.Lock()

        def _work():
            while True:
                with lock:
                    if not pool:
                        return
                    u = pool.pop(0)
                results.append(verify_one(u))

        ths = [threading.Thread(target=_work) for _ in range(workers)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        ok_n = sum(1 for r in results if r["enabled"])
        print(f"\n完成: 启用 {ok_n}/{len(results)} | 未启用 {len(results) - ok_n}")
    else:
        for u in args:
            verify_one(u)


if __name__ == "__main__":
    main()
