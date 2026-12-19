#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量 +别名(outlook) 注册 DDG 母号：
对 outlook_accounts 中 status='done' 的每个基底号，用 base+tagN@outlook.com 绑定再注册 1 个母号。

原理（已实测 2026-09-13）：
- Outlook 支持 +别名收信：base+tag@outlook.com 的信进 base@outlook.com 收件箱
- DDG 接受 +别名作为绑定邮箱（dry_run valid + 完整注册成功 2 例）
- 同基底号连续多 tag 会被 signup_quota_reached_daily 拦（DDG 按基底限流），
  但不同基底号互不影响 → 每个 done 号各跑 1 个 +tag 母号

用法: python3 plus_register_batch.py [--limit N] [--proxy socks5h://127.0.0.1:1099]
日志: plus_register_batch.log（同目录）
"""
import sys, os, time, json, random, string, sqlite3, logging, argparse, re, threading
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import urllib.parse
import urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/root/ms_alias_manager")   # flock_utils 跨进程锁
import flock_utils
import duck_pool
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plus_register_batch.log")
logging.basicConfig(filename=LOG_FILE, level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
duck_pool.setup_logging(logging.INFO)
# duck_pool.setup_logging() 已加 stdout handler，勿重复 addHandler（否则每条日志打两遍）
logger = logging.getLogger("plus_batch")

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_pool.db")


def _reserve_alias_pending(base: str, prefix: str) -> tuple[bool, str]:
    """Reserve an alias before Microsoft creation under the same quota transaction."""
    alias = f"{prefix}@outlook.com"
    now = datetime.now()   # 与 duck_webui/_db 全库本地时间一致（勿用 UTC——避免配额统计时区分裂）
    created_at = now.strftime("%Y-%m-%d %H:%M:%S")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    conn = duck_pool._db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        total = conn.execute("SELECT COUNT(*) FROM outlook_aliases WHERE base_email=?", (base,)).fetchone()[0]
        weekly = conn.execute("SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? "
                              "AND created_at>=?", (base, week_ago)).fetchone()[0]
        if total >= 10:
            conn.rollback()
            return False, "累计别名额度已满(10/10)"
        if weekly >= 2:
            conn.rollback()
            return False, "7天滚动别名额度已满(2/2)"
        cur = conn.execute("INSERT OR IGNORE INTO outlook_aliases(base_email,alias_email,status,created_at) "
                           "VALUES(?,?, 'pending', ?)", (base, alias, created_at))
        if cur.rowcount != 1:
            conn.rollback()
            return False, "别名预留冲突，未创建"
        conn.commit()
        return True, alias
    except Exception:
        try: conn.rollback()
        except Exception: pass
        raise
    finally:
        conn.close()


def _set_alias_creation_state(base: str, alias: str, state: str) -> None:
    conn = duck_pool._db()
    try:
        conn.execute("UPDATE outlook_aliases SET status=? WHERE base_email=? AND alias_email=? AND status='pending'",
                     (state, base, alias))
        conn.commit()
    finally:
        conn.close()


def _snapshot_inbox(M):
    """当前收件箱所有 UID 集合（用于只处理新邮件）。"""
    try:
        typ, data = M.select("INBOX", readonly=True)
        if typ != "OK":
            return None
        typ, data = M.search(None, "ALL")
        return set(data[0].split()) if data and data[0] else set()
    except Exception:
        return None


# DDG 确认信链接格式（2026-09-15 实测变体，兼容新旧）：
#   旧: verify?otp=xxx&user=xxx
#   新: https://duckduckgo.com/email/login?otp=xxx&amp;user=xxx  (HTML 实体 &amp;)
_OTP_USER_RE = re.compile(
    r"(?:verify\?|/email/login\?)otp=([a-z0-9-]+)&(?:amp;)?user=([a-z0-9]+)", re.I)


def _find_otp_user(text: str):
    """在邮件正文中找 (otp, user)。先解 HTML 实体（&amp; → &），再匹配新旧格式。"""
    import html as _html
    cleaned = _html.unescape(text)
    m = _OTP_USER_RE.search(cleaned)
    if m:
        return m.group(1), m.group(2)
    # 兼容最旧格式 verify?otp=xxx（无 &user= 参数）
    m2 = re.search(r"(?:verify\?|/email/login\?)otp=([a-z0-9-]+)", cleaned, re.I)
    if m2:
        return m2.group(1), ""
    return None


def wait_plus_otp(base_email, password, client_id, refresh_token,
                  expect_user, timeout=300, issued_after=None):
    """轮询 base 收件箱，等 DDG 确认信：只处理新 UID + 精确匹配 user 参数。

    Graph API 优先（IMAP 未启用的号走 Graph），IMAP XOAUTH2/密码兜底。
    返回 (otp, uid)。超时抛 TimeoutError。

    并发防护：同一 base 收信必须跨进程串行（多个线程同时轮询同一收件箱会抢同一封 OTP）。
    使用 /tmp/ms_wait_otp_<base>.lock 文件锁（fcntl flock），持锁整个轮询周期。
    """
    import urllib.request as _ur
    # ── base 级收信锁：同 base 串行，避免多线程抢同一封 OTP ──
    _base_key = (base_email or "unknown").split("@")[0].lower()[:40]
    import hashlib as _hl
    _lock_path = f"/tmp/ms_wait_otp_{_hl.md5(_base_key.encode()).hexdigest()[:16]}.lock"
    _lk = flock_utils.acquire_flock(_lock_path, timeout=timeout)
    if not _lk:
        raise TimeoutError(f"等待 base 收信锁超时: {base_email}")
    try:
        return _wait_plus_otp_locked(base_email, password, client_id, refresh_token,
                                     expect_user, timeout, issued_after)
    finally:
        flock_utils.release_flock(_lk)


def _wait_plus_otp_locked(base_email, password, client_id, refresh_token,
                          expect_user, timeout=300, issued_after=None):
    """wait_plus_otp 的核心（持锁后执行），保持原逻辑。"""
    import urllib.request as _ur
    deadline = time.time() + timeout
    # 注册请求发起前的边界：旧确认信即使 user 恰好相同，也不能用于本次验证。
    started_at = issued_after if issued_after is not None else time.time()

    # ── Graph 通道（不需要 IMAP 服务开启）
    graph_seen = set()
    g_ok = False
    try:
        data = duck_pool._outlook_refresh_access_token(
            refresh_token, client_id, duck_pool.OUTLOOK_GRAPH_SCOPE)
        g_at = data["access_token"]
        g_refresh = data.get("refresh_token", refresh_token)
        if g_refresh != refresh_token:
            duck_pool._outlook_persist_refresh_token(base_email, refresh_token, g_refresh)
        g_refreshed = False
        # 先探一次：无权限立即放弃 Graph 转 IMAP（不空转 300s）
        try:
            probe = _ur.Request(
                "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$top=1",
                headers={"Authorization": f"Bearer {g_at}"})
            with _ur.urlopen(probe, timeout=12) as rp:
                if rp.status == 200:
                    g_ok = True
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403):
                logger.info(f"[{base_email}] Graph 无权限 HTTP {e.code}，直接转 IMAP")
            else:
                g_ok = True
        except Exception:
            g_ok = True   # 网络抖动仍尝试，失败自然降级
        while g_ok and time.time() < deadline:
            for folder in ("inbox", "junkemail"):
                try:
                    params = urllib.parse.urlencode({
                        "$top": "20", "$orderby": "receivedDateTime DESC",
                        "$select": "id,from,body,bodyPreview,subject,receivedDateTime",
                    })
                    req = _ur.Request(
                        f"https://graph.microsoft.com/v1.0/me/mailFolders/{folder}/messages?{params}",
                        headers={"Authorization": f"Bearer {g_at}"})
                    with _ur.urlopen(req, timeout=15) as resp:
                        d = json.loads(resp.read().decode())
                    for msg in d.get("value") or []:
                        mid = msg.get("id", "")
                        if not mid or mid in graph_seen:
                            continue
                        graph_seen.add(mid)
                        received = msg.get("receivedDateTime", "")
                        try:
                            msg_ts = datetime.fromisoformat(
                                received.replace("Z", "+00:00")).timestamp()
                        except Exception:
                            msg_ts = 0
                        if msg_ts and msg_ts < started_at - 5:
                            continue
                        body = (msg.get("body") or {}).get("content", "") or msg.get("bodyPreview", "") or ""
                        found = _find_otp_user(body)
                        if not found:
                            continue
                        otp, usr = found
                        if not usr or usr.lower() != expect_user.lower():
                            logger.info(f"[{base_email}] Graph 跳过他人OTP user={usr}")
                            continue
                        logger.info(f"[{base_email}] Graph OTP✅ user={usr}")
                        return otp, mid
                except urllib.error.HTTPError as e:
                    if e.code == 401 and not g_refreshed:
                        try:
                            data = duck_pool._outlook_refresh_access_token(
                                g_refresh, client_id, duck_pool.OUTLOOK_GRAPH_SCOPE)
                            g_at = data["access_token"]
                            if data.get("refresh_token"):
                                old_refresh = g_refresh
                                g_refresh = data["refresh_token"]
                                if g_refresh != old_refresh:
                                    duck_pool._outlook_persist_refresh_token(base_email, old_refresh, g_refresh)
                            g_refreshed = True
                            continue
                        except Exception as refresh_err:
                            logger.info(f"[{base_email}] Graph 401 且刷新失败({type(refresh_err).__name__})，转 IMAP")
                            g_ok = False
                            break
                    elif e.code in (400, 401, 403):
                        logger.info(f"[{base_email}] Graph 无权限 HTTP {e.code}，转 IMAP")
                        g_ok = False
                        break
                except Exception:
                    pass
            if g_ok:
                time.sleep(4)
    except Exception as e:
        logger.info(f"[{base_email}] Graph 通道不可用: {type(e).__name__} {str(e)[:100]}，转 IMAP")

    # ── IMAP 通道（XOAUTH2 优先 + 密码兜底） ──
    import imaplib
    import email as _email
    cached_token, cached_refresh, cached_at = "", g_refresh, 0.0
    use_xoauth2 = bool(client_id and refresh_token)
    # 密码是占位符（x 或空/超短）时不要尝试密码登录：占位密码必失败，白等 300s
    use_password = bool(password) and len(password) > 1
    if password and len(password) <= 1:
        logger.info(f"[{base_email}] 密码为占位符(长度{len(password)})，跳过密码兜底（仅 Graph/XOAUTH2）")
    # Graph 已挂 + 无 XOAUTH2 + 无真实密码 → 无任何收信通道，直接失败不空等
    if not use_xoauth2 and not use_password:
        raise TimeoutError(
            f"确认信超时 {timeout}s: {base_email} expect_user={expect_user} "
            f"(Graph 不可用且无可用 IMAP 凭据)")
    seen = set()
    poll = 3.0
    fail_count = 0
    while time.time() < deadline:
        M = None
        try:
            if use_xoauth2 and (not cached_token or time.time() - cached_at > 2900):
                try:
                    data = duck_pool._outlook_refresh_access_token(
                        cached_refresh, client_id, duck_pool.OUTLOOK_IMAP_SCOPE)
                    cached_token = data["access_token"]
                    cached_at = time.time()
                    if data.get("refresh_token"):
                        old_refresh = cached_refresh
                        cached_refresh = data["refresh_token"]
                        if cached_refresh != old_refresh:
                            duck_pool._outlook_persist_refresh_token(base_email, old_refresh, cached_refresh)
                except Exception as e:
                    logger.warning(f"[{base_email}] xoauth2 token 失败: {e}，转密码")
                    use_xoauth2 = False
            for host in duck_pool.OUTLOOK_IMAP_SERVERS:
                if M:
                    break
                if use_xoauth2 and cached_token:
                    try:
                        M = imaplib.IMAP4_SSL(host, 993, timeout=30)
                        auth_str = (f"user={base_email}\x01auth=Bearer {cached_token}\x01\x01")
                        M.authenticate("XOAUTH2", lambda x: auth_str.encode())
                    except Exception:
                        try: M.logout()
                        except Exception: pass
                        M = None
                if not M and use_password:
                    try:
                        M = imaplib.IMAP4_SSL(host, 993, timeout=30)
                        M.login(base_email, password)
                    except Exception:
                        try: M.logout()
                        except Exception: pass
                        M = None
            if not M:
                # XOAUTH2/密码都连不上：真实密码号可能是瞬时抖动，重试；
                # 占位密码号 XOAUTH2 认证失败是稳定失败（实测 AUTH FAIL），
                # 连续 2 轮（约 6-10s）仍连不上就快速放弃，不空等 300s
                if not use_password:
                    fail_count += 1
                    if fail_count >= 2:
                        raise TimeoutError(
                            f"确认信超时 {timeout}s: {base_email} expect_user={expect_user} "
                            f"(IMAP 无真实密码兜底且 XOAUTH2 连续认证失败)")
                logger.warning(f"[{base_email}] IMAP 连不上，等待重试")
                time.sleep(poll)
                poll = min(15, poll * 1.3)
                continue
            # 扫 INBOX/Junk 新 UID
            for folder in ("INBOX", "Junk", "Junk Email", "Spam"):
                try:
                    sel = f'"{folder}"' if " " in folder else folder
                    typ, _ = M.select(sel, readonly=True)
                    if typ != "OK":
                        continue
                    typ, data = M.uid("SEARCH", None, "ALL")
                    ids = data[0].split() if data and data[0] else []
                except Exception:
                    continue
                for uid in reversed(ids[-15:]):
                    key = (folder, uid)
                    if key in seen:
                        continue
                    try:
                        typ, raw = M.uid("FETCH", uid, "(BODY.PEEK[])")
                        msg = _email.message_from_bytes(raw[0][1])
                        raw_str = raw[0][1].decode("utf-8", "ignore")
                    except Exception:
                        continue
                    seen.add(key)
                    try:
                        msg_ts = parsedate_to_datetime(msg.get("Date", "")).timestamp()
                    except Exception:
                        msg_ts = 0
                    if msg_ts and msg_ts < started_at - 5:
                        continue
                    # DDG 确认信是 quoted-printable 编码（=3D 表示 =，=\n 是软换行）
                    # 必须 QP 解码后才能匹配 verify?otp=...&user=...
                    decoded = duck_pool._decode_mail_raw(raw_str)
                    found = _find_otp_user(decoded)
                    if not found:
                        continue
                    otp, usr = found
                    if not usr or usr.lower() != expect_user.lower():
                        logger.info(f"[{base_email}] 跳过他人OTP user={usr}")
                        continue
                    try: M.logout()
                    except Exception: pass
                    return otp, uid
            try: M.logout()
            except Exception: pass
        except Exception as e:
            logger.warning(f"[{base_email}] poll err: {e}")
            if M:
                try: M.logout()
                except Exception: pass
        time.sleep(poll)
        poll = min(15, poll * 1.3)
    raise TimeoutError(f"确认信超时 {timeout}s: {base_email} expect_user={expect_user}")


def register_one_plus(base, tag, proxy):
    """用 base+tag@outlook.com 注册 1 个 DDG 母号。返回 (ok, detail)。"""
    conn = sqlite3.connect(DB, timeout=30)
    row = conn.execute("SELECT password, client_id, refresh_token FROM outlook_accounts WHERE email=?", (base,)).fetchone()
    conn.close()
    if not row:
        return False, "基底号不在池"
    password, client_id, refresh = row[0] or "", row[1] or "", row[2] or ""
    plus_email = f"{base.split('@')[0]}+{tag}@{base.split('@')[1]}"

    http = duck_pool._HTTP(proxy)
    user = duck_pool.gen_username()
    # dry_run 网络层错误（1099 动态代理偶发断连）→ 重建 session 重试最多 3 次
    # 另外 signup 撞 IP 配额（quota_reached_daily）→ 换新 IP 整体重来（动态代理每次连接换 IP）
    last_err = ""
    for _ip_try in range(4):
        try:
            # ── dry_run ──
            code, d = 0, {}
            for _attempt in range(3):
                code, d = duck_pool.api_dry_run(http, user, plus_email)
                if code == 0 and _attempt < 2:   # 网络层错误，换连接重试
                    logger.warning(f"[{base}] dry_run 网络错误(code=0)，重建连接重试 {_attempt+1}/3")
                    time.sleep(3)
                    try:
                        http.close()
                    except Exception:
                        pass
                    http = duck_pool._HTTP(proxy)
                    continue
                break
            if "quota" in str(d.get("error", "")).lower() and code == 400:
                last_err = f"dry_run quota {code}: {str(d)[:100]}"
                try: http.close()
                except Exception: pass
                http = duck_pool._HTTP(proxy)
                time.sleep(4)
                continue   # 换 IP 整体重来
            if code != 200 or d.get("status") != "valid":
                last_err = f"dry_run {code}: {str(d)[:120]}"
                break

            time.sleep(3)
            # ── signup（含 captcha） ──
            signup_issued_at = time.time()
            code, d = duck_pool.api_signup(http, user, plus_email)
            ok = False
            if "quota" in str(d.get("error", "")).lower() and code == 400:
                last_err = f"signup quota {code}: {str(d)[:100]}"
                try: http.close()
                except Exception: pass
                http = duck_pool._HTTP(proxy)
                time.sleep(4)
                continue   # 换 IP 整体重来
            if code == 200 and d.get("status") == "created":
                ok = True
            elif code == 401 and d.get("error") == "rc":
                cp = d.get("c", {}).get("cp", "")
                ar = int(d.get("c", {}).get("ar") or 3)
                captcha_quota = False
                for attempt in range(min(ar + 1, 4)):
                    ca = duck_pool.solve_captcha(http, cp)
                    if not ca:
                        raise RuntimeError("验证码识别为空")
                    signup_issued_at = time.time()
                    code, d = duck_pool.api_signup(http, user, plus_email, ca=ca, cp=cp)
                    if "quota" in str(d.get("error", "")).lower() and code == 400:
                        last_err = f"signup captcha quota {code}: {str(d)[:100]}"
                        captcha_quota = True
                        try: http.close()
                        except Exception: pass
                        http = duck_pool._HTTP(proxy)
                        time.sleep(4)
                        break   # 换 IP 整体重来
                    if code == 200 and d.get("status") == "created":
                        ok = True
                        break
                    if code == 401 and (d.get("error") in ("icr",) or "cp" in (d.get("c") or {})):
                        new_cp = d.get("c", {}).get("cp", "")
                        new_ar = d.get("c", {}).get("ar")
                        if new_cp:
                            cp = new_cp
                        if new_ar is not None and int(new_ar) <= 0:
                            raise RuntimeError(f"挑战次数耗尽 ar={new_ar}")
                        continue
                    raise RuntimeError(f"挑战提交失败 {code}: {str(d)[:120]}")
                if captcha_quota:
                    continue   # 换 IP 重试
                if not ok:
                    raise RuntimeError("挑战失败(重试耗尽)")
            else:
                last_err = f"signup {code}: {str(d)[:120]}"
                break
            if not ok:
                last_err = "signup 未成功"
                break

            # ── 等确认信（精确 user 匹配） ──
            # DDG 确认信延迟 3-4 分钟（skill 既有结论），超时必须 >= 300s，不可缩短
            otp, _ = wait_plus_otp(base, password, client_id, refresh, user, timeout=300, issued_after=signup_issued_at)
            code, d = duck_pool.api_verify(http, user, otp)
            if code != 200 or not d.get("token"):
                last_err = f"verify {code}: {str(d)[:120]}"
                break
            token = d["token"]
            code, d = duck_pool.api_dashboard(http, token)
            if code != 200:
                last_err = f"dashboard {code}: {str(d)[:120]}"
                break
            at = d.get("user", {}).get("access_token", "")
            if not at:
                last_err = f"access_token 空: {str(d)[:120]}"
                break
            duck_pool.bind_mailbox_upsert(plus_email, "outlook", password)
            # 2026-09-27b：母号指纹绑定——保存实际注册会话指纹（http 可能被重建，取当前实例）
            _reg_fp = getattr(http, "_imp", "") if getattr(http, "_cc", None) is not None else ""
            duck_pool.db_add_account(user, plus_email, at, _reg_fp)
            duck_pool.attempt_record(user, plus_email, "done", proxy, "outlook")
            try: http.close()
            except Exception: pass
            return True, f"{user}@duck.com 绑定 {plus_email}"
        except TimeoutError:
            # 确认信超时：DDG 已创建账号但邮件未到，保留 user 待恢复，避免丢失账号。
            last_err = "mail_timeout"
            duck_pool.attempt_record(user, plus_email, "wait_mail", proxy, "outlook")
            try: http.close()
            except Exception: pass
            return False, f"mail_timeout(user={user} 保留待恢复)"
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:200]}"
            try: http.close()
            except Exception: pass
            http = duck_pool._HTTP(proxy)
            user = duck_pool.gen_username()
            time.sleep(4)
            continue
    return False, last_err


def register_one_alias(base, proxy, alias_email=None, wait_s=300):
    """用微软「正式别名」注册 1 个 DDG 母号（绕过 +tag 溯源限流）。

    与 register_one_plus 的区别：
    1. 邮箱来源：微软正式别名（Playwright 自动创建），不是 base+tag
    2. 收信：Graph 优先；坏 cid（Graph 401 + IMAP 禁用）→ 网页登录收信兜底

    返回 (ok, detail)。
    """
    conn = sqlite3.connect(DB, timeout=30)
    row = conn.execute("SELECT password, client_id, refresh_token FROM outlook_accounts WHERE email=?", (base,)).fetchone()
    conn.close()
    if not row:
        return False, "基底号不在池"
    password, client_id, refresh = row[0] or "", row[1] or "", row[2] or ""
    if not password or password == "x":
        return False, "基底号无密码（无法网页登录创建别名）"

    # ── M1 幂等（前置）：该基底若已有 done 注册记录（此前崩溃于落库后标记前），
    # 直接按已有别名补标 used 返回，避免重复注册/重复消费别名 ──
    _conn_probe0 = sqlite3.connect(DB, timeout=30)
    try:
        _done_row = _conn_probe0.execute(
            "SELECT a.alias_email FROM outlook_aliases a JOIN accounts ac ON ac.email=a.alias_email "
            "WHERE a.base_email=? LIMIT 1", (base,)).fetchone()
        if _done_row and _done_row[0]:
            _marked = _conn_probe0.execute(
                "UPDATE outlook_aliases SET status='used' WHERE base_email=? AND alias_email=? AND status IN ('ready','in_use')",
                (base, _done_row[0]))
            _conn_probe0.commit()
            logger.info(f"[{base}] 已有 used 别名 {_done_row[0]}（rowcount={_marked.rowcount}），跳过重复注册")
            return True, f"repeat-guard: {base} 已注册过（{_done_row[0]}）"
    finally:
        _conn_probe0.close()

    # ── 1. 创建别名（Playwright，复用 ms_alias_manager）──
    created_here = False
    if not alias_email:
        lease_id = duck_pool.acquire_lease("alias_create", base, f"batch:{os.getpid()}:{time.time_ns()}", ttl=1800)
        if not lease_id:
            return False, "创建别名租约被其他进程占用"
        reserved_alias = ""
        try:
            sys.path.insert(0, "/root/ms_alias_manager")
            from ms_autobot import create_alias, gen_alias_prefix
            prefix = gen_alias_prefix(base)
            reserved, detail = _reserve_alias_pending(base, prefix)
            if not reserved:
                return False, detail
            reserved_alias = detail
            ok, alias, msg = create_alias(base, password, prefix=prefix)
            if not ok or alias != reserved_alias:
                _set_alias_creation_state(base, reserved_alias, "failed")
                if alias and alias != reserved_alias:
                    return False, f"创建别名与预留不一致: {alias}"
                return False, f"创建别名失败: {msg}"
            _set_alias_creation_state(base, reserved_alias, "ready")
            alias_email = alias
            created_here = True
            logger.info(f"[{base}] 已创建别名 {alias_email}")
        except Exception as e:
            if reserved_alias:
                _set_alias_creation_state(base, reserved_alias, "failed")
            return False, f"创建别名异常: {type(e).__name__}: {str(e)[:120]}"
        finally:
            duck_pool.release_lease(lease_id)
    else:
        # 外部传入的别名也要校验格式
        if "@" not in alias_email:
            return False, f"别名格式错误: {alias_email}"

    reg_email = alias_email

    # ── M1 幂等：若该别名已完成注册（此前崩溃于落库后标记前），直接补标 used 返回，避免重试重复消费别名 ──
    _conn_probe = sqlite3.connect(DB, timeout=30)
    try:
        _existing = _conn_probe.execute(
            "SELECT 1 FROM accounts WHERE email=? LIMIT 1", (reg_email,)).fetchone()
        if _existing:
            _conn_mark = _conn_probe.execute(
                "UPDATE outlook_aliases SET status='used' WHERE base_email=? AND alias_email=? AND status IN ('ready','in_use')",
                (base, reg_email))
            _conn_probe.commit()
            logger.info(f"[{base}] 别名 {reg_email} 已存在注册记录，补标 used（rowcount={_conn_mark.rowcount}），跳过重复注册")
            return True, f"repeat-guard: {reg_email} 已注册（补标 used）"
    finally:
        _conn_probe.close()

    http = duck_pool._HTTP(proxy)
    user = duck_pool.gen_username()
    last_err = ""
    for _ip_try in range(4):
        try:
            # ── dry_run ──
            code, d = 0, {}
            for _attempt in range(3):
                code, d = duck_pool.api_dry_run(http, user, reg_email)
                if code == 0 and _attempt < 2:
                    logger.warning(f"[{base}] dry_run 网络错误(code=0)，重建连接重试 {_attempt+1}/3")
                    time.sleep(3)
                    try: http.close()
                    except Exception: pass
                    http = duck_pool._HTTP(proxy)
                    continue
                break
            if "quota" in str(d.get("error", "")).lower() and code == 400:
                last_err = f"dry_run quota {code}: {str(d)[:100]}"
                try: http.close()
                except Exception: pass
                http = duck_pool._HTTP(proxy)
                time.sleep(4)
                continue
            if code != 200 or d.get("status") != "valid":
                last_err = f"dry_run {code}: {str(d)[:120]}"
                break

            time.sleep(3)
            # ── signup（含 captcha）──
            signup_issued_at = time.time()
            code, d = duck_pool.api_signup(http, user, reg_email)
            ok = False
            if "quota" in str(d.get("error", "")).lower() and code == 400:
                last_err = f"signup quota {code}: {str(d)[:100]}"
                try: http.close()
                except Exception: pass
                http = duck_pool._HTTP(proxy)
                time.sleep(4)
                continue
            if code == 200 and d.get("status") == "created":
                ok = True
            elif code == 401 and d.get("error") == "rc":
                cp = d.get("c", {}).get("cp", "")
                ar = int(d.get("c", {}).get("ar") or 3)
                captcha_quota = False
                for attempt in range(min(ar + 1, 4)):
                    ca = duck_pool.solve_captcha(http, cp)
                    if not ca:
                        raise RuntimeError("验证码识别为空")
                    signup_issued_at = time.time()
                    code, d = duck_pool.api_signup(http, user, reg_email, ca=ca, cp=cp)
                    if "quota" in str(d.get("error", "")).lower() and code == 400:
                        last_err = f"signup captcha quota {code}: {str(d)[:100]}"
                        captcha_quota = True
                        try: http.close()
                        except Exception: pass
                        http = duck_pool._HTTP(proxy)
                        time.sleep(4)
                        break
                    if code == 200 and d.get("status") == "created":
                        ok = True
                        break
                    if code == 401 and (d.get("error") in ("icr",) or "cp" in (d.get("c") or {})):
                        new_cp = d.get("c", {}).get("cp", "")
                        new_ar = d.get("c", {}).get("ar")
                        if new_cp:
                            cp = new_cp
                        if new_ar is not None and int(new_ar) <= 0:
                            raise RuntimeError(f"挑战次数耗尽 ar={new_ar}")
                        continue
                    raise RuntimeError(f"挑战提交失败 {code}: {str(d)[:120]}")
                if captcha_quota:
                    continue
                if not ok:
                    raise RuntimeError("挑战失败(重试耗尽)")
            else:
                last_err = f"signup {code}: {str(d)[:120]}"
                break
            if not ok:
                last_err = "signup 未成功"
                break

            # ── 等确认信（Graph 优先，坏 cid 网页收信兜底）──
            otp = ""
            try:
                otp, _ = wait_plus_otp(base, password, client_id, refresh, user, timeout=wait_s, issued_after=signup_issued_at)
            except TimeoutError:
                # Keep the already-created DDG user: retry the same mailbox before
                # any fallback; do not create a new dry_run/signup identity.
                logger.info(f"[{base}] 收信超时，重读同一收件箱一次（保留 user={user}）")
                try:
                    otp, _ = wait_plus_otp(base, password, client_id, refresh, user,
                                           timeout=max(60, min(wait_s, 120)),
                                           issued_after=time.time())
                except TimeoutError:
                    logger.info(f"[{base}] 二次收信超时，走网页收信（仍保留 user={user}）")
                    try:
                        sys.path.insert(0, "/root/ms_alias_manager")
                        from ms_webmail import fetch_otp_web
                        ok_w, otp, detail_w = fetch_otp_web(base, password, "duckduckgo.com",
                                                            wait_s=120, started_at=signup_issued_at)
                        if not ok_w or not otp:
                            raise TimeoutError(f"网页收信也失败: {detail_w}")
                    except TimeoutError as e:
                        duck_pool.attempt_record(user, reg_email, "wait_mail", proxy, "outlook")
                        return False, f"mail_timeout(user={user} 保留待恢复: {str(e)[:100]})"
                    except Exception as e:
                        duck_pool.attempt_record(user, reg_email, "wait_mail", proxy, "outlook")
                        return False, (f"mail_timeout(user={user} 保留待恢复: "
                                       f"{type(e).__name__}: {str(e)[:100]})")
            if not otp:
                raise TimeoutError("OTP 为空")
            code, d = duck_pool.api_verify(http, user, otp)
            if code != 200 or not d.get("token"):
                last_err = f"verify {code}: {str(d)[:120]}"
                break
            token = d["token"]
            code, d = duck_pool.api_dashboard(http, token)
            if code != 200:
                last_err = f"dashboard {code}: {str(d)[:120]}"
                break
            at = d.get("user", {}).get("access_token", "")
            if not at:
                last_err = f"access_token 空: {str(d)[:120]}"
                break
            # 2026-09-27b：母号指纹绑定——保存实际注册会话指纹（http 可能被重建，取当前实例）
            _reg_fp = getattr(http, "_imp", "") if getattr(http, "_cc", None) is not None else ""
            conn_mark = duck_pool._db()
            try:
                conn_mark.execute("BEGIN IMMEDIATE")
                conn_mark.execute(
                    "INSERT INTO bind_mailboxes(email,source,credential,created_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(email) DO UPDATE SET source=excluded.source, "
                    "credential=CASE WHEN excluded.credential!='' THEN excluded.credential ELSE bind_mailboxes.credential END",
                    (reg_email.lower(), "outlook", password, time.strftime("%Y-%m-%d %H:%M:%S")))
                duck_pool.db_add_account(user, reg_email, at, _reg_fp, commit=False)
                duck_pool.attempt_record(user, reg_email, "done", proxy, "outlook", commit=False)
                cur = conn_mark.execute(
                    "UPDATE outlook_aliases SET status='used' WHERE alias_email=? AND status='ready'",
                    (reg_email,))
                if cur.rowcount != 1:
                    raise RuntimeError("别名状态不是 ready，拒绝标记为 used")
                conn_mark.commit()
            except Exception as e:
                try: conn_mark.rollback()
                except Exception: pass
                logger.warning(f"[{base}] 注册落库失败，保留别名待恢复: {type(e).__name__}: {e}")
                try: http.close()
                except Exception: pass
                return False, f"account_saved_alias_mark_pending: {type(e).__name__}"
            try: http.close()
            except Exception: pass
            return True, f"{user}@duck.com 绑定 {reg_email}（别名）"
        except TimeoutError:
            # 确认信超时：保留已创建的 DDG user，避免同一别名重复注册。
            last_err = "mail_timeout"
            duck_pool.attempt_record(user, reg_email, "wait_mail", proxy, "outlook")
            try: http.close()
            except Exception: pass
            return False, f"mail_timeout(user={user} 保留待恢复)"
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:200]}"
            try: http.close()
            except Exception: pass
            http = duck_pool._HTTP(proxy)
            user = duck_pool.gen_username()
            time.sleep(4)
            continue
    return False, last_err


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 个（0=全部）")
    ap.add_argument("--proxy", default="socks5h://127.0.0.1:1099")
    args = ap.parse_args()

    conn = sqlite3.connect(DB, timeout=30)
    rows = conn.execute(
        "SELECT email FROM outlook_accounts WHERE status='done' ORDER BY email").fetchall()
    conn.close()
    bases = [r[0] for r in rows]
    # 预筛结果：跳过 dead 号（收信通道已失效，跑了也白等 300s）
    try:
        import json as _json
        screen = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "plus_batch_screen.json")))
        dead = {e for e, s in screen.items() if s == "dead"}
        if dead:
            bases = [e for e in bases if e not in dead]
            logger.info(f"跳过预筛 dead 号 {len(dead)} 个: {sorted(dead)}")
    except Exception as e:
        logger.warning(f"预筛文件读取失败(继续全量): {e}")
    # 排除已用基底（+别名已注册过的不重复用）+ dead 收信号
    try:
        conn2 = sqlite3.connect(DB, timeout=30)
        already_plus = {r[0].split('+')[0] + '@' + r[0].split('@')[1]
                        for r in conn2.execute(
            "SELECT email FROM accounts WHERE email LIKE '%+%' AND email LIKE '%@outlook.com'").fetchall()}
        conn2.close()
        ex = already_plus
        if ex:
            skip = [e for e in bases if e in ex]
            bases = [e for e in bases if e not in ex]
            logger.info(f"跳过已用基底号 {len(skip)} 个: {sorted(skip)[:12]}")
    except Exception as e:
        logger.warning(f"已用号查询失败(继续): {e}")
    # 随机打乱顺序，避免 b 开头的坏号总排前面
    random.shuffle(bases)
    if args.limit:
        bases = bases[:args.limit]
    logger.info(f"待处理 done 基底号: {len(bases)} 个，代理 {args.proxy}")

    ok_n = fail_n = 0
    for i, base in enumerate(bases, 1):
        tag = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        t0 = time.time()
        ok, detail = register_one_plus(base, tag, args.proxy)
        dt = time.time() - t0
        if ok:
            ok_n += 1
            logger.info(f"[{i}/{len(bases)}] ✅ {base} +{tag} 成功 ({dt:.0f}s): {detail}")
        else:
            fail_n += 1
            logger.info(f"[{i}/{len(bases)}] ❌ {base} +{tag} 失败 ({dt:.0f}s): {detail}")
        time.sleep(4)
    logger.info(f"完成: 成功 {ok_n} / 失败 {fail_n} / 总数 {len(bases)}")


if __name__ == "__main__":
    main()
