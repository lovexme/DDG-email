#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微软账号别名自动创建核心模块。

封装已验证的完整流程（2026-09-19 实测打通）：
  登录(邮箱+密码) → [Verify your email 安全验证: 填恢复邮箱 → Send code → 读验证码 → 填码]
  → Stay signed in → names/manage → Add email → AddAssocId 创建新 outlook 别名

恢复邮箱统一配置在 config.py 的 RECOVERY_EMAIL，
验证码通过 Graph API 自动读取（调 duck_pool 刷新 token + 查收件箱）。

用法:
    from ms_autobot import create_alias
    ok, alias, msg = create_alias("xxx@outlook.com", "pwd", "basexxx")
"""
import json
import random
import os
import re
import string
import subprocess
import sys
import time

from playwright.sync_api import sync_playwright

from config import RECOVERY_EMAIL, RECOVERY_EMAIL_POOL, recovery_email_for  # 恢复邮箱单一配置源 + 动态轮换
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flock_utils  # 跨进程文件锁（恢复邮箱取码串行）

# ── 配置 ──
PROXIES = ["socks5://127.0.0.1:1083", "socks5://127.0.0.1:1082"]  # 先 1083(上次手动成功), 再 1082
DEBUG = True

def dbg(*args):
    if DEBUG:
        print("[dbg]", *args, flush=True)


CHROMIUM = "/usr/bin/chromium"
# 恢复邮箱统一从 config.py 导入（原硬编码已删除，见 config.py 注释）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# duck_pool 路径（用于读恢复邮箱验证码）
DUCK_POOL_DIR = "/root/duck_pool"
READ_CODE_SCRIPT = "/root/ms_alias_manager/read_ms_code.py"  # 独立读码脚本


def gen_alias_prefix(base: str) -> str:
    """根据基底生成新别名前缀（长度<=20 且未被占用概率高）。"""
    local = base.split("@")[0]
    if len(local) > 12:
        local = local[:12]
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"{local}{suffix}"


def _read_code(previous_code: str = "", since: str = "", email: str = "") -> str:
    """调用独立读码脚本拿最新验证码（跳过与上一次相同的旧码 + 基线时间之后）。

    email 指定读哪个恢复邮箱（空=回退 RECOVERY_EMAIL）。
    """
    try:
        args = ["python3", READ_CODE_SCRIPT]
        if email:
            args.append(email)
        if since:
            args.append(since)
        out = subprocess.run(
            args, capture_output=True, text=True, timeout=60, cwd=DUCK_POOL_DIR,
        )
        m = re.search(r"codes: \[\s*'?(\d+)'?", out.stdout)
        if m:
            code = m.group(1)
            used = _load_used_codes()
            if code != previous_code and code not in used:
                return code
    except Exception:
        pass
    return ""


USED_CODES_FILE = "/tmp/ms_used_codes.txt"


def _get_inbox_latest_ts(email: str = "") -> str:
    """查恢复邮箱收件箱最新邮件时间（ISO），作为发码前基线。email 空=回退 RECOVERY_EMAIL。"""
    try:
        args = ["python3", "/root/ms_alias_manager/inbox_latest_ts.py"]
        if email:
            args.append(email)
        out = subprocess.run(
            args, capture_output=True, text=True, timeout=45, cwd=DUCK_POOL_DIR,
        )
        ts = out.stdout.strip()
        return ts if "T" in ts else ""
    except Exception:
        return ""


def _load_used_codes() -> set:
    try:
        with open(USED_CODES_FILE) as f:
            return {l.strip() for l in f if l.strip()}
    except Exception:
        return set()


def _mark_code_used(code: str) -> None:
    try:
        with open(USED_CODES_FILE, "a") as f:
            f.write(code + "\n")
    except Exception:
        pass


def _enter_code(page, code: str) -> None:
    """6 位分离验证码输入框 codeEntry-0..5。"""
    for i, ch in enumerate(code[:6]):
        page.fill(f"#codeEntry-{i}", ch)
        time.sleep(0.25)
    _mark_code_used(code)
    time.sleep(10)


def _launch(proxy: str = "", email: str = "", exit_country: str = ""):
    """按账号分配真实基线指纹（UA/视口/locale/时区按代理国家联动）+ Xvfb 有头模式。

    有头模式（DISPLAY=:99）消除 headless 的 HeadlessChrome 标记——UA 与真实浏览器一致。
    指纹用真实 Chromium 基线（vendor=Google Inc.、不伪造版本），只多样化视口/locale/时区。
    """
    import fingerprint_pool
    fp = fingerprint_pool.pick_fingerprint(email, exit_country) if email else None
    p = sync_playwright().start()
    try:
        browser = p.chromium.launch(headless=False, executable_path=CHROMIUM, args=[
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
        ])
    except Exception:
        # launch 失败必须立即 stop：否则 dispatcher greenlet 的 loop 留在当前线程
        # running 状态，同线程下一次 sync_playwright().start() 会误报
        # "Sync API inside the asyncio loop"（实测 5910 无 DISPLAY 时稳定复现）
        try:
            p.stop()
        except Exception:
            pass
        raise
    ctx_kwargs = dict(proxy={"server": proxy or PROXIES[0]})
    if fp:
        ctx_kwargs.update(fingerprint_pool.context_kwargs(fp))
    else:
        ctx_kwargs.update({"user_agent": UA, "viewport": {"width": 1366, "height": 900}, "locale": "en-US"})
    # 强制英文 UI：微软登录/管理页按钮文案按语言变化，英文最稳；
    # 真实用户跨语言登录常见，不增加风控（UA/视口/时区仍按指纹联动）
    ctx_kwargs["locale"] = "en-US"
    ctx_kwargs["extra_http_headers"] = {
        **ctx_kwargs.get("extra_http_headers", {}),
        "Accept-Language": "en-US,en;q=0.9",
    }
    ctx = browser.new_context(**ctx_kwargs)
    # 注入 navigator 硬件一致性（最小注入：统一真实基线）
    if fp:
        try:
            ctx.add_init_script(fingerprint_pool.make_init_script(fp))
        except Exception:
            pass
    return p, browser, ctx


def _handle_login_and_security(page, email: str, password: str) -> bool:
    """处理登录 + Verify your email / Stay signed in 等安全步骤。返回是否已进入 names/manage。"""
    recovery_email = recovery_email_for(email)   # 恢复邮箱动态轮换（同账号全程一致）
    last_code = ""
    _almost_tried = False
    for step in range(12):
        try:
            body = page.inner_text("body")
        except Exception:
            return False
        url = page.url
        dbg(f"login-step{step} url={url[:60]} body={body[:80]!r}")
        # 微软错误/风控页：别空耗 12 步，快速失败让 create_alias 换代理重试
        if "Something went wrong" in body or "can't complete your request" in body.lower() \
                or "trouble signing you in" in body.lower() or "too many times" in body.lower():
            dbg("微软错误页(can't complete/trouble signing)，快速失败")
            return False
        # 成功: names/manage 或 aliases 页
        # 必须排除 Almost there（其 URL ru= 参数含 AddAssocId/names 会误导——实测 alias-attempt 空转根因）
        if "Almost there" in body or "Just one more step" in body:
            pass
        elif "names/manage" in url or "account.live.com/names" in url:
            dbg(">>> 到 names/manage")
            return True
        elif "AddAssocId" in url or "Add a username" in body:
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
                # 轮询等待页面稳定（有头模式加载慢，固定 sleep 易停在 Almost there 过渡页）
                for _wp in range(10):
                    time.sleep(1)
                    try:
                        _b = page.inner_text("body")
                        _u = page.url
                    except Exception:
                        _b, _u = "", ""
                    if "Stay signed in" in _b or "names/manage" in _u or "AddAssocId" in _u or "Almost there" in _b:
                        break
                continue
            except Exception:
                pass
        if "Stay signed in" in body or "kmsi" in page.url.lower():
            # 组合选择器（CSS+text= 混合）实测整体失效 → 逐个尝试
            _yes_clicked = False
            for _ysel in ('input[type=submit][value="Yes"]', 'button:has-text("Yes")', 'text="Yes"'):
                try:
                    b = page.locator(_ysel).first
                    if b.count():
                        b.click()
                        _yes_clicked = True
                        break
                except Exception:
                    continue
            if _yes_clicked:
                time.sleep(5)
            continue
        # Verify your email: 优先点 Use your password 绕过验证码（恢复邮箱可能被风控收不到码）
        # 检测用 #proof-confirmation-email-input（语言无关）；按钮文案多语言逐个尝试
        # （实测 text= 多语言组合选择器会整体匹配失败 count=0，必须单个逐个试）
        if "Verify your email" in body or "proof-confirmation-email-input" in page.content():
            _pwd_clicked = False
            for _sel in ('text="Use your password"', 'text="Uw wachtwoord gebruiken"',
                         'text="Gebruik uw wachtwoord"', 'text="Passwort verwenden"',
                         'text="Utiliser un mot de passe"', 'text="Usar contraseña"',
                         'text="パスワードを使用する"'):
                try:
                    l = page.locator(_sel).first
                    if l.count():
                        l.click()
                        _pwd_clicked = True
                        break
                except Exception:
                    continue
            if _pwd_clicked:
                dbg("点击 Use your password（绕过恢复邮箱验证码）")
                time.sleep(5)
                continue
            # 兜底：填恢复邮箱 → Send code（仅当 Use your password 不可用时）
            # 恢复邮箱取码必须跨进程串行（多平台同时发码→串码→风控）
            _lk = flock_utils.acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not _lk:
                dbg("恢复邮箱锁超时，跳过本轮")
                continue
            try:
                try:
                    page.fill("#proof-confirmation-email-input", recovery_email, timeout=10000)
                    since = _get_inbox_latest_ts(recovery_email)   # 发码前基线
                    dbg(f"since={since}")
                    # Send code 是 button 且可能无 type=submit → 用文案定位
                    page.locator('button:has-text("Send code"), input[type=submit], button[type=submit]').first.click()
                    time.sleep(12)
                except Exception:
                    since = ""
                code = ""
                for _ in range(14):
                    code = _read_code(last_code, since, recovery_email)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
            finally:
                flock_utils.release_flock(_lk)
            continue
        # Enter your code（#codeEntry/name=otc 语言无关）
        if "Enter your code" in body or "codeEntry" in page.content() or 'name="otc"' in page.content():
            _lk = flock_utils.acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not _lk:
                dbg("恢复邮箱锁超时，跳过本轮")
                continue
            try:
                # 2026-09-27c：Enter your code 页的掩码匹配——微软把码发到目标账号绑定的恢复邮箱
                # （旧池如 allisonvargas871***），不是池随机分配的 recovery_email；先提取掩码匹配候选池。
                read_email = recovery_email
                mask_m2 = re.search(r"(?:we sent to|Send a code to|code to)\s+([A-Za-z0-9._-]+)", body)
                if mask_m2:
                    _mp = mask_m2.group(1).lower()
                    for _c2 in [RECOVERY_EMAIL] + list(RECOVERY_EMAIL_POOL):
                        if _c2.lower().startswith(_mp):
                            read_email = _c2
                            dbg(f"Enter-code 掩码 {_mp}***** 匹配读码邮箱 {read_email}")
                            break
                    else:
                        dbg(f"Enter-code 掩码 {_mp}***** 无匹配候选，沿用 recovery_email={read_email}")
                code = ""
                since = _get_inbox_latest_ts(read_email)
                for _ in range(6):
                    code = _read_code(last_code, since, read_email)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if not code:
                    try:
                        b = page.locator(
                            'button:has-text("Resend code"), a:has-text("Resend code"), '
                            'text="Code opnieuw verzenden", text="Code erneut senden", '
                            'text="Renvoyer le code", text="Reenviar código"').first
                        if b.count():
                            b.click()
                            dbg("点击 Resend code")
                            time.sleep(6)
                            since = _get_inbox_latest_ts(read_email)
                    except Exception:
                        pass
                    for _ in range(10):
                        code = _read_code(last_code, since, read_email)
                        if code:
                            last_code = code
                            break
                        time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
            finally:
                flock_utils.release_flock(_lk)
            continue
        # 微软条款更新页（新账号第一次登录必现）: 点 Next
        if "updating our terms" in body or "Services Agreement" in body or "tou/accrue" in url:
            try:
                b = page.locator('button[type=submit]:has-text("Next"), button:has-text("Next"), input[value="Next"]').first
                if b.count():
                    b.click()
                    dbg("点击 Next（条款页）")
                    time.sleep(4)
                    continue
            except Exception:
                pass
        # Almost there（密码后偶发的瞬时转场页）: 不要点按钮！等待自动跳转 Stay signed in
        # 实测：密码提交后不操作直接到 Stay signed in；点 Send a code 反而打断自动跳转卡死
        if "Almost there" in body:
            dbg("Almost there: 等待自动跳转（不点按钮）")
            if _almost_tried:
                return False, "Almost there 卡死（未自动跳转）"
            _almost_tried = True
            jumped = False
            for _ in range(6):   # 18s 快速判断（实测几乎不会自动跳，不浪费 120s）
                time.sleep(3)
                try:
                    b2 = page.inner_text("body")
                except Exception:
                    b2 = ""
                if ("Stay signed in" in b2
                        or (("names/manage" in page.url or "AddAssocId" in page.url)
                            and "Almost there" not in b2 and "Just one more step" not in b2)) \
                        or "kmsi" in page.url.lower():
                    jumped = True
                    dbg("自动跳转成功")
                    break
                if "Almost there" not in b2:
                    jumped = True
                    break
            if jumped:
                continue
            # 18s 未自动跳转：Almost there = 恢复邮箱 OTT 验证（实测页面显示 Send a code to <掩码>@outlook.com，
            # 非短信/Authenticator）。关键：掩码目标 = 账号已登记的恢复邮箱（如 ja*****），
            # 不一定是我们轮换分配的 recovery_email！提取掩码 → 从候选池找前缀匹配的读码邮箱；无匹配不盲读。
            dbg("Almost there 超时未跳转，尝试发码到页面掩码对应的恢复邮箱")
            mask_m = re.search(r"Send a code to\s+([A-Za-z0-9._-]+)", body)
            mask_prefix = (mask_m.group(1) if mask_m else "").lower()
            read_email = recovery_email
            if mask_prefix:
                # 候选仅健康轮换池 + 当前配置的恢复邮箱（已弃用的 kristenwolfe/deborahbrown 不放回自动匹配）
                _cands = [RECOVERY_EMAIL] + list(RECOVERY_EMAIL_POOL)
                for _c in _cands:
                    if _c.lower().startswith(mask_prefix):
                        read_email = _c
                        dbg(f"掩码 {mask_prefix}***** 匹配读码邮箱 {read_email}")
                        break
                else:
                    dbg(f"掩码 {mask_prefix}***** 无匹配候选，不盲读")
                    return False
            _lk = flock_utils.acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not _lk:
                dbg("恢复邮箱锁超时，跳过本轮")
                continue
            try:
                try:
                    # pre-send 基线：必须在点发码前取（否则邮件 10s 内到达会被基线过滤掉——实测时序 bug）
                    since = _get_inbox_latest_ts(read_email)
                    b = page.locator(
                        'button:has-text("Send a code"), button:has-text("Send code"), '
                        'input[type=submit], button[type=submit], text="Send code"'
                    ).first
                    if b.count():
                        b.click()
                        time.sleep(10)
                    else:
                        dbg("Almost there 页无 Send 按钮")
                        continue
                except Exception:
                    pass
                code = ""
                for _ in range(10):
                    code = _read_code(last_code, since, read_email)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
            finally:
                flock_utils.release_flock(_lk)
            continue
        # identity/confirm 安全挑战页（Help us protect your account）：
        # 默认 OTT radio(#iProof0) = 发验证码到该账号分配的恢复邮箱（al***** 正好可读），
        # 选中 → 点 #iSelectProofAction(Next) 发码 → 读 recovery_email → 填码
        if ("Help us protect your account" in body or "identity/confirm" in url
                or 'id="iProof0"' in page.content()):
            dbg("identity/confirm 安全挑战：走 OTT 发码到恢复邮箱")
            _lk = flock_utils.acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not _lk:
                dbg("恢复邮箱锁超时，跳过本轮")
                continue
            try:
                try:
                    r0 = page.locator("#iProof0")
                    if r0.count() and not r0.is_checked():
                        r0.check(timeout=5000)
                        time.sleep(1)
                    # pre-send 基线：必须在点发码前取（否则邮件 15s 内到达会被基线过滤掉）
                    since = _get_inbox_latest_ts(recovery_email)
                    page.locator("#iSelectProofAction").first.click()
                    dbg("已点 Next 发码")
                    entered = False
                    for _wc in range(5):
                        time.sleep(3)
                        try:
                            _cb = page.inner_text("body")
                            _cc = page.content()
                        except Exception:
                            _cb = _cc = ""
                        if "codeEntry" in _cc or "Enter your code" in _cb or "I have a code" in _cb:
                            entered = True
                            dbg("confirm 提交后进入验证码页")
                            break
                        if ("Something went wrong" in _cb or "try again" in _cb.lower()
                                or "can't complete" in _cb.lower()):
                            dbg("confirm 提交后微软错误页，快速失败")
                            return False
                    if not entered:
                        dbg("confirm 提交后未见验证码页，跳过读码")
                        continue
                    code = ""
                    for _ in range(14):
                        code = _read_code(last_code, since, recovery_email)
                        if code:
                            last_code = code
                            break
                        time.sleep(8)
                    if code:
                        try:
                            _enter_code(page, code)
                        except Exception:
                            pass
                except Exception as e:
                    dbg(f"confirm 处理异常: {type(e).__name__}: {str(e)[:80]}")
                    continue
            finally:
                flock_utils.release_flock(_lk)
            continue
        # protect your account 安全页（基线在发码前取！）
        if "protect your account" in body:
            _lk = flock_utils.acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not _lk:
                dbg("恢复邮箱锁超时，跳过本轮")
                continue
            try:
                try:
                    # Add email 可能是无 type=submit 的 button/a（同 Send code 坑）
                    page.locator('button:has-text("Add email"), a:has-text("Add email")').first.click()
                    time.sleep(6)
                    # 输入框必须限定 email 类型/name，避免填错第一个可见 input（审计发现的高危偏差）
                    inp = page.locator(
                        'input[type="email"]:visible, input[name*="email"]:visible, '
                        'input:visible:not([type=submit]):not([type=hidden])'
                    ).first
                    inp.fill(recovery_email, timeout=10000)
                    since = _get_inbox_latest_ts(recovery_email)   # 发码前基线
                    page.locator('button:has-text("Next"), input[type=submit]:visible').first.click()
                    # 提交后验证状态转换：出现 codeEntry/Enter your code/Verify 才读码；
                    # 错误页快速失败；未知页面不盲读（审计：Next 后无状态验证是 Something went wrong 延迟发现根因）
                    entered_code_page = False
                    for _wc in range(5):
                        time.sleep(3)
                        try:
                            _cb = page.inner_text("body")
                            _cc = page.content()
                        except Exception:
                            _cb = _cc = ""
                        if "codeEntry" in _cc or "Enter your code" in _cb or "Verify your email" in _cb:
                            entered_code_page = True
                            dbg("protect 提交后已进入验证码页")
                            break
                        if "Something went wrong" in _cb or "can't complete" in _cb.lower() \
                                or "try again" in _cb.lower():
                            dbg("protect 提交后微软错误页，快速失败")
                            return False
                    if not entered_code_page:
                        dbg("protect 提交后未见验证码页，跳过读码（避免误读旧码）")
                        continue
                except Exception as e:
                    since = ""
                    dbg(f"protect 提交异常: {type(e).__name__}: {str(e)[:80]}")
                    continue
                code = ""
                for _ in range(14):
                    code = _read_code(last_code, since, recovery_email)
                    if code:
                        last_code = code
                        break
                    time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
            finally:
                flock_utils.release_flock(_lk)
            continue
        time.sleep(4)
    return False


def _create_alias_on_page(page, prefix: str, email: str = "") -> tuple[bool, str]:
    recovery_email = recovery_email_for(email) if email else RECOVERY_EMAIL
    """在 Add a username 页面创建别名。返回 (成功, 完整别名或错误)。"""
    last_code = ""  # 防重复：本轮已读过的验证码（中途安全验证分支用）
    for attempt in range(6):
        try:
            body = page.inner_text("body")
        except Exception:
            return False, "页面异常"
        url = page.url
        dbg(f"alias-attempt{attempt} url={url[:60]} body={body[:80]!r}")
        # 防御：登录未真正完成（仍停在 Almost there/验证页）→ 快速失败换代理，不空转
        if "Almost there" in body or "Just one more step" in body:
            return False, "仍在 Almost there（登录未完成）"
        url_l = page.url.lower()
        # 成功判定：回到 names Manage 页（URL 可能带 %2F 编码 + noteid 参数）
        if ("names" in url_l and "manage" in url_l.replace("%2f", "/")) or "noteid=" in url_l:
            if f"{prefix}@outlook.com" in body:
                return True, f"{prefix}@outlook.com"
            # noteid=Note_Associat 表示别名操作完成
            if "associat" in url_l or "alias" in url_l:
                return True, f"{prefix}@outlook.com"
        if "names/manage" in page.url and "Account username" in body:
            if f"{prefix}@outlook.com" in body:
                return True, f"{prefix}@outlook.com"
            # 尝试再点 Add email 创建更多
            try:
                dbg("点 Add email")
                page.locator('button:has-text("Add email"), a:has-text("Add email")').first.click()
                time.sleep(8)
                continue
            except Exception:
                return False, "已在 manage 页但未找到新别名"
        if "AddAssocId" in page.url or "Add a username" in body:
            # 选"创建新邮箱" radio
            try:
                page.check("#idLiveOption", timeout=8000)
                dbg("radio checked")
            except Exception as e:
                dbg(f"radio err {e}")
            time.sleep(2)
            # 填前缀输入框（AddAssocId 表单里可见 text 输入）
            filled = False
            try:
                inp = page.locator('input[type=text]:not([type=hidden]):visible').first
                inp.fill(prefix, timeout=10000)
                filled = True
                dbg(f"prefix filled: {prefix}")
            except Exception as e:
                dbg(f"prefix err {e}")
            if not filled:
                return False, "找不到前缀输入框"
            time.sleep(1)
            try:
                page.locator('button[type=submit], input[type=submit]').first.click()
                dbg("submit clicked")
                time.sleep(12)
                continue
            except Exception as e:
                dbg(f"submit err {e}")
                return False, f"提交失败: {str(e)[:80]}"
        # 中途又被安全验证拦截（创建别名也可能触发）——检测用 id/name 语言无关
        if ("Enter your code" in body or "Verify your email" in body
                or "codeEntry" in page.content() or "proof-confirmation-email-input" in page.content()):
            dbg("中途安全验证")
            lock_fd = flock_utils.acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
            if not lock_fd:
                dbg("中途安全验证恢复邮箱锁超时")
                continue
            try:
                # 进入验证码页时取基线（过滤旧码）+ 传 last_code 防重复
                since = _get_inbox_latest_ts(recovery_email)
                code = ""
                for _ in range(14):
                    code = _read_code(last_code, since, recovery_email)
                    if code:
                        dbg("mid code obtained")
                        break
                    time.sleep(8)
                if code:
                    try:
                        _enter_code(page, code)
                    except Exception:
                        pass
            finally:
                flock_utils.release_flock(lock_fd)
            continue
        time.sleep(4)
    return False, "重试耗尽"


def create_alias(email: str, password: str, prefix: str = "", timeout: int = 420) -> tuple[bool, str, str]:
    """为一个微软账号创建 1 个别名。自动切换代理直到连通。

    Returns: (ok, alias_or_err, detail)
    """
    prefix = prefix or gen_alias_prefix(email)
    last_err = ""
    for proxy in PROXIES:
        p = browser = ctx = None
        try:
            p, browser, ctx = _launch(proxy, email)
            page = ctx.new_page()
            page.goto("https://account.live.com/names/manage", timeout=60000)
            time.sleep(5)

            if not _handle_login_and_security(page, email, password):
                if not _handle_login_and_security(page, email, password):
                    try:
                        body = page.inner_text("body")[:120]
                    except Exception:
                        body = ""
                    raise RuntimeError(f"登录/安全验证未完成({proxy}): {body}")

            ok, result = _create_alias_on_page(page, prefix, email)
            return ok, result, result
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:150]}"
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
    # 测试: python3 ms_autobot.py "邮箱" "密码"
    email = sys.argv[1] if len(sys.argv) > 1 else "shhxdo6759@outlook.com"
    pwd = sys.argv[2] if len(sys.argv) > 2 else "rwgj1211"
    ok, alias, msg = create_alias(email, pwd)
    print(f"RESULT ok={ok} alias={alias}")
    print(f"DETAIL {msg}")
