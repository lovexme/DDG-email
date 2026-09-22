#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微软邮箱网页收信模块：密码登录 outlook.live.com → 读指定邮箱最新 OTP/邮件。

复用 ms_autobot 已验证的登录 + 自动读码流程（Verify your email 安全验证自动过），
登录成功后进入 outlook.live.com 收件箱，读取含 OTP 的邮件。

用法:
    from ms_webmail import fetch_otp_web
    ok, otp_or_link, detail = fetch_otp_web("email", "pwd", sender_domain="duckduckgo.com", wait_s=60)
"""
import json
import re
import subprocess
import sys
import time

from playwright.sync_api import sync_playwright

sys.path.insert(0, "/root/ms_alias_manager")
from ms_autobot import (
    PROXIES, CHROMIUM, UA,
    _get_inbox_latest_ts, _read_code, _enter_code, _load_used_codes, dbg,
)
from config import RECOVERY_EMAIL, RECOVERY_EMAIL_POOL, recovery_email_for
from flock_utils import acquire_flock, release_flock

MAIL_URL = "https://outlook.live.com/mail/0/"


def _login(page, email: str, password: str) -> bool:
    """登录并用 DOM 信号处理安全验证；所有读码使用账号分配的恢复邮箱。"""
    recovery_email = recovery_email_for(email) if email else RECOVERY_EMAIL
    last_code = ""
    almost_tried = False

    def read_and_enter(since: str, attempts: int = 14, target: str = "") -> bool:
        nonlocal last_code
        for _ in range(attempts):
            code = _read_code(last_code, since, target or recovery_email)
            if code:
                last_code = code
                _enter_code(page, code)
                return True
            time.sleep(8)
        return False

    for step in range(12):
        try:
            body = page.inner_text("body")
            content = page.content()
        except Exception:
            return False
        url = page.url
        body_l = body.lower()
        dbg(f"webmail-login{step} url={url[:55]} body={body[:70]!r}")
        if ("something went wrong" in body_l or "can't complete your request" in body_l
                or "trouble signing you in" in body_l or "too many times" in body_l):
            return False
        if "post.srf" in url or "outlook.live.com/mail" in url or "login.microsoftonline.com" in url:
            return True
        # 登录/密码页使用稳定 input 结构，不依赖语言文案。
        if "loginfmt" in content or 'type="email"' in content:
            try:
                page.fill("input[type=email], input[name=loginfmt]", email, timeout=8000)
                page.click("input[type=submit], button[type=submit]")
                time.sleep(5)
                continue
            except Exception:
                pass
        if "passwd" in content or page.locator("input[type=password], input[name=passwd]").count():
            try:
                page.fill("input[type=password], input[name=passwd]", password, timeout=8000)
                page.click("input[type=submit], button[type=submit]")
                time.sleep(6)
                continue
            except Exception:
                pass
        if "kmsi" in url.lower() or "Stay signed in" in body:
            clicked = False
            for selector in ('input[type=submit][value="Yes"]', 'button:has-text("Yes")', 'text="Yes"'):
                try:
                    button = page.locator(selector).first
                    if button.count():
                        button.click()
                        clicked = True
                        break
                except Exception:
                    continue
            if clicked:
                time.sleep(5)
            continue
        # Verify email：先尝试密码绕过；不可用才按轮换邮箱发码/读码。
        if "proof-confirmation-email-input" in content:
            bypassed = False
            for selector in ('text="Use your password"', 'text="Uw wachtwoord gebruiken"',
                             'text="Gebruik uw wachtwoord"', 'text="Passwort verwenden"',
                             'text="Utiliser un mot de passe"', 'text="Usar contraseña"',
                             'text="パスワードを使用する"'):
                try:
                    item = page.locator(selector).first
                    if item.count():
                        item.click()
                        bypassed = True
                        break
                except Exception:
                    continue
            if bypassed:
                time.sleep(5)
                continue
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                continue
            try:
                try:
                    page.fill("#proof-confirmation-email-input", recovery_email, timeout=10000)
                    since = _get_inbox_latest_ts(recovery_email)
                    page.locator('button:has-text("Send code"), input[type=submit], button[type=submit]').first.click()
                    time.sleep(12)
                    read_and_enter(since)
                except Exception:
                    pass
            finally:
                release_flock(lock_fd)
            continue
        # #codeEntry/name=otc：语言无关验证码页。
        if "codeEntry" in content or 'name="otc"' in content:
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                continue
            try:
                since = _get_inbox_latest_ts(recovery_email)
                if not read_and_enter(since, 6):
                    for selector in ('button:has-text("Resend code")', 'a:has-text("Resend code")',
                                     'text="Code opnieuw verzenden"', 'text="Code erneut senden"',
                                     'text="Renvoyer le code"', 'text="Reenviar código"'):
                        try:
                            button = page.locator(selector).first
                            if button.count():
                                since = _get_inbox_latest_ts(recovery_email)
                                button.click()
                                time.sleep(6)
                                break
                        except Exception:
                            continue
                    read_and_enter(since, 10)
            finally:
                release_flock(lock_fd)
            continue
        # identity/confirm：默认 OTT #iProof0，发码前记录基线。
        if "identity/confirm" in url or 'id="iProof0"' in content:
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                continue
            try:
                proof = page.locator("#iProof0")
                if proof.count() and not proof.is_checked():
                    proof.check(timeout=5000)
                since = _get_inbox_latest_ts(recovery_email)
                page.locator("#iSelectProofAction").first.click()
                time.sleep(6)
                if "codeEntry" in page.content() or 'name="otc"' in page.content():
                    read_and_enter(since)
                elif "something went wrong" in page.inner_text("body").lower():
                    return False
            except Exception:
                pass
            finally:
                release_flock(lock_fd)
            continue
        # Almost there：掩码匹配实际登记邮箱，且在点发送前记录基线。
        if "Almost there" in body or "Just one more step" in body:
            if almost_tried:
                return False
            almost_tried = True
            for _ in range(6):
                time.sleep(3)
                if "Almost there" not in page.inner_text("body"):
                    break
            else:
                mask = re.search(r"Send a code to\s+([A-Za-z0-9._-]+)\*+", body)
                target = recovery_email
                if mask:
                    prefix = mask.group(1).lower()
                    for candidate in [RECOVERY_EMAIL] + list(RECOVERY_EMAIL_POOL):
                        if candidate.lower().startswith(prefix):
                            target = candidate
                            break
                    else:
                        return False
                lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
                if not lock_fd:
                    continue
                try:
                    since = _get_inbox_latest_ts(target)
                    button = page.locator('button:has-text("Send a code"), button:has-text("Send code"), input[type=submit], button[type=submit], text="Send code"').first
                    if button.count():
                        button.click()
                        time.sleep(10)
                        read_and_enter(since, 10, target)
                finally:
                    release_flock(lock_fd)
            continue
        # protect/Add email：通过可交互 Add email/安全页进入，不把中文/英文提示作为唯一判断。
        add_email = page.locator('button:has-text("Add email"), a:has-text("Add email")').first
        if "protect your account" in body_l or add_email.count():
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                continue
            try:
                if add_email.count():
                    add_email.click()
                    time.sleep(6)
                inp = page.locator('input[type="email"]:visible, input[name*="email"]:visible, input:visible:not([type=submit]):not([type=hidden])').first
                inp.fill(recovery_email, timeout=10000)
                since = _get_inbox_latest_ts(recovery_email)
                page.locator('button:has-text("Next"), input[type=submit]:visible').first.click()
                time.sleep(6)
                post_body = page.inner_text("body").lower()
                if "something went wrong" in post_body or "can't complete" in post_body:
                    return False
                if "codeEntry" in page.content() or 'name="otc"' in page.content():
                    read_and_enter(since)
            except Exception:
                pass
            finally:
                release_flock(lock_fd)
            continue
        time.sleep(4)
    return False

def _extract_otp(body_text: str) -> str:
    """从邮件正文提取 OTP（5-8 位数字）或 verify 链接。"""
    # OTP
    m = re.findall(r"\b\d{5,8}\b", body_text)
    if m:
        return m[0]
    # verify?otp= 链接
    m2 = re.search(r"https?://[^\s\"'<>]+otp=[^\s\"'<>]+", body_text)
    if m2:
        return m2.group(0)
    # 任何 https 链接
    m3 = re.search(r"https?://[^\s\"'<>]+", body_text)
    if m3:
        return m3.group(0)
    return ""


def _read_inbox_otp(page, sender_domain: str = "", wait_s: int = 30,
                    started_at: float = 0.0) -> tuple[bool, str, str]:
    """轮询 outlook web 收件箱，找含 OTP 的邮件。返回 (ok, otp, detail)。

    started_at: 请求进入时刻（time.time()），作为读码基线——
    只接受基线之后到达的邮件，避免收件箱里的历史旧 OTP 立即命中。
    网页视图无法精确取每封邮件 receivedDateTime，故用两层宽松过滤：
    1) 首轮等待至少 5s（新邮件至少有一次刷新窗口后才可能出现）；
    2) 轮询每轮刷新（F5）后比对页面文本是否变化，基线前页面快照命中的 OTP 跳过。
    """
    deadline = time.time() + wait_s
    last_body = ""
    first_loop = True
    seen_otps = set()          # 首轮基线已存在的旧码 + 历轮见过的码 → 只返回真正的新码
    if started_at <= 0:
        started_at = time.time()
    while time.time() < deadline:
        if first_loop:
            first_loop = False
            # 基线保护：首轮刷新后把页面已存在的 OTP 全部标记为“见过”，不返回——
            # 收件箱历史旧码（如上次任务的码）不会冒充本次验证码。
            try:
                page.keyboard.press("F5")
                time.sleep(8)
            except Exception:
                time.sleep(8)
            try:
                body = page.inner_text("body")
            except Exception:
                body = ""
            last_body = body[:200]
            o = _extract_otp(body)
            # 吞真码防护：首轮基线只吞「非目标发件域」的旧码。
            # 若页面已出现匹配 sender_domain 的码，它可能是读信开始前刚到的真码——
            # 吞掉会导致整轮超时（宁可后续误读同域旧码=验证失败可重试，不可吞真码）。
            if o and (not sender_domain or sender_domain.lower() not in body.lower()):
                seen_otps.add(o)
            continue
        try:
            body = page.inner_text("body")
        except Exception:
            body = ""
        otp = _extract_otp(body)
        if otp and otp not in seen_otps:
            if not sender_domain or sender_domain.lower() in body.lower():
                seen_otps.add(otp)
                return True, otp, f"收件箱找到新 OTP: {otp}"
        if otp:
            seen_otps.add(otp)
        last_body = body[:200]
        # 刷新列表（Outlook web 自动刷新，等待即可）
        try:
            page.keyboard.press("F5")
            time.sleep(8)
        except Exception:
            time.sleep(8)
    return False, "", f"等待 {wait_s}s 未在收件箱找到新邮件（基线 {started_at:.0f} 之后的 OTP；已知旧码 {len(seen_otps)} 个已跳过）"


def fetch_otp_web(email: str, password: str, sender_domain: str = "",
                  wait_s: int = 60, started_at: float = 0.0) -> tuple[bool, str, str]:
    """网页登录读 OTP。返回 (ok, otp_or_link, detail)。

    started_at: 读码基线（time.time()）；缺省=进入本函数的时刻。
    """
    last_err = ""
    if started_at <= 0:
        started_at = time.time()  # 基线兜底：进入函数时刻
    for proxy in PROXIES:
        p = browser = ctx = None
        try:
            p, browser, ctx = (sync_playwright().start(), None, None)
            browser = p.chromium.launch(headless=False, executable_path=CHROMIUM, args=[
                "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"])
            # 按账号分配真实基线指纹（有头模式消除 HeadlessChrome 标记，UA 与真实浏览器一致）
            import fingerprint_pool
            fp = fingerprint_pool.pick_fingerprint(email)
            ctx_kwargs = dict(proxy={"server": proxy})
            ctx_kwargs.update(fingerprint_pool.context_kwargs(fp))
            # 强制英文 UI（同 ms_autobot：按钮文案语言无关性最稳）
            ctx_kwargs["locale"] = "en-US"
            ctx_kwargs["extra_http_headers"] = {
                **ctx_kwargs.get("extra_http_headers", {}),
                "Accept-Language": "en-US,en;q=0.9",
            }
            ctx = browser.new_context(**ctx_kwargs)
            # 注入 navigator 硬件一致性（最小注入）
            try:
                ctx.add_init_script(fingerprint_pool.make_init_script(fp))
            except Exception:
                pass
            page = ctx.new_page()
            page.goto("https://login.live.com/", timeout=60000)
            time.sleep(4)
            if not _login(page, email, password):
                raise RuntimeError(f"登录未完成({proxy})")
            # 进邮箱
            page.goto(MAIL_URL, timeout=60000)
            time.sleep(10)
            ok, otp, detail = _read_inbox_otp(page, sender_domain, wait_s, started_at=started_at)
            return ok, otp, detail
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:140]}"
        finally:
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            try:
                if p:
                    p.stop()
            except Exception:
                pass
    return False, "", last_err or "所有代理均失败"


if __name__ == "__main__":
    email = sys.argv[1] if len(sys.argv) > 1 else "ddsuq7769@outlook.com"
    pwd = sys.argv[2] if len(sys.argv) > 2 else "qfaijsko6487593"
    dom = sys.argv[3] if len(sys.argv) > 3 else "duckduckgo.com"
    ok, otp, detail = fetch_otp_web(email, pwd, dom, wait_s=45)
    print(f"RESULT ok={ok} otp={otp}")
    print(f"DETAIL {detail}")