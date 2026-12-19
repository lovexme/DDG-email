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

环境变量: SMTP163_AUTH 必填（163 授权码），SMTP163_FROM 可选(默认 your-163-account@163.com，需替换为实际发信账号)
"""
import os
import re
import sys
import time
import json
import imaplib
import smtplib
import sqlite3
import ssl
import threading
from datetime import datetime
from email.utils import parsedate_to_datetime, parseaddr
import email as _email

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import duck_pool

DB = os.environ.get("DUCK_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_pool.db"))
# DDG 需走低风险出口；数据中心 IP 会被 DDG 限号
PROXIES = [x.strip() for x in os.environ.get("DUCK_PROXIES", "socks5h://127.0.0.1:1081").split(",") if x.strip()]
KEYWORD = "[ddg-fwd-verify]"
WAIT = 120         # 发信后等转发到达的秒数（163 投递延迟实测约 2 分钟 + DDG 转发）
TIMEOUT = 240      # 读信超时（总预算：等待 + 轮询）

SMTP_FROM = os.environ.get("SMTP163_FROM", "sender@example.com")
SMTP_AUTH = os.environ.get("SMTP163_AUTH", "").strip()


def _load_smtp_config():
    """面板任务运行时无 env：从 duck_webui.json 读（与 CF/代理配置同源）。"""
    global SMTP_FROM, SMTP_AUTH
    env_auth = os.environ.get("SMTP163_AUTH", "").strip()
    env_from = os.environ.get("SMTP163_FROM", "").strip()
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_webui.json")) as f:
            cfg = json.load(f)
        SMTP_AUTH = env_auth or str(cfg.get("smtp163_auth", "") or "").strip()
        SMTP_FROM = env_from or str(cfg.get("smtp163_from") or "sender@example.com").strip()
    except (OSError, json.JSONDecodeError) as e:
        SMTP_AUTH = env_auth
        SMTP_FROM = env_from or "sender@example.com"
        print(f"读取 SMTP 配置失败: {type(e).__name__}: {e}", file=sys.stderr)


_load_smtp_config()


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
    r2 = conn.execute(
        "SELECT base_email FROM outlook_aliases WHERE alias_email=?", (bind_email,)).fetchone()
    if r2 and r2[0]:
        base = r2[0]
    row = conn.execute(
        "SELECT client_id, refresh_token FROM outlook_accounts WHERE email=?", (base,)).fetchone()
    conn.close()
    return row


def _outlook_find_keyword(bind_email: str, creds: tuple, keyword: str,
                          after_ts: float, timeout: int = 120):
    """Graph 优先读绑定箱（inbox+junkemail，hotmail consumer 的 IMAP XOAUTH2 会被拒），失败回退 IMAP。"""
    if not creds:
        return None
    client_id, refresh = creds
    if not client_id or not refresh:
        return None
    deadline = time.time() + timeout
    had_error = False
    # 1) Graph 通道（实测 hotmail consumer 可用，能扫 junkemail）
    # 2026-10-09（组2 模型验证）：Graph 段错误不污染三态判定（graph_failed 只控制
    # 是否提前回退 IMAP）；只有 IMAP 最终通道错误才返回 None（未知），
    # 否则 IMAP 正常读完无结果 = 确定性「未启用」
    try:
        import urllib.request, urllib.parse
        gdata = duck_pool._outlook_refresh_access_token(refresh, client_id, duck_pool.OUTLOOK_GRAPH_SCOPE)
        gat = gdata.get("access_token") if isinstance(gdata, dict) else None
        rot = gdata.get("refresh_token") if isinstance(gdata, dict) else None
        if rot and rot != refresh:
            conn = sqlite3.connect(DB)
            try:
                conn.execute("UPDATE outlook_accounts SET refresh_token=? WHERE refresh_token=?", (rot, refresh))
                conn.commit()
            finally:
                conn.close()
            refresh = rot
        while gat and time.time() < deadline:
            graph_failed = False
            for folder in ("inbox", "junkemail"):
                try:
                    params = urllib.parse.urlencode({
                        "$top": "15", "$orderby": "receivedDateTime DESC",
                        "$select": "id,subject,from,receivedDateTime"})
                    req = urllib.request.Request(
                        f"https://graph.microsoft.com/v1.0/me/mailFolders/{folder}/messages?{params}",
                        headers={"Authorization": f"Bearer {gat}"})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        msgs = json.loads(r.read().decode()).get("value") or []
                    for m in msgs:
                        subj = str(m.get("subject") or "")
                        if keyword not in subj:
                            continue
                        try:
                            ts = datetime.fromisoformat(
                                (m.get("receivedDateTime") or "").replace("Z", "+00:00")).timestamp()
                        except Exception:
                            continue
                        if ts >= after_ts - 5:
                            return True
                except Exception:
                    graph_failed = True
                    continue
            if graph_failed:
                break
            time.sleep(5)
    except Exception:
        pass
    # 2) IMAP 回退（原逻辑）
    cached_token, cached_at, cached_refresh = "", 0.0, refresh
    while time.time() < deadline:
        M = None
        try:
            if not cached_token or time.time() - cached_at > 2900:
                data = duck_pool._outlook_refresh_access_token(
                    cached_refresh, client_id, duck_pool.OUTLOOK_IMAP_SCOPE)
                cached_token, cached_at = data["access_token"], time.time()
                rot = data.get("refresh_token") or cached_refresh
                if rot != cached_refresh:
                    conn = sqlite3.connect(DB)
                    try:
                        conn.execute("UPDATE outlook_accounts SET refresh_token=? WHERE refresh_token=?", (rot, cached_refresh))
                        conn.commit()
                    finally:
                        conn.close()
                    cached_refresh = rot
            for host in duck_pool.OUTLOOK_IMAP_SERVERS:
                try:
                    M = imaplib.IMAP4_SSL(host, 993, timeout=25)
                    auth = f"user={bind_email}\x01auth=Bearer {cached_token}\x01\x01"
                    M.authenticate("XOAUTH2", lambda _: auth.encode())
                    break
                except Exception:
                    had_error = True
                    if M:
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
                    had_error = True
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
                        had_error = True
                        continue
        except Exception:
            had_error = True
        finally:
            if M:
                try:
                    M.logout()
                except Exception:
                    pass
        time.sleep(4)
    return None if had_error else False


def verify_one(username: str, verbose: bool = True) -> dict:
    """验证单个母号转发是否启用。返回 {username, enabled, detail}。"""
    _load_smtp_config()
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
    if not PROXIES:
        return {"username": username, "enabled": False, "detail": "无 DUCK_PROXIES"}
    creds = _outlook_creds(bind_email)
    if not creds or not creds[0] or not creds[1]:
        return {"username": username, "enabled": False, "detail": "无绑定邮箱凭据"}

    # 1) 产测试子号
    http = duck_pool._HTTP(PROXIES[threading.get_ident() % len(PROXIES)], imp=(fp or None))
    try:
        code, d = duck_pool.api_generate_address(http, at)
    finally:
        http.close()
    if code != 201 or not isinstance(d, dict) or not d.get("address"):
        return {"username": username, "enabled": False, "detail": f"产号失败 {code} {str(d)[:80]}"}
    test_addr = d["address"] + "@duck.com"
    conn = sqlite3.connect(DB, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        cur = conn.execute(
            "UPDATE addresses SET used_for='verify-fwd', remark=? "
            "WHERE (address=? OR address=?) AND (used_for IS NULL OR used_for='')",
            (username, test_addr, d["address"]))
        conn.commit()
        if not cur.rowcount:
            return {"username": username, "enabled": False, "detail": "测试子号打标失败", "test_addr": test_addr}
    finally:
        conn.close()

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
    ok = _outlook_find_keyword(bind_email, creds, subject, sent_ts, timeout=TIMEOUT - WAIT)

    # 4) 打标
    if ok:
        conn = sqlite3.connect(DB, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("UPDATE accounts SET forwarding_enabled=1 WHERE username=?", (username,))
            conn.commit()
        finally:
            conn.close()
    if ok is True:
        detail = "✅ 转发已启用（测试信到达绑定箱）"
    elif ok is False:
        detail = "❌ 未启用（绑定箱无转发信）"
    else:
        detail = "⚠️ 未知（绑定箱读取失败）"
    if verbose:
        print(f"[{username}] {test_addr} -> {detail}")
    return {"username": username, "enabled": ok is True, "detail": detail, "test_addr": test_addr}


def main():
    args = sys.argv[1:]
    if "--all" in args:
        conn = sqlite3.connect(DB, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        # 2026-10-09（组2 模型验证）：回收超时 1h 的旧 verifying claim（进程崩溃残留，
        # 否则该母号被永久跳过）；claim 尾部是 time_ns，据此判龄
        try:
            for u, st in conn.execute(
                    "SELECT username, status FROM accounts WHERE status LIKE 'verifying:%'").fetchall():
                try:
                    ns = int(st.rsplit(':', 1)[1])
                    if time.time() - ns / 1e9 > 3600:
                        conn.execute("UPDATE accounts SET status='' WHERE username=? AND status=?", (u, st))
                except (ValueError, IndexError):
                    continue
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f"[--all] 回收旧 claim 失败: {e}", file=sys.stderr)
        # 原子抢占：以本次运行专属状态标记领取，避免并发任务互相取到对方的 verifying 账号。
        claim = f"verifying:{os.getpid()}:{time.time_ns()}"
        try:
            conn.execute(
                "UPDATE accounts SET status=? "
                "WHERE COALESCE(forwarding_enabled,0)=0 "
                "AND access_token IS NOT NULL AND access_token!='' "
                "AND COALESCE(status,'') NOT LIKE 'verifying%' "
                "AND COALESCE(status,'') NOT IN ('deleted','bind_lost')", (claim,))
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f"[--all] claim 失败: {e}", file=sys.stderr)
        rows = conn.execute(
            "SELECT username FROM accounts WHERE status=?", (claim,)).fetchall()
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

        def _restore(u):
            c2 = None
            try:
                c2 = sqlite3.connect(DB)
                c2.execute("UPDATE accounts SET status='' WHERE username=? AND status=?", (u, claim))
                c2.commit()
            except Exception:
                pass
            finally:
                if c2:
                    c2.close()

        def _work():
            while True:
                with lock:
                    if not pool:
                        return
                    u = pool.pop(0)
                try:
                    r = verify_one(u)
                except Exception as e:
                    r = {"username": u, "enabled": False, "detail": f"验证异常 {type(e).__name__}: {e}"}
                finally:
                    _restore(u)
                with lock:
                    results.append(r)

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
