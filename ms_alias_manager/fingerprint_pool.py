#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""浏览器指纹池 v2（真实基线方案）。

v1 教训：伪造 Chrome 120-126 UA 但运行 Chromium 153，sec-ch-ua 报 153 → UA↔CH 矛盾，
站点一眼识别自动化；macOS UA 伪造 Apple vendor 同样矛盾（Chromium 永远报 Google Inc.）。
实测 3 个恢复邮箱连续被风控与此直接相关。

v2 原则：**用真实值，不伪造**。
- UA 基线 = 运行 Chromium 的真实 UA（有头模式 Xvfb 下无 HeadlessChrome 标记）
- navigator.vendor = Google Inc.（真实 Chromium）
- deviceMemory 保留真实（Chromium 暴露 4/8）
- 多样化只改：视口 / locale / 时区（按代理出口国家联动）/ Accept-Language 队列
- 同账号稳定指纹（首次生成落库，后续读取）
"""
import hashlib
import json
import os
import random

# ── 真实 Chromium UA 基线（有头模式实测）──
# 有头: Mozilla/5.0 (X11; Ubuntu; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36
# headless: ... HeadlessChrome/153.0.0.0 ... （必须用有头模式消除）
REAL_UA = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"

# 视口池（真实常见尺寸）
VIEWPORTS = [
    {"width": 1920, "height": 1080},
    {"width": 1536, "height": 864},
    {"width": 1440, "height": 900},
    {"width": 1366, "height": 768},
    {"width": 1280, "height": 800},
    {"width": 1600, "height": 900},
    {"width": 1280, "height": 720},
]

# ── 代理出口国家 → locale/时区/Accept-Language 联动表 ──
# 按代理出口国家（可由 exit_ip 查询得到）选择自然组合
_COUNTRY_PROFILES = {
    "US": {"locale": "en-US", "timezones": ["America/New_York", "America/Chicago", "America/Los_Angeles"], "languages": [["en-US", "en"], ["en-US", "en", "es"]], "weight": 1.0},
    "SG": {"locale": "en-SG", "timezones": ["Asia/Singapore"], "languages": [["en-SG", "en", "zh-CN"], ["en-SG", "en"]], "weight": 0.4},
    "GB": {"locale": "en-GB", "timezones": ["Europe/London"], "languages": [["en-GB", "en", "en-US"], ["en-GB", "en"]], "weight": 0.8},
    "DE": {"locale": "de-DE", "timezones": ["Europe/Berlin"], "languages": [["de-DE", "de", "en-US", "en"], ["de-DE", "en-US", "en"]], "weight": 0.6},
    "JP": {"locale": "ja-JP", "timezones": ["Asia/Tokyo"], "languages": [["ja-JP", "ja", "en-US", "en"]], "weight": 0.2},
    "FR": {"locale": "fr-FR", "timezones": ["Europe/Paris"], "languages": [["fr-FR", "fr", "en-US", "en"]], "weight": 0.4},
    "NL": {"locale": "nl-NL", "timezones": ["Europe/Amsterdam"], "languages": [["nl-NL", "nl", "en-US", "en"]], "weight": 0.3},
    "CA": {"locale": "en-CA", "timezones": ["America/Toronto", "America/Vancouver"], "languages": [["en-CA", "en", "fr-CA"], ["en-CA", "en"]], "weight": 0.5},
    "AU": {"locale": "en-AU", "timezones": ["Australia/Sydney", "Australia/Melbourne"], "languages": [["en-AU", "en", "en-US"], ["en-AU", "en"]], "weight": 0.5},
    "IN": {"locale": "en-IN", "timezones": ["Asia/Kolkata"], "languages": [["en-IN", "en", "hi"], ["en-IN", "en"]], "weight": 0.3},
    "KR": {"locale": "ko-KR", "timezones": ["Asia/Seoul"], "languages": [["ko-KR", "ko", "en-US", "en"]], "weight": 0.2},
    "BR": {"locale": "pt-BR", "timezones": ["America/Sao_Paulo"], "languages": [["pt-BR", "pt", "en-US", "en"]], "weight": 0.2},
}

_DEFAULT_PROFILE = {"locale": "en-US", "timezones": ["UTC"], "languages": [["en-US", "en"]], "weight": 1.0}

# 持久化指纹库（账号 → 指纹 dict）
_STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".fingerprints")
_STATE_FILE = os.path.join(_STATE_DIR, "assigned.json")


def _load_state() -> dict:
    try:
        with open(_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(_STATE_DIR, exist_ok=True)
        with open(_STATE_FILE, "w") as f:
            json.dump(state, f, ensure_ascii=False)
    except Exception:
        pass


def _country_for_proxy(exit_country: str = "") -> str:
    """按代理出口国家选择画像；未知/空则随机选常见国家。"""
    if exit_country and exit_country.upper() in _COUNTRY_PROFILES:
        return exit_country.upper()
    # 空/未知：按权重随机（US/GB/CA/AU 为主）
    choices = [c for c, p in _COUNTRY_PROFILES.items() for _ in range(int(p["weight"] * 10))]
    return random.choice(choices) if choices else "US"


def pick_fingerprint(email: str, exit_country: str = "") -> dict:
    """按邮箱稳定分配一组真实基线指纹（同账号永远同指纹）。

    首次生成并落库，后续读取同一份；多样化只改视口/locale/时区/languages，
    UA/vendor/deviceMemory 保持真实 Chromium 基线。
    """
    state = _load_state()
    if email and email in state:
        return state[email]

    country = _country_for_proxy(exit_country)
    prof = _COUNTRY_PROFILES.get(country, _DEFAULT_PROFILE)

    h = int(hashlib.md5((email or "default").encode()).hexdigest()[:8], 16)
    rng = random.Random(h)

    fp = {
        "ua": REAL_UA,
        "viewport": VIEWPORTS[h % len(VIEWPORTS)],
        "locale": prof["locale"],
        "timezone": rng.choice(prof["timezones"]),
        "languages": rng.choice(prof["languages"]),
        # 真实 Chromium 硬件值（不伪造）
        "navigator_platform": "Linux x86_64",
        "navigator_vendor": "Google Inc.",
        "hardware_concurrency": 4,
        "device_memory": 8,
        "max_touch_points": 0,
        "device_pixel_ratio": 1.0,
        "country": country,
    }
    if email:
        state[email] = fp
        _save_state(state)
    return fp


def make_init_script(fp: dict) -> str:
    """生成注入脚本：仅统一 navigator 硬件值与真实基线一致（最小注入）。

    v1 教训：不要覆盖 UA/vendor 为伪造值；这里只保证 headless 下 navigator 与
    有头真实浏览器一致（platform/vendor/hardwareConcurrency/deviceMemory/maxTouchPoints）。
    UA 本身的 HeadlessChrome 标记由「Xvfb 有头模式」消除，不靠脚本。
    """
    dm = fp.get("device_memory")
    dm_js = f"Object.defineProperty(navigator, 'deviceMemory', {{get: () => {dm}}});" if dm is not None else \
        "Object.defineProperty(navigator, 'deviceMemory', {get: () => undefined});"
    return f"""
(() => {{
  const nav = {{
    platform: {json.dumps(fp.get('navigator_platform', 'Linux x86_64'))},
    vendor: {json.dumps(fp.get('navigator_vendor', 'Google Inc.'))},
    hardwareConcurrency: {int(fp.get('hardware_concurrency', 4))},
    maxTouchPoints: {int(fp.get('max_touch_points', 0))},
  }};
  Object.defineProperty(navigator, 'platform', {{get: () => nav.platform}});
  Object.defineProperty(navigator, 'vendor', {{get: () => nav.vendor}});
  Object.defineProperty(navigator, 'hardwareConcurrency', {{get: () => nav.hardwareConcurrency}});
  Object.defineProperty(navigator, 'maxTouchPoints', {{get: () => nav.maxTouchPoints}});
  {dm_js}
  Object.defineProperty(window, 'devicePixelRatio', {{get: () => {float(fp.get('device_pixel_ratio', 1.0))}}});
}})();
"""


def context_kwargs(fp: dict) -> dict:
    """生成 Playwright new_context 参数。"""
    kw = {
        "user_agent": fp["ua"],
        "viewport": fp["viewport"],
        "locale": fp["locale"],
    }
    if fp.get("timezone"):
        kw["timezone_id"] = fp["timezone"]
    if fp.get("languages"):
        # Playwright locale 已控制 navigator.languages 单值；多语言队列通过 extra headers 可控
        kw["locale"] = fp["languages"][0]
    return kw