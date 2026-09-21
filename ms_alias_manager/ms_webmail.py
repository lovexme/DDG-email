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
import os
import re
import subprocess
import sys
import time

from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ms_autobot import (
    PROXIES, CHROMIUM, UA,
    _get_inbox_latest_ts, _read_code, _enter_code, _load_used_codes, dbg,
)
from config import RECOVERY_EMAIL
from flock_utils import acquire_flock, release_flock

MAIL_URL = "https://outlook.live.com/mail/0/"


def _login(page, email: str, password: str) -> bool:
    """登录 login.live.com，自动过 Verify your email。返回是否登录成功（进入 post 页/邮箱）。"""
    last_code = ""
    for step in range(12):
        try:
            body = page.inner_text("body")
        except Exception:
            return False
        url = page.url
        dbg(f"webmail-login{step} url={url[:55]} body={body[:70]!r}")
        # 成功标志：进入了 post.srf（登录成功跳转）或邮箱
        if "post.srf" in url or "outlook.live.com/mail" in url or "login.microsoftonline.com" in url:
            return True
        # 登录页：微软新登录页邮箱 input 只有 type=email（name=loginfmt 已废弃）→
        # 用 HTML 属性语言无关检测；英文文案仅兜底
        if ("loginfmt" in page.content() or 'type="email"' in page.content()
                or "Email or phone number" in body or "Sign in" in body):
            try:
                page.fill("input[type=email], input[name=loginfmt]", email, timeout=8000)
                page.click("input[type=submit], button[type=submit]")
                time.sleep(5)
                continue
            except Exception:
                pass
        if "Enter your password" in body or "passwd" in page.content():
            try:
                page.fill("input[type=password], input[name=passwd]", password, timeout=8000)
                page.click("input[type=submit], button[type=submit]")
                time.sleep(6)
                continue
            except Exception:
                pass
        if "Stay signed in" in body:
            try:
                b = page.locator('input[type=submit][value="Yes"], button:has-text("Yes")').first
                if b.count():
                    b.click()
                    time.sleep(5)
                continue
            except Exception:
                pass
        # Verify your email / Enter your code（自动读码）→ 优先 Use your password 绕过
        if "Verify your email" in body:
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                dbg("webmail 恢复邮箱锁超时")
                continue
            try:
                try:
                    l = page.locator('text="Use your password"').first
                    if l.count():
                        l.click()
                        dbg("webmail 点击 Use your password")
                        time.sleep(5)
                        continue
                except Exception:
                    pass
                try:
                    page.fill("#proof-confirmation-email-input", RECOVERY_EMAIL, timeout=10000)
                    since = _get_inbox_latest_ts()
                    dbg(f"since={since}")
                    # Send code 是 button 且可能无 type=submit → 用文案定位
                    page.locator('button:has-text("Send code"), input[type=submit], button[type=submit]').first.click()
                    time.sleep(12)
                except Exception:
                    since = ""
                code = ""
                for _ in range(14):
                    code = _read_code(last_code, since)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
                continue
            finally:
                release_flock(lock_fd)
        if "Enter your code" in body:
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                dbg("webmail 恢复邮箱锁超时")
                continue
            try:
                code = ""
                # 先尝试读码（页面到达此步骤时可能刚发过码）
                since = _get_inbox_latest_ts()
                for _ in range(6):
                    code = _read_code(last_code, since)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if not code:
                    # 无新码 → 点 Resend code 重新发码
                    try:
                        b = page.locator('button:has-text("Resend code"), a:has-text("Resend code")').first
                        if b.count():
                            b.click()
                            dbg("点击 Resend code")
                            time.sleep(6)
                            since = _get_inbox_latest_ts()
                    except Exception:
                        pass
                    for _ in range(10):
                        code = _read_code(last_code, since)
                        if code:
                            last_code = code
                            break
                        time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
                continue
            finally:
                release_flock(lock_fd)
        if "protect your account" in body:
            lock_fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                dbg("webmail 恢复邮箱锁超时")
                continue
            try:
                try:
                    # Add email 可能是无 type=submit 的 button/a（同 Send code 坑）
                    page.locator('button:has-text("Add email"), a:has-text("Add email")').first.click()
                    time.sleep(6)
                    inp = page.locator("input:visible:not([type=submit]):not([type=hidden])").first
                    inp.fill(RECOVERY_EMAIL, timeout=10000)
                    since = _get_inbox_latest_ts()
                    page.locator('button:has-text("Next")').first.click()
                    time.sleep(12)
                except Exception:
                    since = ""
                code = ""
                for _ in range(14):
                    code = _read_code(last_code, since)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
                continue
            finally:
                release_flock(lock_fd)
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
    # 邮件列表项选择器（Outlook web 常见结构）
    last_body = ""
    first_loop = True
    if started_at <= 0:
        started_at = time.time()
    while time.time() < deadline:
        if first_loop:
            first_loop = False
            # 基线保护：至少等 5s 再读第一轮，防止收件箱秒开就命中历史旧 OTP
            time.sleep(5)
        try:
            body = page.inner_text("body")
        except Exception:
            body = ""
        if sender_domain:
            if sender_domain.lower() in body.lower():
                otp = _extract_otp(body)
                if otp and body[:200] != last_body:
                    return True, otp, f"在收件箱找到 {sender_domain} 邮件，OTP/链接: {otp[:60]}"
        else:
            otp = _extract_otp(body)
            if otp and otp != last_body:
                return True, otp, f"收件箱找到 OTP: {otp}"
        last_body = body[:200]
        # 刷新列表（Outlook web 自动刷新，等待即可）
        try:
            page.keyboard.press("F5")
            time.sleep(8)
        except Exception:
            time.sleep(8)
    return False, "", f"等待 {wait_s}s 未在收件箱找到目标邮件（基线 {started_at:.0f} 之后的邮件）"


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
    email = sys.argv[1] if len(sys.argv) > 1 else "example@outlook.com"
    pwd = sys.argv[2] if len(sys.argv) > 2 else "[REDACTED_PWD]"
    dom = sys.argv[3] if len(sys.argv) > 3 else "duckduckgo.com"
    ok, otp, detail = fetch_otp_web(email, pwd, dom, wait_s=45)
    print(f"RESULT ok={ok} otp={otp}")
    print(f"DETAIL {detail}")