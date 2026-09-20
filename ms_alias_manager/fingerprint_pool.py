#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""浏览器指纹池（参考 gpt-outlook-register/fingerprint.py 思路增强）。

每个微软账号分配一组**稳定且一致**的指纹（UA/视口/locale/时区/硬件画像），
避免全部账号用同一固定指纹被微软风控识别为"同一设备批量操作"。

关键：硬件画像（navigator.platform/vendor/hardwareConcurrency/deviceMemory/
maxTouchPoints/devicePixelRatio）必须与 UA 的浏览器家族一致——
UA 说 Windows Chrome 但 navigator 报 MacIntel 是风控直接识别点。

用法:
    from fingerprint_pool import pick_fingerprint, make_init_script
    fp = pick_fingerprint("account@outlook.com")
    ctx = browser.new_context(user_agent=fp["ua"], viewport=fp["viewport"],
                              locale=fp["locale"], timezone_id=fp["timezone"])
    ctx.add_init_script(make_init_script(fp))   # 注入 navigator 硬件一致性
"""
import hashlib

# ── 硬件画像（按浏览器家族绑定 navigator 一致性）──
_HARDWARE_PROFILES = {
    "windows": {
        "navigator_platform": "Win32",
        "navigator_vendor": "Google Inc.",
        "hardware_concurrency": [4, 6, 8, 12, 16, 24],
        "device_memory": [4, 8],
        "max_touch_points": [0],
        "device_pixel_ratio": [1.0, 1.25, 1.5],
    },
    "mac": {
        "navigator_platform": "MacIntel",
        "navigator_vendor": "Apple Computer, Inc.",
        "hardware_concurrency": [8, 10, 12, 16],
        "device_memory": [None],
        "max_touch_points": [0],
        "device_pixel_ratio": [2.0],
    },
    "linux": {
        "navigator_platform": "Linux x86_64",
        "navigator_vendor": "Google Inc.",
        "hardware_concurrency": [4, 8, 12, 16],
        "device_memory": [4, 8],
        "max_touch_points": [0],
        "device_pixel_ratio": [1.0],
    },
}

# 指纹池：10 组不同 UA + 视口 + 语言 + 时区 + 家族
_FP = [
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
     "viewport": {"width": 1920, "height": 1080}, "locale": "en-US", "timezone": "America/New_York", "family": "windows"},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
     "viewport": {"width": 1536, "height": 864}, "locale": "en-GB", "timezone": "Europe/London", "family": "windows"},
    {"ua": "Mozilla/5.0 (Windows NT 11.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
     "viewport": {"width": 1440, "height": 900}, "locale": "en-US", "timezone": "America/Los_Angeles", "family": "windows"},
    {"ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
     "viewport": {"width": 1512, "height": 982}, "locale": "en-AU", "timezone": "Australia/Sydney", "family": "mac"},
    {"ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
     "viewport": {"width": 1280, "height": 800}, "locale": "en-CA", "timezone": "America/Toronto", "family": "mac"},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
     "viewport": {"width": 1600, "height": 900}, "locale": "en-US", "timezone": "America/Chicago", "family": "windows"},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
     "viewport": {"width": 1366, "height": 768}, "locale": "en-GB", "timezone": "Europe/Berlin", "family": "windows"},
    {"ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
     "viewport": {"width": 1920, "height": 1080}, "locale": "en-US", "timezone": "Asia/Singapore", "family": "linux"},
    {"ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
     "viewport": {"width": 1440, "height": 900}, "locale": "en-NZ", "timezone": "Pacific/Auckland", "family": "mac"},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
     "viewport": {"width": 1280, "height": 720}, "locale": "en-IE", "timezone": "Europe/Dublin", "family": "windows"},
]


def pick_fingerprint(email: str) -> dict:
    """按邮箱稳定分配一组指纹（同账号永远同指纹，不同账号尽量不同）。"""
    h = int(hashlib.md5((email or "default").encode()).hexdigest()[:8], 16)
    fp = dict(_FP[h % len(_FP)])
    # 按家族补硬件画像：用账号 hash 在候选里选一个固定值
    prof = _HARDWARE_PROFILES[fp["family"]]
    fp["navigator_platform"] = prof["navigator_platform"]
    fp["navigator_vendor"] = prof["navigator_vendor"]
    fp["hardware_concurrency"] = prof["hardware_concurrency"][
        (h >> 8) % len(prof["hardware_concurrency"])]
    fp["device_memory"] = prof["device_memory"][
        (h >> 12) % len(prof["device_memory"])]
    fp["max_touch_points"] = prof["max_touch_points"][
        (h >> 16) % len(prof["max_touch_points"])]
    fp["device_pixel_ratio"] = prof["device_pixel_ratio"][
        (h >> 20) % len(prof["device_pixel_ratio"])]
    return fp


def make_init_script(fp: dict) -> str:
    """生成注入脚本：统一 navigator 硬件画像与 UA 一致（防指纹不一致被风控）。"""
    # deviceMemory 是只读属性，用 Object.defineProperty 覆盖
    dm = fp.get("device_memory")
    dm_js = f"Object.defineProperty(navigator, 'deviceMemory', {{get: () => {dm}}});" if dm else \
        "Object.defineProperty(navigator, 'deviceMemory', {get: () => undefined});"
    return f"""
(() => {{
  const nav = {{
    platform: {json_dumps(fp.get('navigator_platform', 'Win32'))},
    vendor: {json_dumps(fp.get('navigator_vendor', 'Google Inc.'))},
    hardwareConcurrency: {int(fp.get('hardware_concurrency', 8))},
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


def json_dumps(v):
    import json
    return json.dumps(str(v))