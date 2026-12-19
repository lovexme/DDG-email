#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
duck_pool.py — DuckDuckGo Email Protection 邮箱池自动化
=========================================================
自动注册 DDG Email Protection 账号（CF Worker / Outlook / Hotmail / iCloud 隐藏邮箱做绑定邮箱）+ 生成 @duck.com 私密地址池。

流程（每账号）:
  1. dry_run 预检 user/email
  2. POST /api/auth/signup  → 触发 rc 鸭子 captcha
  3. 下载 9 张 tile → 视觉识别判定鸭子 → 提交 ca/cp → status=created
  4. 轮询收件箱拿确认邮件 → 提取 OTP passphrase
  5. GET /api/email/verify?otp=..&user=.. → token
  6. GET /api/email/dashboard → access_token（长期）
  7. POST /api/email/addresses 批量生成私密地址 → 存 SQLite

关键事实:
  - 每日每账号私密地址上限 30 个
  - 一个转发邮箱只能绑一个 DDG 账号
  - signup 必须浏览器 UA（Android UA → signup_ua_blocked）
  - dry_run 与 signup 必须在同一出口 IP 连续执行（换 IP → signup_timing_notfound）

用法:
  python3 duck_pool.py register [--count N] [--proxy URL]      # 注册 N 个账号（默认1）
  python3 duck_pool.py addresses --user <username> [--count N] # 给某账号生成 N 个地址（默认5）
  python3 duck_pool.py accounts                                 # 列出账号
  python3 duck_pool.py list [--limit N] [--unused]              # 列出地址池
  python3 duck_pool.py export [--path out.csv]                  # 导出未用地址 CSV
"""
from __future__ import annotations

import argparse
import base64
import contextlib
from contextlib import contextmanager
import hashlib
import json
import logging
import math
import os
import random
import re
import sqlite3
import string
import sys
import threading
import time
import urllib.request
import urllib.parse
from datetime import datetime
from typing import Optional

# ---------- 日志 ----------

logger = logging.getLogger("duck_pool")

# 2026-10-08（中危修复）：日志脱敏——任何 'Bearer xxx' 一律替换为 'Bearer ***'
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]+", re.I)


class _RedactFilter(logging.Filter):
    def filter(self, record):
        try:
            msg = record.getMessage()
            if "earer" in msg:
                record.msg = _BEARER_RE.sub(r"\1***", msg)
                record.args = ()
        except Exception:
            pass
        return True


logger.addFilter(_RedactFilter())


def setup_logging(level: int = logging.INFO) -> None:
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S"))
    logger.addHandler(handler)
    logger.setLevel(level)


# ---------- 常量 ----------

BASE = "https://quack.duckduckgo.com"
API_AUTH = BASE + "/api/auth"
API_EMAIL = BASE + "/api/email"
PROXY_DEFAULT = "http://127.0.0.1:7890"
# 地址健康检查：错误响应 30 分钟后重查，正常结论缓存 12 小时。
_ERR_RECHECK_TTL = 1800
_HEALTH_TTL = 43200
UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/151.0.0.0 Mobile Safari/537.36")
# DuckDuckGo 官方浏览器 Android UA（2026-09-16 实测：DDG 风控对本 UA 放行，
# 而 Windows Chrome UA + 无 impersonate 触发 ERR_BN_LIMIT 418）
# 2026-09-25：指纹随机化后 UA 必须与 impersonate 联动（UA↔指纹矛盾会被风控识别）。
# _HTTP 内用 self._ua；全局 UA 保留给非注册路径（面板/收信等）。


def _ua_for(imp: str) -> str:
    """按 impersonate 指纹生成匹配 UA（Windows/Mac 桌面，不用 Android 旧 UA）。"""
    try:
        if imp == "chrome_android":
            # 移动 Chrome TLS 指纹必须配 Android Chrome UA（DDG 官方默认 UA 放行）
            return UA
        if imp.startswith("chrome"):
            ver = imp.replace("chrome", "")
            return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    f"(KHTML, like Gecko) Chrome/{ver}.0.0.0 Safari/537.36")
        if imp.startswith("firefox"):
            ver = imp.replace("firefox", "")
            return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{ver}.0) "
                    f"Gecko/20100101 Firefox/{ver}.0")
        if imp.startswith("edge"):
            ver = imp.replace("edge", "")
            main = int(ver) if ver.isdigit() else 101
            return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    f"(KHTML, like Gecko) Chrome/{main}.0.0.0 Safari/537.36 Edg/{ver}.0")
        if imp.startswith("safari"):
            ver = imp.replace("safari", "").replace("_", ".").rstrip(".")
            return (f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                    f"(KHTML, like Gecko) Version/{ver} Safari/605.1.15")
    except Exception:
        pass
    return UA
# ── 可部署配置：全部支持环境变量覆盖（一键部署时在 .env / systemd 里指定）──
VISION_BASE_DEF = os.environ.get("VISION_BASE", "http://127.0.0.1:3000/v1")
VISION_MODEL_DEF = os.environ.get("VISION_MODEL", "vision-3.0-flash")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_pool.db")

# Cloudflare 域名邮箱（自建 worker，稳定可控）
CF_API_URL = os.environ.get("CF_API_URL", "https://cf-temp-mail.example.workers.dev")
CF_ADMIN_TOKEN = os.environ.get("CF_ADMIN_TOKEN", "cfadmin")
# 2026-09-27：默认域名对齐实际验证过的绑定池，避免无配置时新绑定邮箱导致 DDG 静默拒发。
CF_DOMAIN = os.environ.get("CF_DOMAIN", "example.com")
CF_PROXY = os.environ.get("CF_PROXY", "socks5h://127.0.0.1:1081")  # 默认出口代理（按部署环境调整）


def _cf_domain_list() -> set[str]:
    """返回 CF 自建域集合（小写，无 @ 前缀），供迁移/提号兜底使用。"""
    try:
        import json as _json
        import os as _os
        s = {}
        with open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                                "duck_webui.json")) as f:
            s = _json.load(f)
        cfg = {
            "domain": _os.environ.get("CF_DOMAIN") or s.get("cf_domain") or CF_DOMAIN,
            "domains": _os.environ.get("CF_DOMAINS") or s.get("cf_domains") or "",
        }
    except Exception:
        cfg = {"domain": CF_DOMAIN, "domains": ""}
    domains = {d.strip().lower().lstrip("@") for d in
               str(cfg.get("domains") or "").split(",") if d.strip()}
    domains.add(str(cfg.get("domain") or "").lower().lstrip("@"))
    domains.discard("")
    return domains


def _cf_domain_match(email: str) -> bool:
    """判断邮箱是否为 CF 自建域绑定（配置 cf_domain 可扩展）。

    2026-09-29：cf_register 产号不写 attempts 表，迁移回填曾把 CF 绑定误标
    legacy_unknown+retired，导致 GPT duck provider 收信走 fmail 永久超时。
    """
    dom = (email or "").split("@")[-1].lower()
    if not dom:
        return False
    return dom in _cf_domain_list()
CF_SMTP_SUBJECT = "Confirm your forwarding address"

# Hotmail 号池（2026-09-27 新增，替代 fmail/Temp-Mail）：hotmail 专属域。
# 注意：outlook.com/live.com/msn.com 归 outlook 池（不在此集合），
# 否则 outlook 源排除 hotmail 域后会被掏空（实测用户 10 个号全是 outlook.com 域）。
HOTMAIL_DOMAINS = {
    "hotmail.com", "hotmail.co.uk", "hotmail.fr", "hotmail.de",
    "hotmail.es", "hotmail.it", "hotmail.com.br", "hotmail.com.ar",
}
# 微软消费者域全集（outlook 池 = 全集 - HOTMAIL_DOMAINS）。注册时 outlook 源排除 hotmail 域，池隔离。
OUTLOOK_ALL_DOMAINS = HOTMAIL_DOMAINS | {
    "outlook.com", "outlook.co.uk", "outlook.fr", "outlook.de",
    "outlook.es", "outlook.it", "outlook.com.br",
    "live.com", "live.fr", "live.de", "msn.com",
}

# iCloud 隐藏邮箱号池（2026-09-27 新增，替代 fmail/Temp-Mail）：
# 一号一链接中转取件。alias@icloud.com----https://relay.example/messages/TOKEN/alias%40icloud.com
ICLOUD_DOMAINS = {"icloud.com", "me.com", "mac.com", "privaterelay.appleid.com"}

# Outlook 号池（绑定邮箱方案：邮箱----密码----client_id----refresh_token）
OUTLOOK_IMAP_SERVERS = ["outlook.live.com", "outlook.office365.com"]
OUTLOOK_TOKEN_ENDPOINTS = [
    "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
    "https://login.live.com/oauth20_token.srf",
    "https://login.microsoftonline.com/common/oauth2/v2.0/token",
]
OUTLOOK_IMAP_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
OUTLOOK_GRAPH_SCOPE = "https://graph.microsoft.com/.default"
# 2026-10-05：新批 hotmail 只授权了 Mail.Read（graph/.default 恒 AADSTS90023），
# Mail.Read scope 换的 token 同样能读 graph mailFolders —— 作为降级 scope。
OUTLOOK_MAILREAD_SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"

# 注册状态机参数
ATTEMPT_MAX_RETRY = 3          # 半成品最大恢复次数
ATTEMPT_HALF_LIFE_SEC = 3600   # 半成品超过 1 小时直接放弃（OTP 可能过期）
ATTEMPT_RECOVER_LEASE_SEC = 1800  # recovering 租约超时（秒）：worker 崩溃遗留自动回收重新可认领
DAILY_ADDR_LIMIT = 20          # 单母号每日子号上限（实测 2026-09 封顶 20）

# 验证码样本收集（本地训鸭子二分类模型用）
SAMPLE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")

# tid 判定知识库：跨挑战累积投票，tile 复用直接命中，准确率随样本增长
_TID_KB_PATH = os.path.join(SAMPLE_DIR, "tid_kb.json")
_TID_KB_LOCK = threading.Lock()
_SAMPLE_LOCK = threading.Lock()  # 2026-10-08（批 C）：保护 labels.json 读-改-写（锁序：_SAMPLE_LOCK → _TID_KB_LOCK）


def _atomic_write_json(path: str, obj) -> None:
    """原子写 JSON：tmp + os.replace，崩溃/并发读不会看到半截文件。
    2026-10-08（复审修复）：异常时清理临时文件（try/finally）。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass
        raise


# ---------- 配置读取（视觉网关：面板 duck_webui.json 优先，环境变量/默认兜底） ----------

_VISION_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_webui.json")

def _vision_cfg() -> dict:
    """面板视觉网关配置（实时读取，改动即时生效；异常时返回空 = 用代码默认）。"""
    try:
        with open(_VISION_CFG_PATH) as f:
            v = (json.load(f).get("vision") or {})
        return {k: str(v.get(k) or "").strip() for k in ("base", "model", "api_key")}
    except Exception:
        return {"base": "", "model": "", "api_key": ""}

def _vision_base() -> str:
    return _vision_cfg()["base"] or VISION_BASE_DEF

def _vision_model() -> str:
    return _vision_cfg()["model"] or VISION_MODEL_DEF

def _vision_key() -> str:
    # 视觉识别网关密钥：优先面板配置（duck_webui.json），未填时读环境变量 VISION_API_KEY
    vk = _vision_cfg()["api_key"]
    if vk:
        return vk
    env_key = os.environ.get("VISION_API_KEY", "").strip()
    if env_key:
        return env_key
    # 无密钥时使用占位（面板不配置视觉网关时，验证码识别功能不可用，其余功能正常）
    return ""


# ---------- 网络层（curl_cffi，支持 http / socks5h 代理） ----------

_SUPP_FP_CACHE: Optional[set] = None
_CC_FUSE = 0
_CC_FUSE_UNTIL = 0.0
_CC_LAST_LOG = 0.0
_CC_FUSE_LOCK = threading.Lock()


def _curl_cffi_supported_fps(fps: set) -> set:
    """试建 Session 过滤当前 curl_cffi 实际支持的 impersonate 目标（结果模块级缓存）。

    2026-10-03：0.15.0 无 get_supported_impersonate_targets() 且白名单含 firefox104
    等旧版指纹 → Session 初始化失败 → dry_run 重试浪费。构造不联网，毫秒级，只算一次。
    探测失败时保守返回全量（保持旧行为）。
    """
    global _SUPP_FP_CACHE
    if _SUPP_FP_CACHE is None:
        cache: set = set()
        try:
            from curl_cffi import requests as _cr
            for fp in fps:
                try:
                    _cr.Session(impersonate=fp).close()
                    cache.add(fp)
                except Exception:
                    pass
        except Exception:
            cache = set(fps)
        _SUPP_FP_CACHE = cache
    return _SUPP_FP_CACHE or set(fps)


class _HTTP:
    """统一请求封装。优先 curl_cffi（支持 socks5h），回退 urllib。

    imp 参数：指定固定 TLS 指纹（母号绑定时用），None/非法时按 DUCK_FINGERPRINTS 随机。
    """

    def __init__(self, proxy: str, imp: Optional[str] = None, ja3: Optional[str] = None,
                 akamai: Optional[str] = None):
        global _CC_FUSE, _CC_FUSE_UNTIL, _CC_LAST_LOG
        self.proxy = proxy
        self._cc = None
        self._ua = UA
        self._imp = imp  # 2026-10-08（复审修复）：提前设，熔断分支 return 后子号指纹绑定不丢
        with _CC_FUSE_LOCK:
            if _CC_FUSE_UNTIL > time.time():
                self._opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
                return
        try:
            import curl_cffi.requests as cr
            # 2026-09-16 修复：必须 impersonate（真实 Chrome TLS 指纹），否则 DDG
            # 风控 dry_run 直接 418 ERR_BN_LIMIT（curl 原生 JA3 指纹 = bot 特征）
            # 2026-09-25 修复：DDG 按指纹累计标记——同指纹注册 ~850 个后 418 ERR_BN_LIMIT，
            # 随机换指纹（chrome 系/firefox/edge/safari）即恢复 200。每号随机选一个。
            # 2026-09-27：白名单校验 DUCK_FINGERPRINTS，非法值丢弃，空列表回退默认。
            # 2026-09-27b：imp 参数支持母号指纹绑定——子号生成复用母号注册指纹。
            _SUPPORTED_FP = {
                # 2026-10-03：收窄到 curl_cffi 0.15.0 实测支持的子集（试建探明 35 个，
                # 白名单∩支持 = 21 个）。firefox104 等旧版指纹创建不报错、请求时报错
                # "Impersonating X is not supported" → dry_run 重试浪费，已剔除。
                "chrome99", "chrome100", "chrome101", "chrome104", "chrome107",
                "chrome110", "chrome116", "chrome119", "chrome120", "chrome123",
                "chrome124", "chrome131", "chrome136",
                "firefox133",
                "edge99", "edge101",
                "safari15_3", "safari15_5", "safari17_0", "safari18_0",
                "chrome_android",
            }
            # 2026-10-03：运行时裁剪到当前 curl_cffi 实际支持的 impersonate 目标，
            # 避免随机选中旧版才有的指纹（如 firefox104）→ Session 初始化失败→ dry_run 重试浪费。
            _supp_now = _curl_cffi_supported_fps(_SUPPORTED_FP)
            if _supp_now:
                _SUPPORTED_FP = {fp for fp in _SUPPORTED_FP if fp in _supp_now} or _SUPPORTED_FP
            _FP_RAW = os.environ.get(
                "DUCK_FINGERPRINTS",
                "chrome99,chrome100,chrome101,chrome104,chrome107,chrome110,chrome116,"
                "chrome119,chrome120,chrome123,chrome124,chrome126,chrome127,chrome128,"
                "chrome131,chrome133,chrome136,chrome137,chrome138,chrome141,"
                "firefox99,firefox100,firefox101,firefox102,firefox104,firefox105,"
                "firefox106,firefox108,firefox109,firefox110,firefox117,firefox120,"
                "firefox123,firefox128,firefox133,firefox136,"
                "edge99,edge101,edge122,edge127,edge131,"
                "safari15_3,safari15_5,safari17_0,safari17_2,safari17_4_1,safari18_0,safari18_1,"
                "chrome_android",
            )
            _FP = [x.strip() for x in _FP_RAW.split(",") if x.strip() and x.strip() in _SUPPORTED_FP]
            if not _FP:
                _FP = sorted(_SUPPORTED_FP)
                logger.warning("[fp] DUCK_FINGERPRINTS 无效或为空，回退默认白名单")
            try:
                if ja3:
                    # 2026-09-28 自定义 JA3：不克隆公开指纹（已在 DDG 黑名单），
                    # 用浏览器合理变体。akamai 可配 h2 指纹，缺省时同上可能暴露 curl h2。
                    self._imp = "custom-ja3"
                    self._cc = cr.Session(ja3=ja3, akamai=akamai) if akamai else cr.Session(ja3=ja3)
                elif imp and imp in _SUPPORTED_FP:
                    self._imp = imp   # 母号绑定：固定使用注册指纹
                    self._cc = cr.Session(impersonate=imp)
                elif imp:
                    logger.warning("[fp] 指定指纹 %s 不在白名单，回退随机", imp)
                    self._imp = random.choice(_FP)
                    self._cc = cr.Session(impersonate=self._imp)
                else:
                    self._imp = random.choice(_FP)
                    self._cc = cr.Session(impersonate=self._imp)
            except Exception:
                try:
                    self._imp = "chrome124"
                    self._cc = cr.Session(impersonate="chrome124")
                except Exception:
                    self._imp = "chrome120"
                    self._cc = cr.Session(impersonate="chrome120")
            if ja3:
                # 自定义 JA3 配 Chrome 桌面 UA（UA↔TLS 一致性）
                self._ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
            else:
                self._ua = _ua_for(self._imp)
            if proxy:
                self._cc.proxies = {
                    "http": proxy.replace("socks5://", "socks5h://"),
                    "https": proxy.replace("socks5://", "socks5h://"),
                }
            with _CC_FUSE_LOCK:
                _CC_FUSE = 0
                _CC_FUSE_UNTIL = 0.0
        except Exception as e:
            with _CC_FUSE_LOCK:
                _CC_FUSE += 1
                if _CC_FUSE >= 5:
                    _CC_FUSE_UNTIL = time.time() + min(3600, 10 * (6 ** min((_CC_FUSE // 5) - 1, 3)))
                _cc_should_log = time.time() - _CC_LAST_LOG >= 60
                if _cc_should_log:
                    _CC_LAST_LOG = time.time()
            if _cc_should_log:
                logger.warning("[http] curl_cffi 初始化失败，回退 urllib（无 TLS 指纹，UA 固定 Android）: %s", e)
            self._cc = None
        self._opener = None
        if self._cc is None:
            self._opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )

    def close(self):
        try:
            if self._cc is not None:
                self._cc.close()
        except Exception:
            pass

    def req(self, url: str, method: str = "GET", body: object = None,
            headers: Optional[dict] = None, timeout: int = 30, retries: int = 2) -> tuple[int, dict]:
        """统一请求。网络层错误（status 0，curl 97/28/35 等链路抖动）自动重试。

        2026-09-28：默认出口代理间歇抖动，产号/建号
        链路常撞抖动窗口白烧注册机会。只重试网络层错误，4xx/5xx 业务错误不重试。
        """
        last: tuple = (0, {"err": "no attempt"})
        for _attempt in range(retries + 1):
            last = self._req_once(url, method, body, headers, timeout)
            if last[0] != 0:
                return last
            if _attempt < retries:
                time.sleep(2)
        return last

    def _req_once(self, url: str, method: str = "GET", body: object = None,
                  headers: Optional[dict] = None, timeout: int = 30) -> tuple[int, dict]:
        h = {"User-Agent": getattr(self, "_ua", UA), "Accept": "application/json"}
        if headers:
            h.update(headers)
        if self._cc is not None:
            try:
                if body is not None and not isinstance(body, bytes):
                    body = body.encode()
                r = self._cc.request(method, url, data=body, headers=h, timeout=timeout)
                raw = r.content
                try:
                    return r.status_code, json.loads(raw.decode("utf-8"))
                except Exception:
                    return r.status_code, {"raw": raw.decode("utf-8", "ignore")[:500]}
            except Exception as e:
                return 0, {"err": str(e)[:300]}
        # urllib 回退
        data = body if isinstance(body, bytes) or body is None else body.encode()
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                try:
                    return resp.status, json.loads(raw.decode("utf-8"))
                except Exception:
                    return resp.status, {"raw": raw.decode("utf-8", "ignore")[:500]}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "ignore")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"raw": raw[:500]}
        except Exception as e:
            return 0, {"err": str(e)[:300]}

    def get_bin(self, url: str, timeout: int = 30, retries: int = 2) -> bytes:
        """下载二进制（验证码图片等）。网络抖动自动重试。"""
        last_err: Optional[Exception] = None
        for _attempt in range(retries + 1):
            try:
                if self._cc is not None:
                    r = self._cc.get(url, headers={"User-Agent": getattr(self, "_ua", UA)}, timeout=timeout)
                    return r.content
                req = urllib.request.Request(url, headers={"User-Agent": getattr(self, "_ua", UA)})
                with self._opener.open(req, timeout=timeout) as resp:
                    return resp.read()
            except Exception as e:
                last_err = e
                if _attempt < retries:
                    time.sleep(2)
        raise last_err if last_err else RuntimeError("download failed")


# ---------- 数据库（线程级连接复用 + WAL） ----------

_conn_local = threading.local()


def _secure_db_files() -> None:
    """DB 含明文凭据：主库/WAL/SHM 一律 0600，目录 0700（尽力而为，失败只告警）。"""
    try:
        os.chmod(os.path.dirname(os.path.abspath(DB_PATH)), 0o700)
    except OSError as e:
        try:
            logger.warning("chmod db dir failed: %s", e)
        except Exception:
            pass
    for suffix in ("", "-wal", "-shm"):
        p = DB_PATH + suffix
        try:
            if os.path.exists(p):
                os.chmod(p, 0o600)
        except OSError as e:
            try:
                logger.warning("chmod %s failed: %s", p, e)
            except Exception:
                pass


def _db() -> sqlite3.Connection:
    """线程/进程级连接复用。若连接已被调用方关闭（如 webui 旧代码的 conn.close()），
    自动重建——防御性设计，不要求调用方配合。

    2026-10-08（批 A，6 模型交叉）：缓存 (pid, conn)；fork 后子进程重建连接，
    _init_schema 成功后才会缓存（坏连接不缓存，下次调用重试）。
    """
    pid = os.getpid()
    cached: Optional[tuple[int, sqlite3.Connection]] = getattr(_conn_local, 'conn', None)
    conn: Optional[sqlite3.Connection] = None
    if cached is not None:
        c_pid, c_conn = cached
        if c_pid != pid:
            # fork 继承来的连接：子进程关闭自己的 fd 副本（不影响父进程），重建。
            _conn_local.conn = None
            try:
                c_conn.close()
            except Exception:
                pass
        else:
            try:
                c_conn.execute("SELECT 1")   # 健康检查（连接被 close 会抛异常）
                conn = c_conn
            except Exception:
                try:
                    c_conn.close()
                except Exception:
                    pass
                _conn_local.conn = None
    if conn is None:
        new_conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            try:
                new_conn.execute("PRAGMA busy_timeout=30000")
                mode = new_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    logger.warning("WAL 未生效，当前 journal_mode=%s", mode)
                new_conn.execute("PRAGMA synchronous=NORMAL")
            except Exception as e:
                try:
                    logger.warning("duck_pool PRAGMA 设置失败: %s", e)
                except Exception:
                    pass
            _init_schema(new_conn)   # 初始化成功后才缓存（坏连接不缓存）
            _secure_db_files()        # WAL 开启后 -wal/-shm 已生成，收紧权限
        except Exception:
            try:
                new_conn.close()
            except Exception:
                pass
            raise
        _conn_local.conn = (pid, new_conn)
        conn = new_conn
    return conn


def acquire_lease(op_type: str, base_email: str, owner: str, ttl: float = 900) -> str | bool:
    """Atomically acquire a cross-process operation lease; return its id or False.

    2026-10-08（中危修复）：base_email 规范化（去 +tag/小写）；已有未提交事务时
    抛错而非替调用方回滚/提交（防事务状态污染）；唯一索引兜底 IntegrityError。
    """
    import uuid
    now = time.time()
    # 2026-10-08（中危修复）：ttl 校验——NaN/inf/非正值会让 max()/比较行为不确定
    try:
        ttl = float(ttl)
    except (TypeError, ValueError):
        raise ValueError(f"invalid ttl: {ttl!r}")
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError(f"invalid ttl: {ttl!r}")
    lease_id = uuid.uuid4().hex
    base_email = _norm_base_email(base_email)
    if not base_email:
        raise ValueError("base_email 不能为空")
    conn = _db()
    if conn.in_transaction:
        raise RuntimeError("acquire_lease 不能在已有事务中调用，请先 commit/rollback")
    started = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        started = True
        # Expired active leases are no longer authoritative and may be replaced.
        conn.execute("UPDATE operations SET status='expired' "
                     "WHERE status='active' AND expires_at<=?", (now,))
        active = conn.execute(
            "SELECT id FROM operations WHERE op_type=? AND base_email=? "
            "AND status='active' AND expires_at>? LIMIT 1",
            (op_type, base_email, now)).fetchone()
        if active:
            conn.rollback()
            return False
        try:
            conn.execute("INSERT INTO operations(id,op_type,base_email,status,created_at,expires_at,owner) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (lease_id, op_type, base_email, 'active', now, now + max(float(ttl), 1), owner))
        except sqlite3.IntegrityError:
            # 唯一索引兜底：其他入口已持有 active 租约（并发竞态）
            conn.rollback()
            return False
        conn.commit()
        return lease_id
    except Exception:
        if started:
            try:
                conn.rollback()
            except Exception:
                pass
        raise


def renew_lease(lease_id: str, ttl: float = 900) -> bool:
    """心跳续期：仅 active 且未过期的租约可续；返回 False 表示租约已丢失，调用方必须中止。"""
    conn = _db()
    now = time.time()
    try:
        cur = conn.execute("UPDATE operations SET expires_at=? "
                           "WHERE id=? AND status='active' AND expires_at>?",
                           (now + max(float(ttl), 1), lease_id, now))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return cur.rowcount == 1


def assert_lease(conn, lease_id: str) -> bool:
    """在调用方的写事务内调用（先 BEGIN IMMEDIATE）：对租约行做一次空更新，
    既校验租约仍有效，又在同一事务内持锁，消除 check-then-use 的 TOCTOU。
    返回 False 时调用方应 rollback 并放弃后续写入（租约已丢失=fencing token 失效）。"""
    cur = conn.execute("UPDATE operations SET expires_at=expires_at "
                       "WHERE id=? AND status='active' AND expires_at>?",
                       (lease_id, time.time()))
    return cur.rowcount == 1


def _norm_base_email(email: str) -> str:
    """规范化 base_email：去空白、转小写、去掉本地部分的 +tag。"""
    e = (email or "").strip().lower()
    local, sep, domain = e.partition("@")
    if not sep:
        return e
    return local.split("+", 1)[0] + "@" + domain


def _ensure_lease_unique_index(conn) -> None:
    """建 active 租约唯一索引（幂等，在 schema 初始化处调用）。
    先收敛历史数据：规范化 base_email + 同一 (op_type, base_email) 多条 active 只保留 rowid 最大。"""
    rows = conn.execute("SELECT id, base_email FROM operations WHERE status='active'").fetchall()
    for rid, be in rows:
        nb = _norm_base_email(be)
        if nb != be:
            conn.execute("UPDATE operations SET base_email=? WHERE id=?", (nb, rid))
    conn.execute("UPDATE operations SET status='expired' WHERE status='active' AND rowid NOT IN "
                 "(SELECT MAX(rowid) FROM operations WHERE status='active' GROUP BY op_type, base_email)")
    try:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_operations_active "
                     "ON operations(op_type, base_email) WHERE status='active'")
    except Exception:
        try:
            logger.warning("ux_operations_active 唯一索引创建失败（忽略）")
        except Exception:
            pass


_OPS_KEEP_SEC = 7 * 86400
_PURGE_EVERY = 3600
_last_purge = 0.0


def _maybe_purge_operations(conn) -> None:
    """限频清理历史 operations（best-effort，失败不影响主流程；永不删 active）。

    2026-10-08 复审修复：DELETE 后必须 commit——否则线程级连接残留隐式事务持写锁
    （release_lease commit 之后调用本函数，不提交=污染连接）。"""
    global _last_purge
    now = time.time()
    if now - _last_purge < _PURGE_EVERY:
        return
    _last_purge = now
    try:
        conn.execute("DELETE FROM operations WHERE status!='active' AND expires_at < ?",
                     (now - _OPS_KEEP_SEC,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
            logger.warning("purge operations 失败（忽略）")
        except Exception:
            pass


def release_lease(lease_id: str) -> bool:
    """Release an active operation lease. Returns whether this call released it.

    2026-10-08（中危修复）：异常必须 rollback（防残留写锁）；返回 False 时记日志
    （租约已过期被回收/已释放，调用方应视为租约丢失）。
    """
    conn = _db()
    try:
        cur = conn.execute("UPDATE operations SET status='released', expires_at=? "
                           "WHERE id=? AND status='active'", (time.time(), lease_id))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    ok = cur.rowcount == 1
    if not ok:
        try:
            logger.warning("release_lease 未命中 active 租约: %s", lease_id)
        except Exception:
            pass
    try:
        _maybe_purge_operations(conn)
    except Exception:
        pass
    return ok


def lease_owner(lease_id: str) -> str | None:
    """Return the owner of a still-active lease, otherwise None."""
    row = _db().execute("SELECT owner FROM operations WHERE id=? AND status='active' "
                        "AND expires_at>?", (lease_id, time.time())).fetchone()
    return row[0] if row else None


_SCHEMA_VERSION = "2"  # 2026-12-12：+fail_count/cooldown_until/last_fail_at/fail_reason（地址寿命+冷却）

# 2026-12-12：在途租约 TTL（秒）。注册链路最长约 900s（batch_rotate 的 timeout），
# 超过即认为该地址早已被放弃，可重新提取，避免进程崩溃后永久占死母箱。
_LEASE_TTL = 3600


def _init_schema(conn: sqlite3.Connection) -> None:
    """幂等建表 + 一次性迁移/回填（批 A，6 模型交叉验证）。

    2026-10-08：迁移和回填只在首次执行（meta.schema_version 门控 + BEGIN IMMEDIATE
    双检），不再每次新建连接都跑，避免反复清空 outlook/icloud 健康状态；
    逐列独立迁移，一个失败不跳过后续列。
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS accounts(
        username TEXT PRIMARY KEY, email TEXT, access_token TEXT,
        personal_duck TEXT, created_at TEXT, status TEXT DEFAULT '',
        fingerprint TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS addresses(
        address TEXT PRIMARY KEY, username TEXT, created_at TEXT,
        used_for TEXT, remark TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS attempts(
        username TEXT PRIMARY KEY, email TEXT, stage TEXT, proxy TEXT,
        mail_source TEXT, retry_count INTEGER DEFAULT 0,
        created_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS outlook_accounts(
        email TEXT PRIMARY KEY, password TEXT, client_id TEXT,
        refresh_token TEXT, status TEXT DEFAULT 'available',
        imported_at REAL, last_used_at REAL, fail_reason TEXT,
        health_status TEXT DEFAULT '', health_checked_at REAL, health_reason TEXT)""")
    # iCloud 隐藏邮箱号池（2026-09-27 新增，替代 fmail/Temp-Mail）：一号一链接中转取件。
    # relay_url 是敏感凭据（中转 token），UI/API 永不回显。
    conn.execute("""CREATE TABLE IF NOT EXISTS icloud_accounts(
        email TEXT PRIMARY KEY, relay_url TEXT NOT NULL,
        status TEXT DEFAULT 'available',
        imported_at REAL, last_used_at REAL, fail_reason TEXT,
        health_status TEXT DEFAULT '', health_checked_at REAL, health_reason TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bind_mailboxes(
        email TEXT PRIMARY KEY, source TEXT NOT NULL, credential TEXT DEFAULT '',
        created_at TEXT, health_status TEXT DEFAULT '', health_checked_at REAL,
        health_reason TEXT DEFAULT '')""")
    # 微软正式别名表（绕过 +tag 溯源限流；一个基底可分多个别名）
    conn.execute("""CREATE TABLE IF NOT EXISTS outlook_aliases(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        base_email TEXT NOT NULL,
        alias_email TEXT NOT NULL,
        status TEXT DEFAULT 'ready',   -- pending | ready | in_use | used | failed
        created_at TEXT,
        UNIQUE(base_email, alias_email))""")
    # 跨进程操作租约：所有别名创建入口都在同一 SQLite 库仲裁。
    conn.execute("""CREATE TABLE IF NOT EXISTS operations(
        id TEXT PRIMARY KEY,
        op_type TEXT NOT NULL,
        base_email TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        owner TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_operations_active "
                 "ON operations(op_type, base_email, status, expires_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_icloud_pick "
                 "ON icloud_accounts(status, last_used_at)")
    # 2026-09-27：高频查询索引（恢复、提号、禁用名单、Outlook 取号/列表）
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_attempts_recover "
                     "ON attempts(stage, updated_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_addresses_extract "
                     "ON addresses(used_for, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_binds_health "
                     "ON bind_mailboxes(health_status, email)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_outlook_pick "
                     "ON outlook_accounts(status, last_used_at)")
    except Exception:
        try:
            logger.warning("duck_pool 高频索引创建失败（忽略）")
        except Exception:
            pass
    # 迁移/回填版本门控：meta 表独立 key，避免依赖 PRAGMA user_version 全局语义。
    conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row and int(row[0] or 0) >= int(_SCHEMA_VERSION):
            return
    except Exception:
        try:
            logger.warning("duck_pool meta 读取失败（跳过迁移）")
        except Exception:
            pass
        return
    if conn.in_transaction:
        conn.commit()  # 清隐式事务，BEGIN IMMEDIATE 才能取写锁
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row and int(row[0] or 0) >= int(_SCHEMA_VERSION):
            conn.rollback()
            return  # 其他进程已完成
        _migrate_schema_v1(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version',?)",
                     (_SCHEMA_VERSION,))
        conn.commit()
    except Exception:
        conn.rollback()
        try:
            logger.exception("duck_pool schema 迁移失败")
        except Exception:
            pass
        raise


def _migrate_schema_v1(conn: sqlite3.Connection) -> None:
    """v1 迁移：母号/子号/Outlook 元数据列 + 旧绑定来源回填。

    每列独立判断；duplicate column 视为其他进程已加（良性），其余异常上抛。"""
    # 母号元数据列（accounts.status 供测活标记用）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    for col, ddl in (("status", "TEXT DEFAULT ''"),
                     # 母号子号冷却：额度满/403 后标记到次日，产号跳过（避免定时产号全池白试）
                     ("addr_cooldown_until", "REAL DEFAULT 0"),
                     # 母号指纹绑定（2026-09-27b）：注册时实际 TLS 指纹，子号生成复用
                     ("fingerprint", "TEXT NOT NULL DEFAULT ''"),
                     # 母号转发启用标记（2026-09-28）：提号只提转发已启用号（空壳号地址 DDG 550 拒收）
                     ("forwarding_enabled", "INTEGER DEFAULT 0")):
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:
                if "duplicate column" in str(e).lower():
                    continue
                raise
    # 轻量迁移：子号元数据列（tags 逗号分隔；remark 已存在用作 note）
    have = {r[1] for r in conn.execute("PRAGMA table_info(addresses)").fetchall()}
    for col, ddl in (("tags", "TEXT DEFAULT ''"),
                     # 2026-10-05：DDG 侧别名 active 健康状态（逆向报告 9.1 实测 GET active 可用）。
                     # remote_active: 1=active / 0=inactive / NULL=未检查；active_checked_at 检查时间戳。
                     ("remote_active", "INTEGER"),
                     ("active_checked_at", "REAL"),
                     ("active_check_error", "TEXT"),
                     # 2026-12-12 主人指令（ddg 设计有问题就改）：
                     # 老别名 ORDER BY created_at ASC 永远先提最老的，而 DDG 老别名转发会被静默
                     # 停掉（API 仍报 active:true），提出去必然 wait-otp 超时。改成最新优先后，
                     # 还需要失败计数 + 冷却，否则同一地址被多 worker 反复提取/释放死循环。
                     ("fail_count", "INTEGER DEFAULT 0"),
                     ("cooldown_until", "REAL DEFAULT 0"),
                     ("last_fail_at", "REAL DEFAULT 0"),
                     ("fail_reason", "TEXT DEFAULT ''")):
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE addresses ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:
                if "duplicate column" in str(e).lower():
                    continue
                raise
    # 轻量迁移：主号邮箱 Token 测活状态（与业务占用 status 分离）
    ocols = {r[1] for r in conn.execute("PRAGMA table_info(outlook_accounts)").fetchall()}
    for col, ddl in (("health_status", "TEXT DEFAULT ''"),
                     ("health_checked_at", "REAL"),
                     ("health_reason", "TEXT")):
        if col not in ocols:
            try:
                conn.execute(f"ALTER TABLE outlook_accounts ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:
                if "duplicate column" in str(e).lower():
                    continue
                raise
    # 迁移旧绑定：从历史 accounts/attempts 回填来源。
    # 2026-09-27：fmail/Temp-Mail 源已下线——历史 fmail/tempmail 绑定标 retired 不可用，
    # 未知来源不再默认为 fmail（避免错误网络访问）。
    rows = conn.execute("SELECT a.email, COALESCE((SELECT t.mail_source FROM attempts t WHERE t.username=a.username ORDER BY t.updated_at DESC LIMIT 1), '') FROM accounts a").fetchall()
    for email, source in rows:
        email = (email or "").lower()
        if not email:
            continue  # 2026-10-08（中危修复）：跳过空 email，避免插入 email='' 主键行
        is_outlook = conn.execute("SELECT 1 FROM outlook_accounts WHERE email=? OR lower(email)=lower(?)", (email, email)).fetchone()
        is_icloud = conn.execute("SELECT 1 FROM icloud_accounts WHERE email=?", (email,)).fetchone()
        if is_outlook:
            source = "outlook"
            hs, reason = "", ""
        elif is_icloud:
            source = "icloud"
            hs, reason = "", ""
        elif _cf_domain_match(email):
            # 2026-09-29：CF 自建域绑定——cf_register 产号不写 attempts，
            # 此前迁移误标 legacy_unknown+retired 导致 GPT duck provider 走 fmail 收信 OTP 超时。
            source = "cf"
            hs, reason = "", ""
        elif source in ("fmail", "tempmail"):
            hs, reason = "retired", "已下线：fmail/Temp-Mail 源不再支持"
        elif source:
            hs, reason = "", ""
        else:
            source = "legacy_unknown"
            hs, reason = "retired", "历史未知来源（fmail 已下线，不推断）"
        conn.execute("INSERT OR IGNORE INTO bind_mailboxes(email,source,credential,created_at,health_status,health_reason) VALUES(?,?,?,?,?,?)",
                     (email, source, "", "", hs, reason))
    # 旧表曾按 attempts 回填，Outlook +tag 可能被旧 attempt 覆盖；以主号库基底邮箱为准纠正。
    conn.execute("""UPDATE bind_mailboxes AS b SET source='outlook', health_status='', health_reason=NULL
                  WHERE EXISTS (
                    SELECT 1 FROM outlook_accounts o
                    WHERE lower(o.email) = lower(b.email)
                       OR lower(o.email) = lower(
                         substr(b.email, 1, instr(b.email, '+') - 1) || substr(b.email, instr(b.email, '@'))
                       )
                  )""")
    conn.execute("""UPDATE bind_mailboxes AS b SET source='icloud', health_status='', health_reason=NULL
                  WHERE EXISTS (SELECT 1 FROM icloud_accounts o WHERE lower(o.email)=lower(b.email))""")
    # 2026-09-29：CF 自建域存量纠正——此前迁移把 CF 绑定误标 legacy_unknown/fmail+retired，
    # 仅 INSERT OR IGNORE 无法覆盖已有错误行；按 CF 域名单定向纠正（不覆盖已有正确 source）。
    try:
        cf_doms = _cf_domain_list()
        if cf_doms:
            ph = ",".join("?" * len(cf_doms))
            conn.execute(
                f"UPDATE bind_mailboxes SET source='cf', health_status='', health_reason=NULL "
                f"WHERE source IN ('legacy_unknown','fmail','tempmail') "
                f"AND lower(substr(email, instr(email,'@')+1)) IN ({ph})", list(cf_doms))
    except Exception:
        pass


# ---------- 注册状态机（防半成品账号 + 重试上限 + 超时放弃） ----------

def attempt_record(username: str, email: str, stage: str,
                   proxy: str = "", mail_source: str = "cf",
                   commit: bool = True) -> None:
    """记录注册阶段。stage: signup_created / verified / wait_mail / done / failed。

    commit=False 供调用方把多步写入合并进同一事务（2026-10-08 修复#7）。"""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _db()
    # 先查当前 retry_count
    row = conn.execute("SELECT retry_count FROM attempts WHERE username=?", (username,)).fetchone()
    cur_retry = (row[0] or 0) if row else 0
    # retry_count 只在 attempt_find_recoverable 认领处递增（认领=一次恢复尝试）
    # 这里保持原值：recovering 期间调用会刷新 updated_at 相当于心跳续租
    conn.execute(
        "INSERT INTO attempts(username,email,stage,proxy,mail_source,retry_count,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(username) DO UPDATE SET "
        # 2026-10-08（复审修复）：done 不可被降级（防恢复进程覆盖已完成账号）；
        # 其余状态（recovering/signup_created/verified_pending/wait_mail/failed）保留转换语义
        "stage=excluded.stage, proxy=excluded.proxy, updated_at=excluded.updated_at "
        "WHERE attempts.stage != 'done'",
        (username, email, stage, proxy, mail_source, cur_retry, now, now))
    if commit:
        conn.commit()


def attempt_mark_failed(username: str, email: str, proxy: str = "",
                        mail_source: str = "cf") -> bool:
    """原子条件标 failed（2026-10-08 修复#8）：不降级 done / verified / verified_pending。
    单条 UPSERT + WHERE，消除「先 SELECT 再写」的竞态；返回是否真的写入。
    DB 异常只记日志不回抛（不掩盖原始异常）。"""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn = _db()
        row = conn.execute("SELECT retry_count FROM attempts WHERE username=?", (username,)).fetchone()
        cur_retry = (row[0] or 0) if row else 0
        cur = conn.execute(
            "INSERT INTO attempts(username,email,stage,proxy,mail_source,retry_count,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET "
            "stage='failed', proxy=excluded.proxy, updated_at=excluded.updated_at "
            "WHERE attempts.stage NOT IN ('done','verified','verified_pending')",
            (username, email, "failed", proxy, mail_source, cur_retry, now, now))
        conn.commit()
        return cur.rowcount > 0
    except Exception as e:
        try:
            logger.warning(f"[注册] attempt_mark_failed 记录失败 {username}: {type(e).__name__}: {e}")
        except Exception:
            pass
        return False


# 2026-10-08（多智能体验证）：verified_pending 收尾 TTL。须大于单次 register_one 最长在途
# 时间（dashboard+产址+存库，含代理重试 < 10min），默认 1h 留安全余量；可配 DUCK_VP_TTL_SEC
ATTEMPT_VERIFIED_PENDING_TTL_SEC = int(os.environ.get("DUCK_VP_TTL_SEC", "3600"))


def attempt_reclaim_verified_pending(ttl: int = ATTEMPT_VERIFIED_PENDING_TTL_SEC) -> int:
    """回收滞留超 TTL 的 verified_pending（死号收尾）。

    背景：DDG 无密码体系（grep 确认项目无 loginlink/重登 API），verify OTP 一次性已消耗，
    token 只在内存里，dashboard 失败后 token 丢失不可补取 → 该 DDG 号永远无法拿到 access_token。
    处理：attempts 标 failed；绑定邮箱已绑该死号，标 failed 防复用（只对 in_use/available，
    不误伤 done/disabled 终态）。并发安全：BEGIN IMMEDIATE + 条件 UPDATE（stage 仍为
    verified_pending 才改）；done 的邮箱不覆盖。返回回收条数，任何异常不外抛。"""
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ttl))
    reason = "verified_pending 超时回收(token 丢失不可补取)"
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT username,email,mail_source FROM attempts "
            "WHERE stage='verified_pending' AND updated_at<=? LIMIT 200",
            (cutoff,)).fetchall()
        n = 0
        for user, email, src in rows:
            cur = conn.execute(
                "UPDATE attempts SET stage='failed', updated_at=? "
                "WHERE username=? AND stage='verified_pending'",
                (now_s, user))
            if cur.rowcount != 1:      # 已被并发进程推进（如 done），跳过
                continue
            n += 1
            # 邮箱已绑该 DDG 号 → 标 failed 不复用；只动 in_use/available（防误伤 done/disabled）
            if src in ("outlook", "hotmail"):
                conn.execute(
                    "UPDATE outlook_accounts SET status='failed', fail_reason=? "
                    "WHERE email=? AND status IN ('in_use','available')", (reason, email))
            elif src == "icloud":
                conn.execute(
                    "UPDATE icloud_accounts SET status='failed', fail_reason=? "
                    "WHERE email=? AND status IN ('in_use','available')", (reason, email))
            # cf 源邮箱为域名派生地址，无库存表，无需处理
        conn.commit()
        if n:
            logger.warning(f"[回收] verified_pending 超 {ttl}s 共 {n} 个：attempts/邮箱已标 failed")
        return n
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.warning(f"[回收] verified_pending 回收异常（忽略）: {e}")
        return 0


def attempt_find_recoverable() -> Optional[tuple]:
    """原子认领一个可恢复的半成品账号（24h 内且未超重试上限）。

    BEGIN IMMEDIATE + stage 更新为 recovering，防并发进程捞到同一行。
    返回 (username, email, mail_source)。
    """
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                           time.localtime(time.time() - ATTEMPT_HALF_LIFE_SEC))
    lease_cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(time.time() - ATTEMPT_RECOVER_LEASE_SEC))
    conn = _db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 回收崩溃遗留的 recovering：超重试上限置 failed，其余回退 wait_mail 重新可认领。
        # recovering 期间 attempt_record 刷新 updated_at 相当于心跳续租，故按 updated_at 判租约过期。
        conn.execute(
            "UPDATE attempts SET stage='failed', updated_at=? "
            "WHERE stage='recovering' AND updated_at<=? AND COALESCE(retry_count,0)>=?",
            (now_s, lease_cutoff, ATTEMPT_MAX_RETRY))
        conn.execute(
            "UPDATE attempts SET stage='wait_mail', updated_at=? "
            "WHERE stage='recovering' AND updated_at<=?",
            (now_s, lease_cutoff))
        # 2026-09-27：只认领当前四源半成品；fmail/tempmail 已下线，历史半成品不抢名额
        row = conn.execute(
            "SELECT username,email,mail_source,retry_count FROM attempts "
            "WHERE stage IN ('signup_created','verified','wait_mail') "
            "AND mail_source IN ('cf','outlook','hotmail','icloud') "
            "AND updated_at > ? AND (retry_count IS NULL OR retry_count < ?) "
            "ORDER BY updated_at DESC LIMIT 1",
            (cutoff, ATTEMPT_MAX_RETRY)).fetchone()
        if not row:
            conn.commit()  # 回收动作需要提交，不能回滚
            return None
        conn.execute(
            "UPDATE attempts SET stage='recovering', updated_at=?, "
            "retry_count = COALESCE(retry_count, 0) + 1 "
            "WHERE username=? AND stage IN ('signup_created','verified','wait_mail')",
            (now_s, row[0]))
        conn.commit()
        return (row[0], row[1], row[2] or "cf")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def bind_mailbox_upsert(email: str, source: str, credential: str = "") -> None:
    """持久化绑定主邮箱的来源与收信凭据。CF/Hotmail 无私密凭据时 credential 为空；iCloud 存 relay_url。"""
    conn = _db()
    conn.execute(
        "INSERT INTO bind_mailboxes(email,source,credential,created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(email) DO UPDATE SET source=excluded.source, "
        "credential=CASE WHEN excluded.credential!='' THEN excluded.credential ELSE bind_mailboxes.credential END",
        (email.lower(), source, credential, time.strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()


_META_READY: set = set()   # 已建 meta 表的 DB_PATH 集合（按路径区分，兼容测试切换库）


def _meta_table() -> None:
    """确保 meta 键值表存在（每进程每库只执行一次 DDL）。"""
    if DB_PATH in _META_READY:
        return
    _db().execute(
        "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    _META_READY.add(DB_PATH)


def gen_cursor_get() -> str:
    """产号顺序游标：上次产号任务最后处理到的母号 username（空=从头开始）。

    用户要求（2026-10-03）：补号/产子号从游标顺序续进，已生成子号的
    今天标记不生成，绝不每次从头抽干前几个号。手动/自动/定时共用。
    """
    _meta_table()
    row = _db().execute(
        "SELECT value FROM meta WHERE key='addr_gen_cursor'").fetchone()
    return (row[0] or "") if row else ""


def gen_cursor_set(username: str, parent_id=None) -> None:
    """记录产号游标：每处理完一个母号即更新，任务中断也不丢进度。

    2026-10-08（中危修复）：单连接 + UPSERT 风格一致 + 写失败只记日志不抛出。
    parent_id 可选：传入则存 JSON，读取侧可在 username 失效时回退。"""
    import json as _json
    val = _json.dumps({"u": username, "id": parent_id}) if parent_id is not None else username
    try:
        _meta_table()
        conn = _db()
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('addr_gen_cursor', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (val,))
        conn.commit()
    except Exception as e:
        try:
            _db().rollback()
        except Exception:
            pass
        try:
            logger.warning(f"[gen_cursor] 游标写入失败: {type(e).__name__}: {e}")
        except Exception:
            pass


# ---------- 源级熔断（2026-10-06，6 模型交叉结论；2026-10-08 中危重构） ----------
# 熔断默认参数：record / blocked 共用，杜绝硬编码分叉
CIRCUIT_CONSEC_N = 3          # 连续失败 N 次 -> 冷却
CIRCUIT_WINDOW_N = 10         # 窗口大小
CIRCUIT_FAIL_THRESHOLD = 6    # 窗口内失败 >= 该值 -> 冷却
CIRCUIT_WINDOW_TTL = 3600     # 窗口有效期(秒)
CIRCUIT_FAIL_CLOSED = True    # 状态读取出错时按"熔断"处理(fail-closed)


def _circuit_tripped(win: list, consecutive: int, threshold: int,
                     window_n: int, consec_n: int) -> bool:
    """唯一判据：连续失败 或 满窗口失败数超阈值。只在 record 内调用并写冷却。"""
    return consecutive >= consec_n or (
        len(win) >= window_n and sum(1 for x in win if x[0] == "fail") >= threshold)


def source_circuit_state(mail_source: str) -> dict:
    """读某邮箱源的熔断状态。meta 表 JSON 持久化，跨进程/重启生效。

    2026-10-08（中危修复）：DB 异常短重试 3 次后打 _error 标记（blocked 按 fail-closed 处理）；
    JSON 损坏记日志并按空状态返回（下次 record 覆盖自愈），不再 fail-open。"""
    import json as _json
    import sqlite3 as _sq
    row = None
    for attempt in range(3):
        try:
            _meta_table()
            row = _db().execute(
                "SELECT value FROM meta WHERE key=?", (f"circuit:{mail_source}",)).fetchone()
            break
        except _sq.OperationalError as e:
            if attempt < 2:
                time.sleep(0.2 * (attempt + 1))
                continue
            try:
                logger.warning(f"[熔断] 读取 {mail_source} 状态失败(DB): {e}")
            except Exception:
                pass
            return {"window": [], "cooldown_until": 0, "consecutive": 0, "_error": True}
        except Exception as e:
            try:
                logger.warning(f"[熔断] 读取 {mail_source} 状态异常: {type(e).__name__}: {e}")
            except Exception:
                pass
            return {"window": [], "cooldown_until": 0, "consecutive": 0, "_error": True}
    if row and row[0]:
        try:
            return _json.loads(row[0])
        except Exception as e:
            try:
                logger.warning(f"[熔断] {mail_source} 状态 JSON 损坏，按空状态处理: {e}")
            except Exception:
                pass
    return {"window": [], "cooldown_until": 0, "consecutive": 0}


def source_circuit_blocked(mail_source: str, threshold: int = CIRCUIT_FAIL_THRESHOLD,
                           window_n: int = CIRCUIT_WINDOW_N, cooldown_s: int = 1800) -> bool:
    """判定源是否熔断：仅看冷却期（cooldown_until）。

    判据（连续失败/窗口失败数）统一在 source_circuit_record 内计算并写冷却，此处
    不再重复判窗口，避免两处判据分叉；冷却过期即半开，下个失败会重新写冷却。
    threshold/window_n/cooldown_s 仅为兼容旧调用方保留。
    """
    st = source_circuit_state(mail_source)
    if st.get("_error"):
        return CIRCUIT_FAIL_CLOSED
    return st.get("cooldown_until", 0) > time.time()


def source_circuit_record(mail_source: str, ok: bool, fail_code: str = "",
                          cooldown_s: int = 1800,
                          threshold: int = CIRCUIT_FAIL_THRESHOLD,
                          window_n: int = CIRCUIT_WINDOW_N,
                          consec_n: int = CIRCUIT_CONSEC_N) -> None:
    """记录一个名额结果：成功入窗、失败入窗+连续失败计数；
    连续 consec_n 失败 或 最近 window_n 个名额失败>=threshold -> 写冷却 cooldown_s。
    多进程安全：BEGIN IMMEDIATE 内读-改-写；连接已在调用方事务内时用 SAVEPOINT 嵌套
    （不 rollback/commit 调用方事务）；locked/busy 时重试 3 次。"""
    import json as _json
    import sqlite3 as _sq
    last_err = None
    for attempt in range(3):
        conn = None
        nested = False
        try:
            _meta_table()
            conn = _db()
            nested = conn.in_transaction
            if nested:
                conn.execute("SAVEPOINT circuit_rec")
            else:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (f"circuit:{mail_source}",)).fetchone()
            try:
                st = _json.loads(row[0]) if row and row[0] else {}
            except Exception:
                st = {}
            st.setdefault("window", []); st.setdefault("cooldown_until", 0); st.setdefault("consecutive", 0)
            now = time.time()
            # 2026-10-08（多智能体验证）：窗口条目 [kind, fail_code, ts]——x[-1] 恒为时间戳
            win = [x for x in st.get("window", []) if x[-1] > now - CIRCUIT_WINDOW_TTL][-window_n:]
            win.append(("ok" if ok else "fail", "" if ok else str(fail_code or "")[:32], now))
            win = win[-window_n:]
            st["window"] = win
            st["consecutive"] = st.get("consecutive", 0) + 1 if not ok else 0
            if _circuit_tripped(win, st["consecutive"], threshold, window_n, consec_n):
                st["cooldown_until"] = now + cooldown_s
                logger.warning(f"[熔断] 邮箱源 {mail_source} 连续失败熔断，冷却至 "
                               f"{time.strftime('%H:%M:%S', time.localtime(st['cooldown_until']))} "
                               f"（window={[(x[0], x[-2] if len(x) > 2 else '', time.strftime('%H:%M', time.localtime(x[-1]))) for x in win[-8:]]}）")
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"circuit:{mail_source}", _json.dumps(st)))
            if nested:
                conn.execute("RELEASE circuit_rec")
            else:
                conn.commit()
            return
        except Exception as _ce:
            last_err = _ce
            try:
                if conn is not None:
                    if nested:
                        conn.execute("ROLLBACK TO circuit_rec")
                        conn.execute("RELEASE circuit_rec")
                    else:
                        conn.rollback()
            except Exception:
                pass
            if isinstance(_ce, _sq.OperationalError) and attempt < 2:
                time.sleep(0.2 * (attempt + 1))
                continue
            break
    try:
        logger.warning(f"[熔断] source_circuit_record 记录失败(已重试): "
                       f"{type(last_err).__name__}: {last_err}")
    except Exception:
        pass


def db_add_account(username: str, email: str, at: str, fingerprint: str = "",
                   commit: bool = True) -> None:
    """登记 DDG 母号。红线：已存在的 access_token 一律不覆盖（防止错误 token 换掉有效凭证）。

    2026-09-27 交叉验证修复：改为原子条件 UPSERT——只有旧 token 为空时才写入新 token，
    消除 SELECT+INSERT 的 TOCTOU 竞态（两个并发进程同时读到空 token 时后者覆盖前者）。
    2026-09-27b：fingerprint 记录母号注册时实际 TLS 指纹；已有非空指纹不覆盖（恢复/并发路径保护）。
    2026-10-08（修复#7）：commit=False 供调用方合并事务。
    """
    conn = _db()
    cur = conn.execute(
        "INSERT INTO accounts(username,email,access_token,personal_duck,created_at,fingerprint) "
        "VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(username) DO UPDATE SET "
        "email=CASE WHEN COALESCE(accounts.access_token,'')!='' "
        "   THEN accounts.email ELSE excluded.email END, "
        "access_token=CASE WHEN COALESCE(accounts.access_token,'')!='' "
        "   THEN accounts.access_token ELSE excluded.access_token END, "
        "personal_duck=CASE WHEN COALESCE(accounts.personal_duck,'')!='' "
        "   THEN accounts.personal_duck ELSE excluded.personal_duck END, "
        "fingerprint=CASE WHEN COALESCE(accounts.fingerprint,'')!='' "
        "   THEN accounts.fingerprint ELSE excluded.fingerprint END",
        (username, email, at, f"{username}@duck.com",
         time.strftime("%Y-%m-%d %H:%M:%S"), fingerprint))
    if commit:
        conn.commit()


def db_add_address(address: str, username: str, used_for: str = "") -> bool:
    """登记地址；返回是否实际插入（False = 已存在，被忽略）。

    used_for 传 'claimed:...'（现场生成占用，不可被提号 API 提取）
    或留空（库存，可被提取）。
    """
    conn = _db()
    cur = conn.execute(
        "INSERT OR IGNORE INTO addresses(address,username,created_at,used_for) VALUES(?,?,?,?)",
        (address, username, time.strftime("%Y-%m-%d %H:%M:%S"), used_for))
    conn.commit()
    return cur.rowcount > 0


# 绑定邮箱禁用阈值：累计 OTP 超时次数（主人要求：5 次未收到码就禁用）
DISABLE_BIND_THRESHOLD = 5


def _bad_binds_from_gpt() -> set:
    """跨进程坏绑定名单：返回本次提号应排除的绑定邮箱集合。

    两层机制（2026-09-17 v3 修复，terra 审查后）：
    1) 持久禁用：全历史累计 OTP timeout >= DISABLE_BIND_THRESHOLD(5) 次、
       且最近一次失败在 24h 内的绑定邮箱（持续失败才禁用，enable 后自动恢复），
       写 bind_mailboxes.health_status='disabled'（幂等，只写一次）。
       写入用**独立连接**——不能复用 _db()，否则 commit 会提交外层提号事务
       （db_extract_addresses 已 BEGIN IMMEDIATE，同线程 _db() 只有一条连接）。
    2) 临时保护：24h 内 OTP timeout >= 3 次的绑定邮箱（进程内保护，
       配合 GTP 侧 _warm_bad_binds 判据），到期自动恢复评估。

    提取 bind 用 Python 正则（绑定邮箱格式），不在 SQL 里 substr——
    instr=0 时 substr 从第 5 字符截取会产生伪邮箱，且必须过滤 error 无 bind= 的行。
    （生产 runs 全历史 25,842 条 OTP timeout 中仅 1,477 条带 bind=）
    """
    import sqlite3 as _sq
    import re as _re
    bad: set = set()
    # GPT 面板 runs 表路径：跨项目可选集成，由 GPT_WEBUI_DB 注入；未配置则跳过
    p = os.environ.get("GPT_WEBUI_DB", "")
    if not p or not os.path.exists(p):
        return bad
    try:
        now = time.time()
        c = _sq.connect(f"file:{p}?mode=ro", uri=True)
        try:
            rows = c.execute(
                "SELECT error, started_at FROM runs "
                "WHERE status='failed' AND started_at>=? AND error LIKE '%OTP timeout%' "
                "AND error LIKE '%bind=%'", (now - 86400,)).fetchall()
        finally:
            c.close()
        tally: dict = {}   # bind -> [count, max_started_at]
        for (err, ts) in rows:
            m = _re.search(r"bind=([\w.+-]+@[\w.-]+)", err or "")
            if not m:
                continue
            b = m.group(1).lower()
            cur = tally.get(b, [0, 0.0])
            cur[0] += 1
            if ts and ts > cur[1]:
                cur[1] = ts
            tally[b] = cur
        # 临时保护：24h 内 >=1 次（2026-09-17 v5 从 3 降到 1——OTP timeout 是强信号，
        # 实测 95 个失败绑定全是"一次性坏号"（每绑定仅 1 个地址被提就失败），
        # 等累计 3/5 次才排除会让坏号的剩余地址继续被提出白等 90s 烧号。
        # 临时保护只影响当轮提号（不写 DB），24h 后自动恢复评估，偶发误伤影响小。
        # 2026-09-24 主人策略：主号保健康只动子号——主号(+tag)是裂号母机且无独立收件箱，
        # OTP timeout 只对子号(+tag)临时排除，主号不参与。
        for b, (cnt, last_ts) in tally.items():
            if cnt >= 1 and last_ts > now - 86400 and "+" in b.split("@")[0]:
                bad.add(b)
        # 持久禁用：累计 >=5 且最近失败在 24h 内（写独立连接，幂等；只禁子号+tag）
        disable_list = [
            (b, c_) for (b, (c_, last_ts)) in tally.items()
            if c_ >= DISABLE_BIND_THRESHOLD and last_ts > now - 86400
            and "+" in b.split("@")[0]
        ]
        if disable_list:
            # 2026-10-08（中危修复）：先全部加入 bad 再写库——写库失败也不漏排除
            for b, _ in disable_list:
                bad.add(b)
            try:
                dconn = _sq.connect(DB_PATH, timeout=30)
                try:
                    dconn.execute("PRAGMA busy_timeout=5000")
                    disabled_cnt = 0
                    for b, c_ in disable_list:
                        cur = dconn.execute(
                            "UPDATE bind_mailboxes SET health_status='disabled', "
                            "health_checked_at=?, health_reason=? "
                            "WHERE email=? AND (health_status IS NULL OR health_status='' "
                            "OR health_status!='disabled')",
                            (now, f"OTP timeout x{c_} auto-disable", b))
                        disabled_cnt += cur.rowcount
                    dconn.commit()
                    if disabled_cnt:
                        try:
                            logger.warning(f"[extract] 自动禁用 {disabled_cnt} 个坏绑定邮箱（OTP timeout>={DISABLE_BIND_THRESHOLD} 次且 24h 内仍在失败）")
                        except Exception:
                            pass
                finally:
                    dconn.close()
            except Exception as e:
                try:
                    logger.warning(f"[extract] 禁用写库失败（本轮已临时排除）: {e}")
                except Exception:
                    pass
    except Exception as e:
        try:
            logger.warning(f"[extract] bad_binds 处理失败: {e}")
        except Exception:
            pass
    return bad


def list_disabled_binds() -> list[tuple[str, str, str]]:
    """列出已持久禁用的绑定邮箱：(email, health_reason, health_checked_at 可读)。"""
    conn = _db()
    rows = conn.execute(
        "SELECT email, COALESCE(health_reason,''), datetime(health_checked_at,'unixepoch','localtime') "
        "FROM bind_mailboxes WHERE health_status='disabled' ORDER BY health_checked_at DESC").fetchall()
    return list(rows)


def enable_bind_mailbox(email: str) -> int:
    """恢复绑定邮箱（解除禁用）。大小写不敏感。

    恢复语义（v3）：清空 health_status 后，仅当该绑定「又累计 >=5 次失败且
    最近一次失败在 24h 内」才会被再次自动禁用；如果号已恢复（24h 无新失败）
    不会被重禁。不需要清 runs 计数。
    """
    conn = _db()
    cur = conn.execute(
        "UPDATE bind_mailboxes SET health_status='', health_reason=NULL "
        "WHERE email=?", (email.lower().strip(),))
    conn.commit()
    return cur.rowcount


def db_extract_addresses(count: int, used_for_prefix: str = "extracted",
                         require_healthy: bool = False,
                         healthy_ttl: float = 43200) -> list[tuple[str, str]]:
    """原子提取 count 个未用地址并标记为已使用。

    用事务 + WHERE used_for IS NULL 条件更新保证不超卖。
    require_healthy=True 时仅提取 DDG 侧确认 active 且检查未过期的地址（fail-closed）。
    返回 [(address, username), ...]，数量可能少于 count（库存不足）。
    """
    # 2026-09-17 v4 修复：bad 计算必须在 BEGIN IMMEDIATE 之前！
    # _bad_binds_from_gpt() 内部会用独立连接写 bind_mailboxes（持久禁用），
    # 若在 BEGIN IMMEDIATE（已拿 DB 写锁）之后调用，独立连接写同一 DB 会
    # database is locked（glm 副本实测：5.5s 后 bad_binds 处理失败）。
    # 先算好排除名单（顺带完成禁用写入），再开事务提号。
    bad = _bad_binds_from_gpt()
    # 2026-09-19 补充：_bad_binds_from_gpt 只按 24h 内失败统计，
    # 已持久禁用(health_status='disabled')的绑定若无新失败记录会被漏掉再提出，一并排除。
    # 2026-09-27 主人指令：取消坏 cid(无 Graph mail 权限)排除——IMAP 通道已通
    # （_ddg_sender_ok 放宽发件人），dbc8e03a 系列 Outlook 号实测可正常注册收信，
    # 坏 cid 排除只会误杀可用母号绑定（曾导致提号接口返回空）。
    try:
        dconn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            for (em,) in dconn.execute(
                    "SELECT email FROM bind_mailboxes WHERE health_status='disabled'").fetchall():
                if em:
                    bad.add(em.lower())
        finally:
            dconn.close()
    except Exception as _e:
        try:
            logger.warning(f"[extract] 持久禁用/坏cid 排除处理失败: {_e}")
        except Exception:
            pass
    # 大小写统一（批 B）：bad 与 lower(ac.email) 对齐
    bad = {b.strip().lower() for b in bad if b and b.strip()}
    conn = _db()
    # 2026-12-12：在途租约 TTL。注册链路崩溃/超时后 used_for 会永久停在
    # extracted:<时间>，地址再也提不出来（实测遗留 710 条，锁死 95 个母箱）。
    # 超过 _LEASE_TTL 视为租约失效，可重新提取。
    stale_before = time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(time.time() - _LEASE_TTL))
    # 批 B：BEGIN 前清理未知残留事务（rollback 比 commit 安全，不越权提交调用方数据）
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        sql = (
            "SELECT a.address, a.username FROM addresses a "
            "JOIN accounts ac ON ac.username = a.username "
            "WHERE (a.used_for IS NULL OR a.used_for='' "
            "       OR (a.used_for LIKE 'extracted:%' AND substr(a.used_for,11) < ?)) "
            # 2026-09-27 交叉验证：软删除(bind_lost/deleted)母号的地址不应被提取
            # （绑定邮箱已失效，提出去必 OTP 超时，白烧号）
            "AND COALESCE(ac.status,'') NOT IN ('deleted','bind_lost') "
            # 2026-09-28：只提转发已启用的母号（forwarding_enabled=1）。
            # 老 284 母号仅 10 个转发启用（9-27 实测 550 拒收实锤），其余号产的
            # 地址全是空壳：提出去 DDG 直接拒收，GPT 注册必 OTP timeout 烧号。
            "AND COALESCE(ac.forwarding_enabled,0)=1 "
            # 2026-09-25 主人指示：放开 duck 前缀过滤，用 duck 前缀账号的存量地址试注册 GPT。
            # （9-24 的 418 风控只影响新生成地址；存量地址是有效 @duck.com 地址可收信）
            # 原过滤：AND ac.username NOT LIKE 'duck%'
        )
        params: list = [stale_before]
        if require_healthy:
            # 2026-10-05：仅提 DDG 侧确认 active 且检查未过期的地址（fail-closed）。
            # remote_active IS NULL（旧数据未检查）不交付；健康检查缓存 TTL 默认 12h。
            # 2026-10-08（批 B）：排除检查中（claim 标记 active_check_error='checking'）的地址，
            # 防旧健康状态被 claim 延寿误提。
            sql += ("AND a.remote_active=1 AND a.active_checked_at IS NOT NULL "
                    "AND a.active_checked_at >= ? "
                    "AND COALESCE(a.active_check_error,'') != 'checking' ")
            params.append(time.time() - healthy_ttl)
        if bad:
            # 2026-10-08（批 B）：bad 写入 TEMP 表 + NOT EXISTS 排除，
            # 避免超大 NOT IN 超 SQLite 999 变量上限；lower(ac.email) 与 bad 小写对齐。
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _bad_emails(email TEXT PRIMARY KEY)")
            conn.execute("DELETE FROM _bad_emails")
            conn.executemany("INSERT OR IGNORE INTO _bad_emails(email) VALUES(?)",
                             [(e,) for e in sorted(bad)])
            sql += "AND NOT EXISTS (SELECT 1 FROM temp._bad_emails b WHERE b.email = lower(ac.email)) "
        # 2026-12-12 主人指令（ddg 设计有问题就改）：
        # 原来 ORDER BY created_at ASC 永远先提最老的别名，实测 DDG 别名有效期约 11 天
        # （4107 个有信地址里，最近收信的那批 99% 都是 12 月新建的；11 月批次最后一封
        # 停在 11-19，DDG 仍返回 active:true 但转发已静默失效）→ 提出去必 wait-otp 超时。
        # 改为 DESC 取最新库存；再排除冷却中 / 失败过多的地址，避免多 worker 反复抢同一个
        # 死地址（提取→失败→释放→再提取 死循环）。
        sql += ("AND COALESCE(a.cooldown_until,0) <= ? "
                "AND COALESCE(a.fail_count,0) < 3 ")
        params.append(time.time())
        # 2026-12-12：同一母箱同时只允许 1 个地址在途（used_for='extracted:*'）。
        # DDG 母箱是共享中转箱，多 worker 同时从同一母箱取多个别名时，一封 Meta 信
        # 到箱后无法归属，容易取到别人的码/重复消耗。
        # 【性能坑】原来写成 correlated NOT EXISTS + lower(ac2.email)=lower(ac.email)，
        # 3.9 万地址 × 每行回查 → 单次提取 37.6s；Muse 客户端 curl -m 30 直接超时判空，
        # 表现为"池子提取不到地址"。改为先物化在途母箱临时表（一次扫描），再 NOT IN 过滤。
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _busy_boxes(u TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _busy_boxes")
        conn.execute(
            "INSERT OR IGNORE INTO _busy_boxes(u) "
            "SELECT DISTINCT lower(ac2.email) FROM addresses a2 "
            "JOIN accounts ac2 ON ac2.username=a2.username "
            "WHERE a2.used_for LIKE 'extracted:%' AND substr(a2.used_for,11) >= ?",
            (stale_before,))
        sql += ("AND lower(ac.email) NOT IN (SELECT u FROM temp._busy_boxes) ")
        sql += ("ORDER BY (CASE WHEN a.used_for IS NULL OR a.used_for='' THEN 1 ELSE 0 END) DESC, "
                "a.created_at DESC LIMIT ?")
        params.append(count)
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            conn.rollback()
            return []
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        batch = time.strftime("%Y%m%d%H%M%S")
        extracted: list[tuple[str, str]] = []
        for addr, uname in rows:
            cur = conn.execute(
                "UPDATE addresses SET used_for=?, remark=? "
                "WHERE address=? AND (used_for IS NULL OR used_for='' "
                "  OR (used_for LIKE 'extracted:%' AND substr(used_for,11) < ?))",
                (f"{used_for_prefix}:{now}", batch, addr, stale_before))
            if cur.rowcount > 0:
                # 2026-09-29：提号时自动兜底登记绑定邮箱 source——GPT duck provider
                # _bind_meta 查 bind_mailboxes 若缺失/误标，会 fallback 到 fmail 收信 OTP 超时。
                # 提号侧按账号反查绑定邮箱，CF 域标 cf，outlook 域标 outlook，防止误标 legacy_unknown。
                brow = conn.execute(
                    "SELECT ac.email FROM accounts ac WHERE ac.username=?", (uname,)).fetchone()
                if brow and brow[0]:
                    bem = brow[0].lower()
                    if _cf_domain_match(bem):
                        bsrc = "cf"
                    elif bem.rsplit("@", 1)[-1] in OUTLOOK_ALL_DOMAINS:
                        bsrc = "outlook"
                    else:
                        bsrc = ""
                    if bsrc:
                        # 2026-10-08（中危修复）：新行 created_at 写真实时间；
                        # 只修正 source，不再重置 health_status/health_reason（防静默解除禁用）
                        conn.execute(
                            "INSERT OR IGNORE INTO bind_mailboxes(email,source,credential,created_at,health_status,health_reason) "
                            "VALUES(?,?,'',?,'','')", (bem, bsrc, now))
                        conn.execute(
                            "UPDATE bind_mailboxes SET source=? "
                            "WHERE lower(email)=? AND source='legacy_unknown'", (bsrc, bem))
                extracted.append((addr, uname))
        conn.commit()
        return extracted
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


_DELETED_PREFIX = "deleted:"
# 2026-10-08（中危修复）：保留状态前缀——不允许外部通过 db_mark_used 伪造
_RESERVED_USED_PREFIXES = ("deleted", "extracted")


@contextmanager
def _write_tx(conn=None):
    """写事务：BEGIN IMMEDIATE 先拿写锁，成功 commit，任何异常 rollback 后重新抛出。

    调用方持锁期间不要做网络请求；独立调用（无外层事务）时使用。"""
    if conn is None:
        conn = _db()
    if conn.in_transaction:
        conn.rollback()  # 清上次异常遗留的未提交事务
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def db_mark_used_ex(address: str, used_for: str) -> str:
    """标记地址已用，返回状态：
    'ok' 成功 / 'invalid' used_for 为空或使用保留前缀(deleted/extracted) /
    'not_found' 地址不存在（建议 404）/ 'already_used' 已用或已删除（建议 409）。"""
    used_for = (used_for or "").strip()
    if not used_for or used_for.lower().startswith(_RESERVED_USED_PREFIXES):
        return "invalid"
    with _write_tx() as conn:
        cur = conn.execute(
            "UPDATE addresses SET used_for=? WHERE address=? AND (used_for IS NULL OR used_for='')",
            (used_for, address))
        if cur.rowcount:
            return "ok"
        row = conn.execute(
            "SELECT 1 FROM addresses WHERE address=?", (address,)).fetchone()
        return "already_used" if row else "not_found"


def db_mark_used(address: str, used_for: str) -> bool:
    """标记地址已用；返回是否成功更新（False=地址不存在或已用，后端可回 404）。
    需要区分 404/409 请用 db_mark_used_ex。"""
    return db_mark_used_ex(address, used_for) == "ok"


def db_mark_muse_registered(address: str, extra: str = "") -> str:
    """把地址标记为 Muse 已注册（终身不可再提取）。

    与 db_mark_used_ex 的区别：Muse 专状态可覆盖 extracted:*/muse 等旧标记，
    因为地址是否已被 Muse 注册是客观事实，不能被提取记录挡住。
    extra 用于附加 account_id 便于排查。
    返回 'ok' / 'not_found' / 'already'。
    """
    addr = (address or "").strip()
    if not addr:
        return "not_found"
    token = "muse_registered"
    if extra:
        token = f"muse_registered:{extra}"
    with _write_tx() as conn:
        row = conn.execute("SELECT used_for FROM addresses WHERE address=?", (addr,)).fetchone()
        if not row:
            # 2026-12-12：CF 自有域名地址是现造的，根本不在 addresses 表里。
            # 原来直接 return "not_found"，导致「已存在 Muse 账号」的地址
            # 永远无法被锁定，下次取号又撞回来（主人：单独类型账号提示应该被锁定）。
            # 这类地址同样要落一条 locked 记录，用 used_for 标记即可。
            try:
                conn.execute(
                    "INSERT INTO addresses (address, used_for, created_at) VALUES (?,?,datetime('now'))",
                    (addr, token))
                return "ok"
            except Exception:
                # 表结构不允许空 username 等约束时，退化为独立黑名单表
                conn.execute("CREATE TABLE IF NOT EXISTS address_locks ("
                             "address TEXT PRIMARY KEY, reason TEXT, created_at TEXT)")
                conn.execute("INSERT OR REPLACE INTO address_locks VALUES (?,?,datetime('now'))",
                             (addr, token))
                return "ok"
        cur = conn.execute("UPDATE addresses SET used_for=? WHERE address=?", (token, addr))
        return "ok" if cur.rowcount else "already"


def db_muse_registered_exists(address: str) -> bool:
    """地址是否已注册过 Muse（提取前预检，防重复注册撞 has_muse_account）。"""
    addr = (address or "").strip()
    if not addr:
        return False
    conn = _db()
    row = conn.execute("SELECT used_for FROM addresses WHERE address=?", (addr,)).fetchone()
    if not row:
        return False
    return str(row[0] or "").startswith("muse_registered")


def db_soft_delete_addresses(addresses: list[str]) -> dict:
    """软删除一批未用地址（保留行，标记 used_for='deleted:<ts>'，remark 保留原备注）。

    红线：只处理未用(used_for 空)地址——已提取/已消费(gpt/extracted/claimed)的
    一律 skipped 保护，绝不触碰。返回 {deleted, skipped, duplicates, deleted_at}；
    异常时整批回滚并向上抛出，不返回部分计数。"""
    if not addresses:
        return {"deleted": 0, "skipped": 0, "duplicates": 0, "deleted_at": None}
    # 保序去重：重复项单独计 duplicates，不算 skipped
    uniq = list(dict.fromkeys(a.strip() for a in addresses if a and a.strip()))
    duplicates = len(addresses) - len(uniq)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    deleted = skipped = 0
    with _write_tx() as conn:
        for addr in uniq:
            cur = conn.execute(
                "UPDATE addresses SET used_for=?, remark=COALESCE(remark,'') "
                "WHERE address=? AND (used_for IS NULL OR used_for='')",
                (f"{_DELETED_PREFIX}{now}", addr))
            if cur.rowcount:
                deleted += 1
            else:
                skipped += 1
    return {"deleted": deleted, "skipped": skipped,
            "duplicates": duplicates, "deleted_at": now}


def db_clear_unused_addresses() -> int:
    """软删除全部未用地址（保留行，不污染 remark）。返回删除数。"""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with _write_tx() as conn:
        cur = conn.execute(
            "UPDATE addresses SET used_for=?, remark=COALESCE(remark,'') "
            "WHERE used_for IS NULL OR used_for=''", (f"{_DELETED_PREFIX}{now}",))
        return cur.rowcount


def db_release_address(address: str, clear_remark: bool = False) -> bool:
    """将已提取(extracted:)但下游未成功消费的地址恢复为未用库存。

    2026-09-27：地址提取后若消费失败/崩溃，extracted 标记会让地址永久丢失。
    该函数供恢复流程显式调用：只释放 extracted 前缀的标记，不影响已消费地址。
    2026-10-08（批 A）：默认只清 used_for 保留用户备注；clear_remark=True 才一并清 remark。
    2026-12-12（主人指令：ddg 设计有问题就改）：单纯还回池会让同一个死地址被反复提取
    —— 提取顺序改成最新优先后，还必须给失败地址记一次 + 冷却，否则多 worker 会一直
    抢同一个收不到信的别名。fail_count>=3 后提取 SQL 永久跳过（见 db_hard_fail_address）。
    """
    conn = _db()
    set_clause = "used_for=NULL, remark=NULL" if clear_remark else "used_for=NULL"
    now = time.time()
    cur = conn.execute(
        f"UPDATE addresses SET {set_clause}, "
        "fail_count=COALESCE(fail_count,0)+1, last_fail_at=?, cooldown_until=? "
        "WHERE address=? AND used_for LIKE 'extracted:%'",
        (now, now + 1800, address))     # 冷却 30 分钟，跨 worker 不再抢同一个
    conn.commit()
    return cur.rowcount > 0


def db_fail_address(address: str, reason: str = "", cooldown: float = 3600.0,
                    hard: bool = False) -> bool:
    """给地址记一次失败（不改 used_for，保持已提取状态）。

    注册链路 wait-otp 超时 = 该别名转发已死（DDG 仍报 active）。记满了 3 次后
    提取 SQL 自动跳过它，避免整池被一批死别名拖住。
    hard=True 时直接锁死（used_for='muse_exists'），用于"该邮箱已存在 Muse 账号"
    这类终态——重复提取只会撞 has_muse_account 白烧出口和邀请码。
    """
    addr = (address or "").strip()
    if not addr:
        return False
    conn = _db()
    now = time.time()
    if hard:
        cur = conn.execute(
            "UPDATE addresses SET used_for=?, fail_reason=?, last_fail_at=?, "
            "fail_count=COALESCE(fail_count,0)+1, cooldown_until=? WHERE address=?",
            ("muse_exists:%s" % (reason or "already_registered"), reason or "",
             now, now + 86400 * 365, addr))
    else:
        cur = conn.execute(
            "UPDATE addresses SET fail_count=COALESCE(fail_count,0)+1, last_fail_at=?, "
            "cooldown_until=?, fail_reason=? WHERE address=?",
            (now, now + cooldown, (reason or "")[:200], addr))
    conn.commit()
    return cur.rowcount > 0


def db_release_extracted_batch(prefix: str = "", clear_remark: bool = False) -> int:
    """批量释放一批 extracted 地址（prefix 为空=全部已提取未消费）。返回释放数。

    prefix 语义保持旧约定：与 remark（提取批次标签）精确匹配定位批次；
    2026-10-08（批 A）默认只清 used_for 保留 remark，clear_remark=True 才清。
    """
    conn = _db()
    set_clause = "used_for=NULL, remark=NULL" if clear_remark else "used_for=NULL"
    if prefix:
        cur = conn.execute(
            f"UPDATE addresses SET {set_clause} "
            "WHERE used_for LIKE 'extracted:%' AND remark=?",
            (prefix,))
    else:
        cur = conn.execute(
            f"UPDATE addresses SET {set_clause} "
            "WHERE used_for LIKE 'extracted:%'")
    conn.commit()
    return cur.rowcount


# ---------- 子号元数据 + 批量导入统计 + 反向别名（Qwacky/Duckmail 借鉴） ----------

# Qwacky 规则: ^[a-z0-9._-]{1,64}$；额外禁止首尾 '.' 与连续 '..'
_ALIAS_RE = re.compile(r"[a-z0-9._-]{1,64}")
_DUCK_SUFFIX = "@duck.com"


def normalize_alias_ex(text: str) -> tuple[str, str]:
    """归一化子号别名，返回 (别名, 错误原因)；成功时错误原因为 ''。

    2026-10-08（中危修复）：预编译正则 + 拒绝首尾 '.'/连续 '..' + 非 duck 域名报因。"""
    s = (text or "").strip().lower()
    if s.endswith(_DUCK_SUFFIX):
        s = s[:-len(_DUCK_SUFFIX)]
    if not s:
        return "", "empty"
    if "@" in s:
        return "", "non_duck_domain"      # 如 a@gmail.com：只支持 @duck.com
    if not _ALIAS_RE.fullmatch(s):
        return "", "invalid_chars_or_length"
    if s.startswith(".") or s.endswith(".") or ".." in s:
        return "", "bad_dot_position"
    return s, ""


def normalize_alias(text: str) -> str:
    """归一化子号别名：去空格/转小写/剥 @duck.com 后缀。返回规范化别名或 ''。"""
    return normalize_alias_ex(text)[0]


def _import_stats_conn(conn: sqlite3.Connection, text: str) -> dict:
    """在给定连接（调用方负责事务）上解析并统计三分类。"""
    import re as _re
    # 2026-10-08（中危修复）：全表载入 → 分批只查候选（大库内存压力小）
    # 候选须先规范化为完整地址（normalize_alias→@duck.com），才能命中库里 key
    raw_items = [x for x in _re.split(r"[\r\n,;]+", text or "") if x and x.strip()]
    cands: list[str] = []
    for raw in raw_items:
        norm = normalize_alias(raw)
        if norm:
            cands.append(f"{norm}@duck.com")
    cands = list(dict.fromkeys(cands))
    existing: set = set()
    for i in range(0, len(cands), 500):
        part = cands[i:i + 500]
        ph = ",".join("?" * len(part))
        for (addr,) in conn.execute(
                f"SELECT address FROM addresses WHERE address IN ({ph})", part):
            existing.add(addr)
    seen: set = set()
    count = duplicates = invalid = 0
    valid_items: list[str] = []
    for raw in raw_items:
        raw = (raw or "").strip()
        if not raw:
            continue
        norm = normalize_alias(raw)
        if not norm:
            invalid += 1
            continue
        full = f"{norm}@duck.com"
        count += 1
        if full in seen or full in existing:
            duplicates += 1
            continue
        seen.add(full)
        valid_items.append(full)
    return {"count": count, "valid": len(valid_items), "duplicates": duplicates,
            "invalid": invalid, "items": valid_items}


def import_addresses_stats(text: str) -> dict:
    """批量导入三分类统计（只统计不入库，预览用，不作为 commit 依据）：{count, duplicates, invalid, valid, items}。
    参考 Qwacky 导入逻辑：按 [\\r\\n,;]+ 分隔 → 归一化 → 库内去重 → 报告。"""
    return _import_stats_conn(_db(), text)


def import_addresses_commit(text: str, username: str = "") -> dict:
    """批量导入子号并入库（带 username 关联）。返回三分类统计。

    2026-10-08（批 A，6 模型交叉）：统计与插入在同一写事务（BEGIN IMMEDIATE）内完成，
    消除多进程 TOCTOU（并发导入同一批地址时，插入数按事务内快照准确统计）。
    """
    if not username or not username.strip():
        raise ValueError("username 不能为空；请关联有效 DDG 账号后再导入")
    username = username.strip()
    conn = _db()
    if conn.in_transaction:
        conn.rollback()  # 清残留事务（rollback 比 commit 安全，不越权提交）
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM accounts WHERE username=?", (username,)).fetchone():
            raise ValueError(f"username 不存在于账号池: {username}")
        # 事务内重新统计（持写锁，其他进程无法并发插入，统计准确）
        st = _import_stats_conn(conn, text)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        inserted = 0
        for full in st["items"]:
            cur = conn.execute(
                "INSERT OR IGNORE INTO addresses(address, username, created_at, used_for, remark) "
                "VALUES(?,?,?,?,?)",
                (full, username, now, "", ""))
            inserted += cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    st["inserted"] = inserted
    return st


# 2026-10-08（中危修复）：系统前缀 remark 不得被 set_address_meta 覆盖
_SYS_REMARK_PREFIXES = ("extracted:", "deleted:")
_NOTE_MAX = 200


def set_address_meta(address: str, tags: str = "", note: str = "") -> bool:
    """保存子号元数据：tags（逗号分隔字符串）+ note（remark 列）。返回是否命中行。

    2026-10-08（中危修复）：note 限长 200、去控制字符；remark 带系统前缀
    （extracted:/deleted:）时只更新 tags，不覆盖系统标记。"""
    note = re.sub(r"[\x00-\x1f\x7f]", " ", note or "").strip()
    if len(note) > _NOTE_MAX:
        raise ValueError(f"note 超过 {_NOTE_MAX} 字符")
    conn = _db()
    like = " OR ".join("remark LIKE ?" for _ in _SYS_REMARK_PREFIXES)
    cur = conn.execute(
        f"UPDATE addresses SET tags=?, "
        f"remark=CASE WHEN remark IS NOT NULL AND remark<>'' AND ({like}) "
        f"THEN remark ELSE ? END WHERE address=?",
        (tags or "", *[p + "%" for p in _SYS_REMARK_PREFIXES], note, address))
    conn.commit()
    return cur.rowcount > 0


_RCPT_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}$")
_DUCK_USER_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]{0,63}$")


def reverse_alias(recipient: str, duck_user: str) -> str:
    """DDG 反向别名：recipient 首个 @ 换成 _at_ + _duckuser@duck.com。
    例: hoge@gmail.com + my-duck → hoge_at_gmail.com_my-duck@duck.com

    2026-10-08（中危修复）：严格校验——单个 @、无空白、域名合法；duck_user 仅限安全字符。"""
    r = (recipient or "").strip().lower()
    u = (duck_user or "").strip().lower()
    if r.count("@") != 1 or not _RCPT_RE.match(r):
        raise ValueError("recipient 非法：需为单个 @ 且无空白的邮箱地址")
    if not _DUCK_USER_RE.match(u):
        raise ValueError("duck_user 非法：仅限字母数字/_/./-，且不能为空")
    return r.replace("@", "_at_", 1) + f"_{u}@duck.com"


def db_accounts() -> list[tuple]:
    conn = _db()
    rows = conn.execute(
        "SELECT username,email,personal_duck,created_at FROM accounts "
        "ORDER BY created_at DESC").fetchall()
    return rows


def db_addresses(limit: int = 50, unused: bool = False) -> list[tuple]:
    # 2026-10-08（中危修复）：limit 类型校验 + 范围限制 1~500
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit 必须为整数")
    limit = max(1, min(limit, 500))
    conn = _db()
    sql = "SELECT address,username,created_at,used_for FROM addresses"
    if unused:
        sql += " WHERE used_for IS NULL OR used_for=''"
    sql += " ORDER BY created_at DESC LIMIT ?"
    rows = conn.execute(sql, (limit,)).fetchall()
    return rows


def db_unused_count() -> int:
    conn = _db()
    n = conn.execute(
        "SELECT count(*) FROM addresses WHERE used_for IS NULL OR used_for=''").fetchone()[0]
    return n


def db_healthy_unused_count(ttl: float = 43200) -> Optional[int]:
    """healthy 口径未提取数：remote_active=1 且检查未过期（fail-closed 可提口径）。

    2026-10-06（3 模型交叉）：supply/prod 水位必须用此口径——raw unused 高但
    healthy=0 时（近空/TTL 过期）补货不触发，是今日 14:08 空池事故没被自动挡住的原因。
    2026-10-08（claude+6模型交叉）：查询失败返回 None（不得当 0），调用方按未知处理不补货。
    """
    conn = _db()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM addresses a JOIN accounts ac ON ac.username=a.username "
            "WHERE (a.used_for IS NULL OR a.used_for='') "
            "AND COALESCE(ac.forwarding_enabled,0)=1 AND a.remote_active=1 "
            "AND a.active_checked_at >= ?", (time.time() - ttl,)).fetchone()[0]
        return n
    except Exception as e:
        logger.warning(f"[db_healthy_unused_count] 查询失败（不视为空池）: {type(e).__name__}: {e}")
        return None


# ---------- DDG API ----------

def gen_username(max_try: int = 5) -> str:
    # 2026-09-24 修复：duck 前缀被 DDG 全局风控（实测 duckXXX dry_run=418 ERR_BN_LIMIT，
    # uXXX/纯随机=200 valid）。批量工具都爱用 duck+随机命名 → DDG 直接拒。
    # 2026-10-08（中危修复）：生成后查库去重（最多 5 次），防撞库
    for _ in range(max_try):
        u = "".join(random.choices(string.ascii_lowercase, k=11))
        try:
            if not _db().execute(
                    "SELECT 1 FROM accounts WHERE username=?", (u,)).fetchone():
                return u
        except Exception:
            return u  # 查重失败放行，交给 UNIQUE 约束兜底
    return u  # 极小概率 5 次全撞


def api_validate_email(http: _HTTP, email: str) -> tuple[int, dict]:
    """域级预检端点（2026-10-06 HAR 发现）：GET /api/auth/validate-email-address?email=xxx。
    真实 App 在 dry_run 后 signup 前调用一次。空响应/error = 域被 DDG 域策略拒绝（封禁域型）。"""
    return http.req(
        f"{API_AUTH}/validate-email-address?email={urllib.parse.quote(email)}", "GET",
        headers={"Origin": "https://duckduckgo.com", "Referer": "https://duckduckgo.com/"})


_DOMAIN_CHECK_TTL = 6 * 3600   # 域预检缓存 TTL（真实 App 每会话只调 1 次）
_DOMAIN_INVALID_TTL = 1800     # 2026-10-08（中危修复）：invalid 短 TTL（30min），到期自动复验


def domain_check_get(domain: str):
    """读域预检缓存：返回 None(未缓存/过期) / 'valid' / 'invalid'。meta 表持久化跨进程。"""
    try:
        _meta_table()
        row = _db().execute(
            "SELECT value FROM meta WHERE key=?", (f"domain_check:{domain}",)).fetchone()
        if row and row[0]:
            import json as _json
            d = _json.loads(row[0])
            # invalid 用短 TTL，到期重新预检（防风控抖动误杀整域后长期不可用）
            _t = _DOMAIN_INVALID_TTL if d.get("result") == "invalid" else _DOMAIN_CHECK_TTL
            if d.get("ts", 0) > time.time() - _t:
                return d.get("result")
    except Exception:
        try:
            logger.debug(f"[域预检] 读缓存失败 {domain}")
        except Exception:
            pass
    return None


def domain_check_set(domain: str, result: str, reason: str = "") -> None:
    """写域预检缓存（valid/invalid）。invalid 记录 reason 供诊断。"""
    try:
        _meta_table()
        import json as _json
        _db().execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"domain_check:{domain}",
             _json.dumps({"ts": time.time(), "result": result, "reason": reason})))
        _db().commit()
    except Exception:
        pass


def domain_validate_now(http: _HTTP, domain: str, proxy: str = "",
                        sample_email: str = "") -> str:
    """对某域做一次 validate 预检（同 http 会话/出口）：返回 'valid' / 'invalid' / 'unknown'。"""
    sample = sample_email or f"probe{random.randint(10**8, 10**9 - 1)}@{domain}"
    code, d = api_validate_email(http, sample)
    if code == 200 and isinstance(d, dict) and d.get("valid") is True:
        domain_check_set(domain, "valid")
        return "valid"
    if code != 200:
        # 网络错误(0)/限流/风控/服务端错误：不判为域拒绝，也不缓存（dry_run 仍会兜底）
        return "unknown"
    # 2026-10-08（中危修复）：200 但非 valid 时换随机样本二次复验，
    # 两次都确认才缓存 invalid——防风控/抖动畸形 200 误杀整域
    time.sleep(random.uniform(1.0, 2.0))
    code2, d2 = api_validate_email(http, f"probe{random.randint(10**8, 10**9 - 1)}@{domain}")
    if code2 == 200 and isinstance(d2, dict) and d2.get("valid") is True:
        domain_check_set(domain, "valid")
        return "valid"
    if code2 != 200:
        return "unknown"  # 复验遇到限流/网络错误：不缓存，下次再测
    # 仅 200 且两次均非 valid 才视为域被拒（封禁域空响应 / 域策略 error）
    reason = json.dumps(d, ensure_ascii=False)[:120] if isinstance(d, dict) else str(d)[:120] or f"http_{code}"
    domain_check_set(domain, "invalid", reason)
    logger.warning(f"[域预检] {domain} 连续2次 validate 异常（{reason}），标记 invalid（{_DOMAIN_INVALID_TTL // 60}min 后复验）")
    return "invalid"


def api_dry_run(http: _HTTP, user: str, email: str) -> tuple[int, dict]:
    body = urllib.parse.urlencode({
        "user": user, "email": email,
        "disable_secure_reply": "1", "dry_run": "1",
    }).encode()
    return http.req(f"{API_AUTH}/signup", "POST", body,
                    headers={"Content-Type": "application/x-www-form-urlencoded",
                             "Origin": "https://duckduckgo.com",
                             "Referer": "https://duckduckgo.com/"})


def api_signup(http: _HTTP, user: str, email: str,
               ca: str = "", cp: str = "", disable_secure_reply: str = "0") -> tuple[int, dict]:
    fields = {"user": user, "email": email, "disable_secure_reply": disable_secure_reply}
    if ca and cp:
        fields["ca"] = ca
        fields["cp"] = cp
    body = urllib.parse.urlencode(fields).encode()
    return http.req(f"{API_AUTH}/signup", "POST", body,
                    headers={"Content-Type": "application/x-www-form-urlencoded",
                             "Origin": "https://duckduckgo.com",
                             "Referer": "https://duckduckgo.com/"})


def api_verify(http: _HTTP, user: str, otp: str) -> tuple[int, dict]:
    # 2026-10-08（中危修复）：user 也必须 quote（safe=''），防 & / # 注入额外参数
    url = (f"{API_EMAIL}/verify?otp={urllib.parse.quote(otp, safe='')}"
           f"&user={urllib.parse.quote(user, safe='')}")
    return http.req(url, "GET")


def api_dashboard(http: _HTTP, token: str) -> tuple[int, dict]:
    return http.req(f"{API_EMAIL}/dashboard", "GET",
                    headers={"Authorization": f"Bearer {token}"})


def api_generate_address(http: _HTTP, at: str) -> tuple[int, dict]:
    return http.req(f"{API_EMAIL}/addresses", "POST", b"",
                    headers={"Authorization": f"Bearer {at}",
                             "Origin": "https://duckduckgo.com",
                             "Referer": "https://duckduckgo.com/"})


# ---------- 别名 active 健康检查（2026-10-05，逆向报告 9.1 实测端点） ----------

def api_address_active(http: _HTTP, local_addr: str, at: str = "",
                       timeout: int = 30) -> tuple[int, dict]:
    """GET /api/email/addresses?address=<local> 查询别名激活状态。

    address 必须传纯 local 部分（不带 @duck.com），带后缀返回 404 not_found。
    at=母号 access_token，作为 Bearer 鉴权（缺省会 401）。
    timeout 可压低（提取补查传 8s，防死代理拖 94s）。
    返回 (code, resp_json)。
    """
    headers = {}
    if at:
        headers["Authorization"] = f"Bearer {at}"
    return http.req(f"{API_EMAIL}/addresses?address={urllib.parse.quote(local_addr)}",
                    "GET", None, headers=headers or None, timeout=timeout)


def health_check_one(username: str, local_addr: str, fp: str = "",
                     proxy: str = "", timeout: int = 30,
                     ttl: float | None = None) -> dict:
    """单个地址健康检查：GET active -> 写回 addresses(remote_active/checked_at/error)。

    401 不把地址标 inactive（可能是母号 token 失效，不是地址停用）；
    429/网络错误只记 error，保留上次结论，避免误杀健康地址。
    2026-10-08（中危修复）：ttl 参数与 db_health_candidates(ttl=) 对齐；
    错误分支偏移 clamp>=0，时间戳不落未来。
    """
    _ttl = _HEALTH_TTL if ttl is None else ttl
    _off = max(0.0, float(_ttl) - _ERR_RECHECK_TTL)
    at = None
    try:
        conn = _db()
        row = conn.execute(
            "SELECT access_token FROM accounts WHERE username=?", (username,)).fetchone()
        at = row[0] if row else None
    except Exception as e:
        # 2026-10-08（中危修复）：读 token 异常加日志（不输出 token）
        try:
            logger.warning(f"[健康检查] 读取母号 token 失败 user={username}: {type(e).__name__}: {e}")
        except Exception:
            pass
        at = None
    if not at:
        return {"local": local_addr, "code": 0, "active": None, "error": "无母号token"}
    http = _HTTP(proxy or PROXY_DEFAULT, imp=(fp or None))
    try:
        code, d = api_address_active(http, local_addr, at, timeout=timeout)
    except (OSError, TimeoutError) as e:
        # 2026-10-08（中危修复）：明确的网络类异常 warning；其余异常带堆栈记录（疑似代码 bug）
        try:
            logger.warning(f"[健康检查] {local_addr} 网络异常: {type(e).__name__}: {e}")
        except Exception:
            pass
        code, d = 0, {}
    except Exception:
        try:
            logger.exception(f"[健康检查] {local_addr} 未预期异常（疑似代码 bug）")
        except Exception:
            pass
        code, d = 0, {}
    finally:
        try:
            http.close()
        except Exception:
            pass
    active = None
    error = ""
    if code == 200 and isinstance(d, dict) and "active" in d:
        active = 1 if d.get("active") else 0
    elif code == 401:
        error = "token_invalid_or_semantics"
    elif code == 404:
        error = "address_not_found"
    elif code == 429:
        error = "rate_limited"
    elif code == 0:
        error = "network_error"
    else:
        error = f"http_{code}"
    try:
        conn = _db()
        if active is not None:
            # 仅 200 且含 active 字段：写 remote_active
            conn.execute(
                "UPDATE addresses SET remote_active=?, active_checked_at=?, "
                "active_check_error=? WHERE address=?",
                (active, time.time(), error or None, f"{local_addr}@duck.com"))
        elif code == 404:
            # 地址在 DDG 侧已不存在（死地址）：明确置 0（批 B 6 模型：404 放行会白烧号）
            conn.execute(
                "UPDATE addresses SET remote_active=0, active_checked_at=?, "
                "active_check_error=? WHERE address=?",
                (time.time(), error or None, f"{local_addr}@duck.com"))
        elif code == 0 or code == 401 or code == 429 or code >= 500:
            # 瞬时/鉴权错误：只写 checked_at（提前到期以便短时重查）+ error，不覆盖 remote_active
            conn.execute(
                "UPDATE addresses SET active_checked_at=?, active_check_error=? WHERE address=?",
                (time.time() - _off, error or None,
                 f"{local_addr}@duck.com"))
        else:
            # 其他 4xx / 200 缺 active 字段：只写 checked_at+error，保留原 remote_active，按正常 TTL 重查
            conn.execute(
                "UPDATE addresses SET active_checked_at=?, active_check_error=? WHERE address=?",
                (time.time(), error or None, f"{local_addr}@duck.com"))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return {"local": local_addr, "code": code, "active": active, "error": error}


def db_health_candidates(limit: int = 10, ttl: float = 43200) -> list:
    """选需检查的未提取地址：checked_at 为空或过期，选中后立即 claim 占位。

    2026-10-08（批 B，6 模型交叉）：BEGIN IMMEDIATE 内 SELECT+claim 原子化防多进程
    重复选取；claim 用 5 分钟租约（checked_at=now-ttl+300，崩溃后短时回收）+ 
    active_check_error='checking' 标记（提取侧排除，防旧健康被延寿误提）。
    返回 [(address, username, fingerprint, local)]，最多 limit 个。
    """
    conn = _db()
    try:
        if conn.in_transaction:
            conn.rollback()  # 清未知残留（比 commit 安全，不越权提交调用方数据）
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT a.address, a.username, COALESCE(ac.fingerprint,''), "
            "substr(a.address, 1, instr(a.address,'@')-1) FROM addresses a "
            "JOIN accounts ac ON ac.username=a.username "
            "WHERE (a.used_for IS NULL OR a.used_for='') "
            "AND COALESCE(ac.status,'') NOT IN ('deleted','bind_lost') "
            "AND COALESCE(ac.forwarding_enabled,0)=1 "
            "AND (a.active_checked_at IS NULL OR a.active_checked_at < ?) "
            "ORDER BY COALESCE(a.active_checked_at,0) ASC LIMIT ?",
            (time.time() - ttl, limit)).fetchall()
        # claim：5 分钟租约占位（检查中），写回时 health_check_one 覆盖为最终值
        addrs = [r[0] for r in rows]
        now = time.time()
        for i in range(0, len(addrs), 800):
            chunk = addrs[i:i + 800]
            conn.execute(
                f"UPDATE addresses SET active_checked_at=?, active_check_error='checking' "
                f"WHERE address IN ({','.join('?' * len(chunk))})",
                [now - ttl + 300] + chunk)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        rows = []
    return rows


def db_health_check_once(limit: int = 10, max_workers: int = 3,
                         ttl: float = 43200, proxy: str = "",
                         timeout: int = 30) -> dict:
    """一轮健康检查：候选 -> 低并发 GET active -> 写回。

    返回 {checked, ok, inactive, err}。QPS 受 max_workers + 每轮 limit 限制。
    """
    cands = db_health_candidates(limit, ttl)
    if not cands:
        return {"checked": 0, "ok": 0, "inactive": 0, "err": 0}
    import concurrent.futures as _cf
    from collections import defaultdict
    # 2026-10-08（中危修复）：同一母号的候选合并为一组串行请求（间隔 0.3~0.8s），
    # 避免多线程同时打同一 token 触发 429；整组任务失败按地址数计入 err，统计不丢。
    groups: dict = defaultdict(list)
    for _addr, u, fp, local in cands:
        groups[u].append((fp, local))

    def _run_group(u, items):
        out = []
        for i, (fp, local) in enumerate(items):
            if i:
                time.sleep(random.uniform(0.3, 0.8))
            try:
                out.append(health_check_one(u, local, fp, proxy, timeout, ttl))
            except Exception as e:
                try:
                    logger.warning(f"[health] {local} 检查异常: {e}")
                except Exception:
                    pass
                out.append({"local": local, "code": 0, "active": None,
                            "error": f"exception:{type(e).__name__}"})
        return out

    results = []
    lost = 0  # 整组任务失败时未拿到结果的地址数，计入 err
    with _cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(_run_group, u, items): len(items) for u, items in groups.items()}
        for f in _cf.as_completed(futs):
            try:
                results.extend(f.result())
            except Exception as e:
                lost += futs[f]
                try:
                    logger.error(f"[health] 分组任务异常: {e}")
                except Exception:
                    pass
    ok = sum(1 for r in results if r.get("active") == 1)
    inactive = sum(1 for r in results if r.get("active") == 0)
    err = len(results) - ok - inactive + lost
    return {"checked": len(results) + lost, "ok": ok, "inactive": inactive, "err": err}


# ---------- captcha 视觉识别（自建视觉网关） ----------

def save_captcha_samples(cp: str, tiles: list[str], imgs: list[bytes],
                         label_map: dict) -> None:
    """把一轮验证码的 9 张 tile 落盘，供本地训练鸭子二分类模型。

    labels: {tid: 1(有鸭子)/0(没有)}（视觉网关判定，挑战通过后由
    mark_captcha_ok() 确认为真值）。目录名用 cp 的 md5（cp 本身 296 字符
    超文件系统 255 限制），完整 cp 存 labels.json 里。
    2026-10-08（批 C）：labels.json 原子写 + 已 verified 的真值不被覆盖回 False。
    """
    try:
        d = os.path.join(SAMPLE_DIR, hashlib.md5(cp.encode()).hexdigest())
        os.makedirs(os.path.join(d, "tiles"), exist_ok=True)
        for tid, img in zip(tiles, imgs):
            p = os.path.join(d, "tiles", f"{tid}.jpg")
            if not os.path.exists(p):
                with open(p, "wb") as f:
                    f.write(img)
        meta = {"cp": cp, "labels": label_map, "verified_ok": False,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        lp = os.path.join(d, "labels.json")
        with _SAMPLE_LOCK:
            if os.path.exists(lp):
                try:
                    with open(lp, encoding="utf-8") as f:
                        old = json.load(f)
                except Exception:
                    old = {}
                if old.get("verified_ok"):
                    return  # 已验证的真值不得被覆盖回 False
            _atomic_write_json(lp, meta)
    except Exception as e:
        logger.warning(f"样本落盘失败: {e}")


def mark_captcha_ok(cp: str) -> None:
    """挑战通过（DDG 接受了识别答案）→ 该批次标签视为真值。（幂等）

    2026-10-08（批 C）：verified_ok 已 True 直接返回不重复回灌；labels.json 原子写。
    """
    try:
        d = os.path.join(SAMPLE_DIR, hashlib.md5(cp.encode()).hexdigest())
        p = os.path.join(d, "labels.json")
        with _SAMPLE_LOCK:
            if not os.path.exists(p):
                return
            with open(p, encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("verified_ok"):
                return  # 幂等：已标记过直接返回，不重复回灌
            meta["verified_ok"] = True
            _atomic_write_json(p, meta)  # 先落标记再回灌：宁可漏灌一次，不重复灌
        # 真值回灌知识库：这些 tid 的判定被 DDG 验证过
        with _TID_KB_LOCK:
            kb = _load_tid_kb()
            for tid, lab in (meta.get("labels") or {}).items():
                if lab not in (0, 1, True, False):
                    continue  # -1 无法判定不污染 KB
                e = kb.setdefault(tid, {"yes": 0, "no": 0})
                e["yes" if lab else "no"] += 5          # 真值权重高
                e["v_yes" if lab else "v_no"] = e.get("v_yes" if lab else "v_no", 0) + 1
            _save_tid_kb(kb)
    except Exception as e:
        logger.warning(f"mark_captcha_ok 失败: {e}")


def _load_tid_kb() -> dict:
    try:
        return json.load(open(_TID_KB_PATH))
    except Exception:
        return {}


def _save_tid_kb(kb: dict) -> None:
    tmp = _TID_KB_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(kb, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _TID_KB_PATH)
    except Exception:
        pass


def _tid_kb_vote(tid: str) -> Optional[int]:
    """知识库投票：真值票（挑战通过）≥2 直接采用；否则未验证票 ≥8 且占比 ≥80%。"""
    e = _load_tid_kb().get(tid)
    if not e:
        return None
    vy, vn = e.get("v_yes", 0), e.get("v_no", 0)
    if vy + vn >= 2:          # 已被 DDG 验证过的真值优先
        return 1 if vy >= vn else 0
    yes, no = e.get("yes", 0), e.get("no", 0)
    total = yes + no
    if total < 8:             # 未验证票需要足够多才敢用（防单次误判污染）
        return None
    if yes / total >= 0.8:
        return 1
    if no / total >= 0.8:
        return 0
    return None


def _tid_kb_record(tid: str, lab: int) -> None:
    with _TID_KB_LOCK:
        kb = _load_tid_kb()
        e = kb.setdefault(tid, {"yes": 0, "no": 0})
        e["yes" if lab else "no"] += 1
        _save_tid_kb(kb)


_VIS_SEM = threading.BoundedSemaphore(3)   # 2026-10-06：进程级视觉并发限流（自建网关 QPS 低）


def _vision_ask(http: _HTTP, image_b64: str, question: str, model: str | None = None) -> str:
    """进程级视觉并发限流（在途 <=3）：并发升档时保护自建视觉网关。"""
    with _VIS_SEM:
        return _vision_ask_raw(http, image_b64, question, model)


def _vision_ask_raw(http: _HTTP, image_b64: str, question: str, model: str | None = None) -> str:
    model = model or _vision_model()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": question},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
        ]}],
        "max_tokens": 100, "temperature": 0.0,
    }
    last_err = ""
    for attempt in range(5):
        try:
            _, d = http.req(
                f"{_vision_base()}/chat/completions", "POST",
                json.dumps(payload).encode(),
                headers={"Authorization": f"Bearer {_vision_key()}",
                         "Content-Type": "application/json"},
                timeout=120)
            content = d.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            if content:
                return content
            last_err = f"空响应: {json.dumps(d)[:150]}"
            # 限流 → 长退避后重试（自建网关 QPS 低，5 并发会打爆）
            if "rate exceeds" in last_err.lower() or "limit" in last_err.lower():
                time.sleep(5 * (attempt + 1))
                continue
        except Exception as e:
            last_err = str(e)[:150]
        time.sleep(1.5 * (attempt + 1))
    # fallback 视觉模型
    for fb in ("z-ai/glm-5.3-flash", "vision-fallback-2", "moonshotai/kimi-k3"):
        try:
            fb_payload = dict(payload, model=fb)
            _, d = http.req(
                f"{_vision_base()}/chat/completions", "POST",
                json.dumps(fb_payload).encode(),
                headers={"Authorization": f"Bearer {_vision_key()}",
                         "Content-Type": "application/json"},
                timeout=120)
            content = d.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            if content:
                return content
            if "rate exceeds" in str(d).lower():
                time.sleep(5)
        except Exception:
            continue
    raise RuntimeError(f"视觉识别失败(主5次+fallback): {last_err}")


def _parse_duck_ans(ans: str) -> int:
    """容错解析视觉模型输出：1/0、有/没有、是/否、yes/no 等。

    2026-10-08（中危修复）：按首词精确匹配——避免 startswith("1") 匹配 "10"、
    startswith("不") 把"不确定"误判为 0、"是否有/有没有"开头的提问式回答误判为 1；
    保留宽松兜底（"答案是 1/有" 等带前缀句式）。"""
    a = (ans or "").strip().lower()
    if not a:
        return -1
    first = a.split()[0].strip("，。,.:：!！?？\"'()")
    if first in ("1", "有", "有鸭", "有鸭子", "yes", "是", "存在"):
        return 1
    if first in ("0", "没有", "没", "无", "不含", "no", "否", "不是", "无鸭", "无鸭子", "没有鸭", "没有鸭子"):
        return 0
    # 宽松回退：带前缀句式（"答案是 1"/"答案有"/"结果为 0"）——仅当文本短且明确
    if first in ("答案", "结果", "结论", "答") or first.startswith("答案是"):
        if "有鸭子" in a and not any(x in a for x in ("没有", "不含", "无鸭", "不是")):
            return 1
        if any(x in a for x in ("没有鸭子", "无鸭子", "不含鸭子", "没有", "没有鸭")):
            return 0
        m = re.search(r"(?<![0-9])[01](?![0-9])", a)
        if m:
            return int(m.group(0))
    if "有鸭子" in a and not any(x in a for x in ("没有", "不含", "无鸭", "不是")):
        return 1
    if any(x in a for x in ("没有鸭子", "无鸭子", "不含鸭子", "没有")):
        return 0
    return -1   # 无法解析 → 视为识别失败，由上层决定

DUCK_QUESTION = ("图中是否有鸭子图案？任何形式的鸭子都算：真实鸭、橡皮鸭、卡通鸭、"
                 "鸭头/鸭身局部、鸭形图案或吉祥物；鹅、天鹅、鸡不算。"
                 "请只回答：1 或 0（1=有鸭子，0=没有）。")


def solve_captcha(http: _HTTP, cp: str) -> str:
    """下载 9 张 tile，流水线识别（恒定 3 并发，完成一个立刻补下一个）。

    每张 tile 用视觉网关问 5 次取多数；tiles 用主 http 串行下载（保持与
    signup 同连接同 IP，避免挑战会话被 IP 漂移打断）。
    """
    tiles = cp.split("-")
    # 2026-10-08 修复：tid 来自远端挑战数据，白名单校验防路径穿越/URL 注入；限制 9 格
    if not (1 <= len(tiles) <= 9):
        raise RuntimeError(f"captcha 图块数量非法: {len(tiles)}")
    for _tid in tiles:
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", _tid):
            raise RuntimeError(f"captcha 图块 ID 非法: {_tid[:32]!r}")
    import concurrent.futures
    # tiles 用主 http 串行下载：与 signup 同一连接/同 IP（独立 session 会换住宅 IP，
    # 导致后续 ca 提交被 DDG 判会话异常 timing_notfound）
    imgs = [http.get_bin(f"{BASE}/assets/anomaly/images/challenge/{tid}.jpg")
            for tid in tiles]

    def _judge(i: int) -> tuple[int, str]:
        tid = tiles[i]
        kb_ans = _tid_kb_vote(tid)
        if kb_ans is not None:
            logger.debug(f"    tile{i+1}: KB命中({kb_ans})")
            labels[tid] = kb_ans
            return i, ("有鸭子" if kb_ans else "没有鸭子")
        img_b64 = base64.b64encode(imgs[i]).decode()
        votes = []
        # 2026-10-08（批 C，4 模型交叉）：最多 3 次尝试凑够 2 张有效票；
        # 不足 2 票或两票分歧 → 无法判定(-1)，不写 KB（避免错误判 0 污染知识库）。
        for _ in range(3):
            if len(votes) >= 2:
                break
            ans = _vision_ask(vision_http, img_b64, DUCK_QUESTION,
                            model=_vision_model()).strip()
            vv = _parse_duck_ans(ans)
            if vv >= 0:
                votes.append(vv)
            else:
                logger.warning(f"    tile{i+1} 识别无法解析: {ans[:40]}")
        if len(votes) < 2 or votes[0] != votes[1]:
            logger.warning(f"    tile{i+1} 无法判定 votes={votes}，跳过 KB 记录")
            labels[tid] = -1   # 调用方点击判定用 labels.get(tid)==1，-1 不参与
            return i, "无法判定"
        final = votes[0]
        _tid_kb_record(tid, final)   # 累积到知识库
        logger.debug(f"    tile{i+1}: {votes} → {'有鸭子' if final else '没有鸭子'}")
        labels[tid] = final
        return i, ("有鸭子" if final else "没有鸭子")

    labels: dict[str, int] = {}
    vision_http = _HTTP("")   # 视觉网关为自建直连；DDG 请求走出口代理

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        futures: dict[concurrent.futures.Future, int] = {}
        # 先启动 3 个
        for i in range(min(3, len(tiles))):
            futures[ex.submit(_judge, i)] = i
        next_idx = 3
        while futures:
            done, _ = concurrent.futures.wait(
                futures.keys(),
                return_when=concurrent.futures.FIRST_COMPLETED)
            for fut in done:
                fut.result()   # 只等完成；答案稍后按 tiles 顺序重建
                del futures[fut]
                # 补一个新的进来，保持 3 并发
                if next_idx < len(tiles):
                    nf = ex.submit(_judge, next_idx)
                    futures[nf] = next_idx
                    next_idx += 1
    save_captcha_samples(cp, tiles, imgs, labels)
    # ca 必须按 cp 原始顺序（并发完成顺序 ≠ tile 顺序，DDG 按序校验）
    return "-".join(tid for tid in tiles if labels.get(tid) == 1)


# ---------- CF 域名邮箱（创建 + 收信） ----------

class CFAuthError(RuntimeError):
    """CF Worker 鉴权失败（401/403）：token 失效/无权限，重试无意义，直接上抛。"""

def _cf_settings() -> dict:
    """Read current WebUI CF settings on every operation; environment overrides are optional."""
    settings = {}
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_webui.json")) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        pass
    cfg = {
        "url": os.environ.get("CF_API_URL") or settings.get("cf_api_url") or CF_API_URL,
        "token": os.environ.get("CF_ADMIN_TOKEN") or settings.get("cf_admin_token") or CF_ADMIN_TOKEN,
        "domain": os.environ.get("CF_DOMAIN") or settings.get("cf_domain") or CF_DOMAIN,
        "proxy": os.environ.get("CF_PROXY") or settings.get("cf_proxy") or CF_PROXY,
    }
    # 2026-09-27：弱口令告警——落到源码默认 cfadmin 时提醒配置覆盖
    if cfg["token"] == CF_ADMIN_TOKEN and not os.environ.get("CF_ADMIN_TOKEN") \
            and not settings.get("cf_admin_token"):
        try:
            logger.warning("[cf] 正在使用源码默认 admin token（cfadmin），"
                           "建议通过 CF_ADMIN_TOKEN 环境变量或 duck_webui.json 覆盖")
        except Exception:
            pass
    return cfg


def _cf_session(proxy: str | None = None):
    """访问自有 Worker API 用 requests。"""
    import requests
    cfg = _cf_settings()
    proxy = cfg["proxy"] if proxy is None else proxy
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Content-Type": "application/json",
        "x-admin-auth": cfg["token"],
    })
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    return s


def cf_create_email(proxy: str | None = None) -> str:
    """POST /admin/new_address 创建邮箱，返回 email 地址。

    2026-09-25：绑定邮箱命名指纹化——原来固定 tmpduk 前缀，批量特征明显。
    现在随机前缀池 + enablePrefix 随机（~70% 带 tmp），长度 8-10 随机。
    2026-10-08（中危修复）：网络超时/5xx/429 有限重试（3 次）；重名 409/4xx 换名重建；
    其他 4xx 直接抛出——降低孤儿地址与瞬时失败影响。
    """
    import requests
    cfg = _cf_settings()
    # 2026-12-12：注册产号改为三域名随机分配（见配置 cf_domains），
    # 单域名连续产太多地址会被目标站按域名特征识别为批量注册。
    # 2026-12-16：可用 env CF_DOMAIN_POOL 限定注册域池（逗号分隔）；
    # 旧域仍保留在 cf_domains 名单里（只增不删），只是不再参与新注册产号，
    # 避免撞上已打满的域级配额（dry_run 418）。
    _pool_override = os.environ.get("CF_DOMAIN_POOL", "").strip()
    if _pool_override:
        _dom_pool = [d.strip().lower().lstrip("@") for d in _pool_override.split(",") if d.strip()]
    else:
        try:
            _dom_pool = sorted(_cf_domain_list())
        except Exception:
            _dom_pool = []
    if not _pool_override and cfg.get("domain"):
        _dom_pool.append(str(cfg["domain"]).lower().lstrip("@"))
    _dom_pool = list(dict.fromkeys([d for d in _dom_pool if d]))
    _domain = random.choice(_dom_pool) if _dom_pool else cfg["domain"]
    s = _cf_session(proxy)
    try:
        _prefixes = os.environ.get(
            "CF_BIND_PREFIXES",
            "duk,mvx,qza,wpn,xkl,gvt,rsh,mpl,cny,vbd,hon,kir",
        ).split(",")
        _prefixes = [x.strip() for x in _prefixes if x.strip()]

        def _gen_name():
            return random.choice(_prefixes) + "".join(
                random.choices(string.ascii_lowercase + string.digits, k=random.randint(8, 10)))

        local, enable = _gen_name(), random.random() < 0.7
        d, last_err = None, None
        for attempt in range(3):
            try:
                r = s.post(
                    f"{cfg['url']}/admin/new_address",
                    data=json.dumps({"enablePrefix": enable, "name": local, "domain": _domain}),
                    timeout=20)
            except (requests.Timeout, requests.ConnectionError) as e:
                # 超时可能服务端已建号（孤儿风险）：换名重试，记录日志
                last_err = e
                try:
                    logger.warning("CF new_address 网络异常(可能残留孤儿 %s): %s", local, e)
                except Exception:
                    pass
                local, enable = _gen_name(), random.random() < 0.7
                time.sleep(1 + attempt)
                continue
            if r.status_code == 200:
                d = r.json()
                break
            body = r.text[:200]
            if r.status_code == 409 or (400 <= r.status_code < 500 and
                                        any(k in body.lower() for k in ("exist", "duplicate", "already"))):
                local, enable = _gen_name(), random.random() < 0.7   # 重名：换名重试
                last_err = RuntimeError(f"重名 {r.status_code}: {body}")
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last_err = RuntimeError(f"{r.status_code}: {body}")
                time.sleep(1 + attempt)
                continue
            raise RuntimeError(f"CF new_address 失败 {r.status_code}: {body}")  # 其他 4xx 不重试
        if d is None:
            raise RuntimeError(f"CF new_address 重试耗尽: {last_err}")
        email = d.get("address") or d.get("email") or ""
        if not email:
            raise RuntimeError(f"CF new_address 响应缺地址: {d}")
        # 2026-09-27：校验返回地址域名与配置一致（防配置漂移串域）
        # 2026-12-12：改为校验落在三域名池内（随机分配后单域名比对会误报）
        domain = cfg["domain"].lower().lstrip("@")
        got = (email or "").split("@")[-1].lower()
        if got not in (_dom_pool or [domain]):
            raise RuntimeError(f"CF new_address 返回域名 {got} != 配置 {domain}")
        return email
    finally:
        s.close()


def _decode_mail_raw(raw) -> str:
    """CF worker 存的 raw 是 quoted-printable 编码，解码后提取 OTP 才可靠。

    2026-10-08（中危修复）：QP 失败/特征不明时尝试 base64；errors=replace 防静默丢字节。"""
    import quopri
    import base64 as _b64
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    s = str(raw)
    try:
        return quopri.decodestring(s.encode()).decode("utf-8", "replace")
    except Exception:
        pass
    # base64 特征（MIME 常见）时尝试解码
    try:
        stripped = s.strip()
        if stripped and len(stripped) % 4 == 0:
            return _b64.b64decode(stripped).decode("utf-8", "replace")
    except Exception:
        pass
    return s


def cf_wait_confirm_mail(email: str, proxy: str | None = None,
                         timeout: int = 300) -> str:
    """轮询 /admin/mails 等 DDG 确认邮件，指数退避，返回 OTP。

    注意：worker 返回的 subject 字段解析坏（'Reply-To: To: From:'），
    不能依赖 subject 匹配——对所有新邮件 decode + extract_otp 即可。
    """
    cfg = _cf_settings()
    s = _cf_session(proxy)
    deadline = time.time() + timeout
    seen: set[str] = set()
    _fail: dict = {}   # 2026-10-08（中危修复）：mid -> 解析失败次数（临时故障可重试）
    poll_interval = 3.0   # 起始间隔
    max_interval = 15.0   # 最大间隔
    try:
        while time.time() < deadline:
            try:
                r = s.get(
                    f"{cfg['url']}/admin/mails",
                    # 2026-10-03：必须带 address SQL 过滤，全量读=每次扫全表→D1 日读 500 万行超限
                    params={"limit": 30, "offset": 0, "address": email},
                    timeout=15)
                # 2026-10-08（中危修复）：401/403=token 失效/无权限，重试无意义，
                # 用专用异常上抛避免空转 300s（外层 except 区分重新 raise）
                if r.status_code in (401, 403):
                    raise CFAuthError(f"CF 鉴权失败 {r.status_code}，请检查 CF_ADMIN_TOKEN")
                if r.status_code == 200:
                    d = r.json()
                    if not isinstance(d, dict):
                        time.sleep(poll_interval)
                        poll_interval = min(max_interval, poll_interval * 1.3)
                        continue
                    mails = d.get("results") or d.get("mails") or []
                    if not isinstance(mails, list):
                        time.sleep(poll_interval)
                        poll_interval = min(max_interval, poll_interval * 1.3)
                        continue
                    for m in sorted(mails,
                                    key=lambda x: x.get("id", 0) if isinstance(x, dict) else 0,
                                    reverse=True):
                        if not isinstance(m, dict):
                            continue
                        # 2026-10-08（中危修复）：两侧小写比较，防 worker 返回大小写差异
                        if (str(m.get("address", "")) or "").strip().lower() != (email or "").strip().lower():
                            continue
                        mid = str(m.get("id", ""))
                        if not mid or mid in seen:
                            continue
                        raw = _decode_mail_raw(str(m.get("raw") or ""))
                        # 2026-09-27：限定目标收件人（防串号）——worker 按 address 过滤了，
                        # 这里再对 raw 头做二次确认；同时只处理 DDG 转发（source 含 duck.com）。
                        # 2026-10-08（中危修复）：截断上限放宽到 64KB，防长 header/multipart 误丢
                        if email and email.lower() not in raw.lower()[:65536]:
                            _fail[mid] = _fail.get(mid, 0) + 1
                            if _fail[mid] >= 3:
                                seen.add(mid)
                            continue
                        src = str(m.get("source") or "") or str(m.get("from") or "")
                        if src and "duck.com" not in src.lower():
                            _fail[mid] = _fail.get(mid, 0) + 1
                            if _fail[mid] >= 3:
                                seen.add(mid)
                            continue
                        otp = extract_otp(raw)
                        if otp:
                            seen.add(mid)
                            return otp
                        # 已解析但无 OTP：限次重试后再放弃（半截 raw 等临时性问题）
                        _fail[mid] = _fail.get(mid, 0) + 1
                        if _fail[mid] >= 3:
                            seen.add(mid)
            except CFAuthError:
                raise  # 2026-10-08 复审修复：鉴权失败直接上抛，不吞掉空转
            except Exception as e:
                logger.debug(f"    [cf] 轮询异常: {e}")
            time.sleep(poll_interval)
            poll_interval = min(max_interval, poll_interval * 1.3)
    finally:
        s.close()
    raise TimeoutError(f"CF 确认邮件超时 {timeout}s: {email}")


# ---------- DDG 确认信链接格式（2026-09-15 实测变体，兼容新旧）： ----------
#   旧: verify?otp=xxx&user=xxx
#   新: https://duckduckgo.com/email/login?otp=xxx&amp;user=xxx  (HTML 实体 &amp;)
# 2026-09-27：从「只能匹配 otp 是第一个 query 参数」改为「query 参数边界」，
# 可匹配 ?user=x&otp=... 以及 &amp;otp=... 等变体。
# 交叉验证修复：主正则要求 verify|/email/login 后必须跟 ? 或 &amp; 边界（不能是裸 otp=），
# 兜底正则 OTP_ALT_RE 处理 otp 非首参数场景（先 unescape 后已无 &amp;）。
# 2026-10-08 修复：otp= 后紧跟 3d/3D 是 QP 编码的 "="（otp=3D123456 实际 OTP=123456），
# 负向断言排除（re.I 下 (?!3d) 拦截任意大小写），交给解码阶段处理
OTP_RE = re.compile(r"(?:verify|/email/login)\?(?:[^&#]*&)*(?:&amp;)?otp=(?!3d)([a-z0-9-]+)", re.I)
OTP_ALT_RE = re.compile(r"[?&]otp=(?!3d)([a-z0-9-]+)", re.I)


def extract_otp(mail: object) -> str:
    """从邮件提取 OTP。支持 dict（{body_text/body_html/raw}）或 str（完整邮件文本）。

    CF worker 的 raw 是 quoted-printable 编码的字符串 → 需先解码再提取。
    对纯字符串先直接匹配，匹配失败再试 QP 解码（避免误解码 =XX 序列）。
    """
    def _try_extract(text: str) -> Optional[str]:
        import html as _html
        # HTML 正文中 &amp; 等实体会干扰 &user= 类后续解析，先统一 unescape
        text = _html.unescape(text)
        m = OTP_RE.search(text)
        if m:
            return m.group(1)
        m = OTP_ALT_RE.search(text)
        if m:
            return m.group(1)
        # 备用：one-time passphrase 文本行
        m2 = re.search(r"passphrase:\s*\n?\s*([a-z]+ [a-z]+ [a-z]+ [a-z]+)", text, re.I)
        if m2:
            return m2.group(1).replace(" ", "-")
        return None

    if isinstance(mail, str):
        # 先直接匹配；失败再试 QP 解码（CF raw 场景）
        result = _try_extract(mail)
        if result:
            return result
        decoded = _decode_mail_raw(mail)
        result = _try_extract(decoded)
        if result:
            return result
    elif isinstance(mail, dict):
        # 依次尝试各字段，任一命中即返回
        for k in ("body_text", "body_html"):
            v = mail.get(k)
            if v:
                result = _try_extract(v)
                if result:
                    return result
        # raw 字段是 QP 编码，必须先解码
        raw = mail.get("raw")
        if raw:
            decoded = _decode_mail_raw(raw)
            result = _try_extract(decoded)
            if result:
                return result
    else:
        text = str(mail)
        result = _try_extract(text)
        if result:
            return result
        result = _try_extract(_decode_mail_raw(text))
        if result:
            return result

    body_preview = (mail if isinstance(mail, str) else str(mail))[:300]
    raise RuntimeError(f"邮件中未找到 OTP: {body_preview}")


# ---------- Outlook 号池（绑定邮箱方案） ----------

def outlook_import_accounts(lines: list[str]) -> dict:
    """导入 outlook 4 段号（email----password----client_id----refresh_token）。

    已存在的号：refresh_token 变化才更新；否则跳过。
    2026-10-08（批 C）：BEGIN IMMEDIATE + upsert 消除 TOCTOU；
    done/in_use/disabled/failed 终态号不被无条件复活（CASE 保护），异常 rollback。
    """
    # 锁外先解析，缩短写锁持有时间
    parsed: list[tuple[str, str, str, str]] = []
    skipped = 0
    for line in lines:
        line = (line or "").strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("----")
        if len(parts) != 4:
            continue
        email, password, client_id, refresh = (p.strip() for p in parts)
        email = email.lower()
        if not email or "@" not in email or not client_id or len(refresh) < 20:
            continue
        parsed.append((email, password, client_id, refresh))
    conn = _db()
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    inserted = updated = 0
    now = time.time()
    try:
        for email, password, client_id, refresh in parsed:
            row = conn.execute(
                "SELECT refresh_token FROM outlook_accounts WHERE email=?",
                (email,)).fetchone()
            if row is not None and row[0] == refresh:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO outlook_accounts(email,password,client_id,refresh_token,"
                "status,imported_at) VALUES(?,?,?,?,'available',?) "
                "ON CONFLICT(email) DO UPDATE SET "
                "password=excluded.password, client_id=excluded.client_id, "
                "refresh_token=excluded.refresh_token, imported_at=excluded.imported_at, "
                # 终态号（done/in_use/disabled/failed）不复活，fail_reason 保留
                "status=CASE WHEN outlook_accounts.status IN ('done','in_use','disabled','failed') "
                "            THEN outlook_accounts.status ELSE 'available' END, "
                "fail_reason=CASE WHEN outlook_accounts.status IN ('done','in_use','disabled','failed') "
                "                 THEN outlook_accounts.fail_reason ELSE NULL END",
                (email, password, client_id, refresh, now))
            if row is None:
                inserted += 1
            else:
                updated += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def outlook_count(status: str = "") -> int:
    conn = _db()
    if status:
        return conn.execute(
            "SELECT count(*) FROM outlook_accounts WHERE status=?",
            (status,)).fetchone()[0]
    return conn.execute("SELECT count(*) FROM outlook_accounts").fetchone()[0]


def outlook_pick_account(domains: set | None = None) -> dict:
    """轮换取一个可用 outlook 号。并发安全：BEGIN IMMEDIATE 认领。

    domains: 域名过滤集合（用于 hotmail 池隔离；None=全部微软域）。
    """
    conn = _db()
    dom_where = ""
    dom_params: list = []
    if domains:
        ph = ",".join("?" * len(domains))
        dom_where = f" AND substr(email, instr(email,'@')+1) IN ({ph})"
        dom_params = sorted(domains)
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 2026-09-27：回收超时 in_use（进程崩溃/被杀后的孤儿占用，30 分钟未还视为过期）
        try:
            conn.execute(
                "UPDATE outlook_accounts SET status='available' "
                "WHERE status='in_use' AND last_used_at IS NOT NULL "
                "AND last_used_at < ?" + dom_where,
                (time.time() - 1800,) + (tuple(dom_params) if dom_where else ()))
        except Exception as e:
            try:
                logger.warning("    [outlook] 回收超时占用失败: %s", e)
            except Exception:
                pass
        row = conn.execute(
            "SELECT email,password,client_id,refresh_token FROM outlook_accounts "
            # 2026-10-08（中危修复）：排除已知 Token 失效号（health_status='failed'）
            f"WHERE status='available' AND COALESCE(health_status,'') != 'failed'{dom_where} "
            "ORDER BY last_used_at IS NOT NULL, "
            "last_used_at ASC LIMIT 1", dom_params).fetchone()
        if not row:
            conn.rollback()
            raise RuntimeError("Outlook 号池为空，先导入 outlook 号")
        email, password, client_id, refresh = row
        owner_ts = time.time()  # 兼作 owner token（2026-10-08：防 ABA 误释放）
        cur = conn.execute(
            "UPDATE outlook_accounts SET status='in_use', last_used_at=? "
            "WHERE email=? AND status='available'",
            (owner_ts, email))
        if cur.rowcount != 1:
            # 并发被抢走：回滚重来
            conn.rollback()
            raise RuntimeError("Outlook 号认领竞争失败，重试")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"email": email, "password": password or "",
            "client_id": client_id, "refresh_token": refresh, "owner_ts": owner_ts}


def hotmail_pick_account() -> dict:
    """轮换取一个可用 hotmail 号（限定 HOTMAIL_DOMAINS，与 outlook 池隔离）。"""
    return outlook_pick_account(domains=HOTMAIL_DOMAINS)


def outlook_release(email: str, ok: bool = True, reason: str = "",
                    owner_ts: float | None = None) -> None:
    """用完释放：成功→回 available；失败→标记 failed。

    ok=True 只处理 in_use（防止误把 done/failed 复活）；失败释放仅标记不可用。
    2026-10-08：owner_ts 传入时仅释放自己持有的占用（追加 last_used_at=owner_ts），
    防 ABA（超时回收后被新 worker 接管，旧 worker 不误释放）；None 保持旧行为。
    """
    conn = _db()
    guard, gp = ("", ()) if owner_ts is None else (
        " AND last_used_at=?", (owner_ts,))
    if ok:
        conn.execute(
            "UPDATE outlook_accounts SET status='available', fail_reason=NULL "
            "WHERE email=? AND status='in_use'" + guard, (email,) + gp)
    else:
        conn.execute(
            "UPDATE outlook_accounts SET status='failed', fail_reason=? "
            "WHERE email=? AND status='in_use'" + guard,
            (reason[:200] or "unknown", email) + gp)
    conn.commit()


def outlook_list(limit: int = 50, offset: int = 0) -> list[dict]:
    conn = _db()
    rows = conn.execute(
        "SELECT email,status,imported_at,last_used_at,fail_reason,"
        "COALESCE(health_status,''),health_checked_at,COALESCE(health_reason,'') "
        "FROM outlook_accounts ORDER BY imported_at DESC LIMIT ? OFFSET ?",
        (limit, offset)).fetchall()
    return [{"email": r[0], "status": r[1], "imported_at": r[2],
             "last_used_at": r[3], "fail_reason": r[4], "health_status": r[5],
             "health_checked_at": r[6], "health_reason": r[7]} for r in rows]


# 2026-10-08（中危修复）：明确表示凭据永久失效的特征；其余异常（超时/429/5xx/网络）按瞬时处理
_OUTLOOK_PERM_ERR = ("invalid_grant", "AADSTS70000", "AADSTS70008", "AADSTS700082",
                     "AADSTS50173", "AADSTS65001", "AADSTS50034", "interaction_required")


def _outlook_is_permanent_err(e: Exception) -> bool:
    code = getattr(e, "code", None)
    if code in (429, 500, 502, 503, 504):
        return False
    return any(k in str(e) for k in _OUTLOOK_PERM_ERR)


def outlook_check_tokens(emails: list[str]) -> dict:
    """只验证 Outlook refresh_token 能否换取 Graph access token，不读邮件、不改业务占用状态。

    2026-10-08（批 C，4 模型交叉）：三阶段拆分——读凭据→无事务网络请求→短事务批量写；
    写回带 CAS 条件（WHERE email=? AND refresh_token=?）防陈旧覆盖。
    2026-10-08（中危修复）：瞬时故障（超时/429/5xx/网络）判 status='error' 不写库，
    避免 delete_cascade 误禁用；新 refresh_token 在 CAS 事务内回写。
    """
    conn = _db()
    emails = list(dict.fromkeys(e.lower().strip() for e in emails if e and e.strip()))[:100]
    result = {}
    # 阶段 1：一次性读取凭据（纯读，不做写事务）
    rows: dict[str, tuple[str, str]] = {}
    if emails:
        ph = ",".join("?" * len(emails))
        for em, cid, rt in conn.execute(
                f"SELECT email, client_id, refresh_token FROM outlook_accounts WHERE email IN ({ph})",
                emails).fetchall():
            rows[em] = (cid, rt)
    conn.rollback()  # 结束隐式事务，不持有读快照/锁进入网络阶段
    # 阶段 2：网络请求（不持事务），单条异常独立处理
    updates = []  # (health_status, checked_at, health_reason, new_rt, email, old_rt)
    for email in emails:
        row = rows.get(email)
        if not row:
            result[email] = {"status": "missing", "reason": "主号不存在"}
            continue
        try:
            tok = _outlook_refresh_access_token(row[1], row[0], OUTLOOK_GRAPH_SCOPE)
            status, reason = "ok", ""
            new_rt = tok.get("refresh_token") if isinstance(tok, dict) else None
            if new_rt == row[1]:
                new_rt = None
        except Exception as e:
            reason, new_rt = str(e)[:200], None
            if not _outlook_is_permanent_err(e):
                # 瞬时故障：不写库、不改 health_status，避免误禁用
                result[email] = {"status": "error", "reason": reason}
                continue
            status = "failed"
        updates.append((status, time.time(), reason or None, new_rt, email, row[1]))
        result[email] = {"status": status, "reason": reason}
    # 阶段 3：短事务批量写库（CAS：refresh_token 未变才写，防陈旧覆盖新凭据；新 token 一并回写）
    if updates:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "UPDATE outlook_accounts SET health_status=?, health_checked_at=?, "
                "health_reason=?, refresh_token=COALESCE(?, refresh_token) "
                "WHERE email=? AND refresh_token=?",
                updates)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return result


def outlook_delete_cascade(emails: list[str]) -> dict:
    """软禁用已确认 Token 失效的主号（红线：不删除任何行/凭据/注册数据）。

    2026-09-27 修复：原实现 DELETE attempts/accounts/addresses/outlook_accounts/
    bind_mailboxes，会清掉已注册 DDG 母号 token 与地址池，触犯红线
    「任何自动路径不允许删 registered 行或清凭证」。改为仅标记：
    outlook_accounts.status='failed'（不再被取号）、health_status='failed'、
    accounts.status='bind_lost'、bind_mailboxes.health_status='disabled'。
    """
    conn = _db()
    emails = list(dict.fromkeys(e.lower().strip() for e in emails if e and e.strip()))[:100]
    if not emails:
        return {"outlook": 0, "accounts": 0, "addresses": 0, "attempts": 0}
    ph = ", ".join("?" * len(emails))
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 2026-10-08（中危修复）：校验放进写事务内消除 TOCTOU；lower 匹配防大小写漏
        bad = {r[0] for r in conn.execute(
            f"SELECT email FROM outlook_accounts WHERE lower(email) IN ({ph}) AND health_status='failed'",
            emails).fetchall()}
        if bad != set(emails):
            raise ValueError("只能清理已 Token 测活明确失效的勾选主号")
        now = time.time()
        # 只软禁关联到「非 done」Outlook 号的母号与绑定邮箱（done=已完成注册，保护其状态）
        active_emails = [r[0] for r in conn.execute(
            f"SELECT email FROM outlook_accounts WHERE lower(email) IN ({ph}) AND status!='done'",
            emails).fetchall()]
        # 2026-10-08（中危修复）：[soft-delete] 幂等——已有则不重复追加
        outlook = conn.execute(
            f"UPDATE outlook_accounts SET status='failed', fail_reason=CASE "
            f"WHEN instr(COALESCE(fail_reason,''),'[soft-delete]')>0 THEN fail_reason "
            f"ELSE COALESCE(fail_reason,'')||' [soft-delete]' END "
            f"WHERE lower(email) IN ({ph}) AND status!='done'", emails).rowcount
        accounts = 0
        if active_emails:
            aph = ", ".join("?" * len(active_emails))
            lowered = [e.lower() for e in active_emails]
            accounts = conn.execute(
                f"UPDATE accounts SET status='bind_lost' WHERE lower(email) IN ({aph}) "
                f"AND (status IS NULL OR status='' OR status='bind_lost')", lowered).rowcount
            conn.execute(
                f"UPDATE bind_mailboxes SET health_status='disabled', health_checked_at=?, "
                f"health_reason=CASE WHEN instr(COALESCE(health_reason,''),'[soft-delete]')>0 "
                f"THEN health_reason ELSE COALESCE(health_reason,'')||' [soft-delete]' END "
                f"WHERE lower(email) IN ({aph})", (now, *lowered))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"outlook": outlook, "accounts": accounts, "addresses": 0, "attempts": 0}


def outlook_delete(email: str) -> bool:
    """软禁用单个 outlook 号（红线：不删除行/凭据，仅标记 disabled 不再取号）。"""
    conn = _db()
    cur = conn.execute(
        "UPDATE outlook_accounts SET status='disabled', fail_reason=COALESCE(fail_reason,'')||' [soft-delete]' "
        "WHERE email=? AND status!='done'", (email,))
    conn.commit()
    return cur.rowcount > 0


# 2026-10-08（批 C）：不可恢复失败原因关键词（小写匹配）；soft-delete/Token 失效不复活
_UNRECOVERABLE_KEYWORDS = (
    "soft-delete", "soft_delete", "softdelete", "deleted",
    # 2026-10-08（复审修复）：去掉过宽的 "token"（会误伤"token 刷新超时"等可恢复失败），
    # 保留精确的 refresh_token/invalid_grant 等
    "invalid_grant", "refresh_token", "unauthorized",
    "bind_lost", "disabled",
)


def outlook_reset_failed() -> int:
    """复活可恢复的 failed 号：fail_reason 不含不可恢复关键词（soft-delete/Token 失效）。

    2026-10-08（批 C，4 模型交叉）：关键词黑名单 + 事务化；NULL fail_reason 视为可恢复
    （当前生产数据 137 个 failed 全为非 NULL '收信失败'/418，不受影响）。
    """
    conn = _db()
    def _esc(k: str) -> str:
        return k.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    conds = " AND ".join(
        "LOWER(fail_reason) NOT LIKE ? ESCAPE '\\'" for _ in _UNRECOVERABLE_KEYWORDS
    )
    params = [f"%{_esc(k)}%" for k in _UNRECOVERABLE_KEYWORDS]
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 2026-10-08（复审修复）：同时清 health_status——否则 pick 排除条件
        # (health_status != 'failed') 让复活形同无效
        cur = conn.execute(
            "UPDATE outlook_accounts SET status='available', fail_reason=NULL, "
            "health_status='', health_reason=NULL "
            "WHERE status='failed' "
            # NULL 的 fail_reason 视为可恢复；非 NULL 必须不含任何不可恢复关键词
            f"AND (fail_reason IS NULL OR ({conds}))",
            params)
        conn.commit()
        return cur.rowcount
    except Exception:
        conn.rollback()
        raise


# ---------- Outlook 收信（绑定邮箱收 DDG 确认信） ----------

def _outlook_persist_refresh_token(email: str, old_rt: str, new_rt: str) -> bool:
    if not new_rt or new_rt == old_rt:
        return False
    conn = None
    try:
        conn = _db()
        cur = conn.execute(
            "UPDATE outlook_accounts SET refresh_token=? WHERE lower(email)=lower(?) AND refresh_token=?",
            (new_rt, email, old_rt))
        conn.commit()
        if not cur.rowcount:
            logger.warning("    [outlook] refresh_token CAS 回写未更新: %s", email)
            return False
        return True
    except Exception as e:
        # 2026-10-08（中危修复）：异常 rollback，防连接残留未提交事务
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        logger.warning("    [outlook] refresh_token 回写失败 %s: %s", email, e)
        return False


def _outlook_refresh_access_token(refresh_token: str, client_id: str,
                                  scope: str) -> dict:
    """多 token 端点换 access_token（consumers 优先 → live → common）。

    consumer Outlook 号在 common 端点换出的 token 可能 scope 不对/无效，
    必须按 GPT 面板同款顺序试。
    """
    import urllib.request
    last_error = ""
    for endpoint in OUTLOOK_TOKEN_ENDPOINTS:
        try:
            body = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "scope": scope,
            }).encode()
            req = urllib.request.Request(endpoint, data=body)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode())
            if data.get("access_token"):
                return data
            last_error = f"no access_token from {endpoint}"
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")[:200]
            last_error = f"HTTP {e.code} {endpoint}: {text}"
            if e.code in (400, 401, 403):
                continue
            raise
        except Exception as e:
            last_error = f"{endpoint}: {e}"
            continue
    raise RuntimeError(f"Outlook token 获取失败 (scope={scope}): {last_error}")


def outlook_wait_confirm_mail(email: str, password: str, client_id: str,
                              refresh_token: str, timeout: int = 120,
                              issued_after: float | None = None,
                              expected_sender: str = "forwarded-by@duck.com",
                              expect_user: str = "") -> str:
    deadline = time.time() + timeout
    graph_error = None
    if client_id and refresh_token:
        try:
            return _outlook_wait_graph(email, client_id, refresh_token,
                max(1, int(deadline - time.time())), issued_after=issued_after,
                expected_sender=expected_sender, expect_user=expect_user)
        except Exception as e:
            graph_error = e
            logger.warning("    [outlook] Graph 通道结束，按剩余预算转 IMAP: %s", e)
    remaining = int(deadline - time.time())
    if remaining <= 0:
        raise TimeoutError(f"Outlook 确认邮件超时 {timeout}s: {email}") from graph_error
    try:
        return _outlook_wait_imap(email, password, client_id, refresh_token, remaining,
            issued_after=issued_after, expected_sender=expected_sender, expect_user=expect_user)
    except Exception as e:
        if graph_error is not None:
            logger.warning("    [outlook] IMAP 也失败: %s（Graph: %s）", e, graph_error)
        raise


from email.utils import parseaddr

# 2026-10-08（批 C）：DDG 官方发件域白名单（精确域）；如有其它官方发件人在此补充
_DDG_ALLOWED_DOMAINS = frozenset({"duck.com"})


def _ddg_sender_ok(sender: str, expected: str) -> bool:
    """DDG 确认信发件人判断：精确匹配 expected 或任何 @duck.com 域。

    2026-09-27 实测：DDG 确认信 From 为 support@duck.com / support-reply@duck.com /
    forwarded-by@duck.com 等多种——旧代码只匹配 expected_sender 导致确认信到了却被
    过滤掉（Graph/IMAP 都白等超时）。只要邮件的发件人是 duck.com 官方域就接受，
    再用 expect_user 精确防串号。
    2026-10-08（批 C，4 模型交叉）：parseaddr 取真实地址 + 精确 @duck.com 域
    （去掉 duck.com. 后缀匹配，不再误匹配 evilduck.com.）；expected 精确匹配也校验域。
    """
    _, addr = parseaddr((sender or "").strip())
    addr = addr.strip().lower()
    if addr.count("@") != 1:
        return False
    local, domain = addr.split("@")
    if not local or not domain:
        return False
    # 拒绝带空白/控制字符/尖括号等异常字符（防注入式伪造）
    if any(c.isspace() or c in "<>(),;\"'" for c in addr):
        return False
    if expected:
        _, exp_addr = parseaddr(expected)
        exp_addr = exp_addr.strip().lower()
        if exp_addr.count("@") != 1:
            return False
        exp_domain = exp_addr.split("@")[1]
        return addr == exp_addr and exp_domain in _DDG_ALLOWED_DOMAINS
    return domain in _DDG_ALLOWED_DOMAINS


def _outlook_wait_graph(email: str, client_id: str, refresh_token: str,
                        timeout: int = 300, *, issued_after: float | None = None,
                        expected_sender: str = "forwarded-by@duck.com", expect_user: str = "") -> str:
    import html
    import urllib.request
    deadline = time.time() + timeout
    baseline = issued_after if issued_after is not None else time.time()
    initial = refresh_token

    def _graph_refresh(rt: str):
        """graph/.default 优先，90023（无该权限）时降级 Mail.Read scope。
        2026-10-05：新批 hotmail 只有 Mail.Read 授权；Mail.Read token 可读 mailFolders。"""
        try:
            return _outlook_refresh_access_token(rt, client_id, OUTLOOK_GRAPH_SCOPE)
        except Exception:
            return _outlook_refresh_access_token(rt, client_id, OUTLOOK_MAILREAD_SCOPE)

    data = _graph_refresh(initial)
    access_token = data["access_token"]
    cached_refresh = data.get("refresh_token") or initial
    if cached_refresh != initial:
        _outlook_persist_refresh_token(email, initial, cached_refresh)
    refreshed = False
    seen = set()
    while time.time() < deadline:
        for folder in ("inbox", "junkemail"):
            try:
                params = urllib.parse.urlencode({"$top":"5", "$orderby":"receivedDateTime DESC", "$select":"id,from,body,bodyPreview,receivedDateTime"})
                req = urllib.request.Request(f"https://graph.microsoft.com/v1.0/me/mailFolders/{folder}/messages?{params}", headers={"Authorization": f"Bearer {access_token}"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    messages = json.loads(resp.read().decode()).get("value") or []
            except urllib.error.HTTPError as e:
                if e.code == 401 and not refreshed:
                    data = _graph_refresh(cached_refresh)
                    access_token = data["access_token"]
                    rotated = data.get("refresh_token") or cached_refresh
                    if rotated != cached_refresh:
                        _outlook_persist_refresh_token(email, cached_refresh, rotated)
                    cached_refresh, refreshed = rotated, True
                    continue
                if e.code in (400, 401, 403):
                    raise RuntimeError(f"Graph API 无权限: HTTP {e.code}")
                continue
            for msg in messages:
                mid = msg.get("id", "")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                try:
                    ts = datetime.fromisoformat(msg.get("receivedDateTime", "").replace("Z", "+00:00")).timestamp()
                except Exception:
                    continue
                if ts < baseline - 5:
                    continue
                sender = (((msg.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()
                if not _ddg_sender_ok(sender, expected_sender):
                    continue
                body = (msg.get("body") or {}).get("content", "") or msg.get("bodyPreview", "") or ""
                match = re.search(r"(?:[?&]otp=)([a-z0-9-]+).*?(?:[?&]user=)([a-z0-9_-]+)", html.unescape(body), re.I | re.S)
                # expect_user 为空时只按 sender+otp 提取（收件箱端点场景传 ""，此前恒超时）
                if not match or (expect_user and match.group(2).lower() != expect_user.lower()):
                    continue
                return match.group(1)
        refreshed = False
        time.sleep(4)
    raise TimeoutError(f"Outlook Graph 确认邮件超时 {timeout}s: {email}")


def _outlook_wait_imap(email: str, password: str, client_id: str,
                       refresh_token: str, timeout: int = 300, *, issued_after: float | None = None,
                       expected_sender: str = "forwarded-by@duck.com", expect_user: str = "") -> str:
    import email as _email
    import html
    import imaplib
    from email.utils import parsedate_to_datetime, parseaddr
    deadline, baseline = time.time() + timeout, (issued_after if issued_after is not None else time.time())
    token, cached_refresh, cached_at, seen = "", refresh_token, 0.0, set()
    use_xoauth2, use_password = bool(client_id and refresh_token), bool(password)
    while time.time() < deadline:
        M = None
        try:
            if use_xoauth2 and (not token or time.time() - cached_at > 2900):
                data = _outlook_refresh_access_token(cached_refresh, client_id, OUTLOOK_IMAP_SCOPE)
                token, cached_at = data["access_token"], time.time()
                rotated = data.get("refresh_token") or cached_refresh
                if rotated != cached_refresh:
                    _outlook_persist_refresh_token(email, cached_refresh, rotated)
                cached_refresh = rotated
            for host in OUTLOOK_IMAP_SERVERS:
                try:
                    M = imaplib.IMAP4_SSL(host, 993, timeout=30)
                    if use_xoauth2 and token:
                        auth = f"user={email}\x01auth=Bearer {token}\x01\x01"
                        M.authenticate("XOAUTH2", lambda _: auth.encode())
                    elif use_password:
                        M.login(email, password)
                    else:
                        M.logout(); M = None; continue
                    break
                except Exception:
                    try: M.logout()
                    except Exception: pass
                    M = None
            if not M:
                raise RuntimeError("IMAP 连接失败")
            for folder in ("INBOX", "Junk", "Junk Email", "Spam"):
                try:
                    if M.select(f'"{folder}"', readonly=True)[0] != "OK":
                        continue
                    ids = M.search(None, "ALL")[1][0].split()
                except Exception:
                    continue
                for mid in reversed(ids[-15:]):
                    key = (folder, mid)
                    if key in seen: continue
                    seen.add(key)
                    try: msg = _email.message_from_bytes(M.fetch(mid, "(BODY.PEEK[])")[1][0][1])
                    except Exception: continue
                    try: ts = parsedate_to_datetime(msg.get("Date", "")).timestamp()
                    except Exception: continue
                    if ts < baseline - 5 or not _ddg_sender_ok(
                            parseaddr(msg.get("From", ""))[1], expected_sender):
                        continue
                    body = ""
                    for part in msg.walk():
                        if part.get_content_type() in ("text/plain", "text/html"):
                            raw = part.get_payload(decode=True) or b""
                            body += raw.decode(part.get_content_charset() or "utf-8", errors="replace")
                    match = re.search(r"(?:[?&]otp=)([a-z0-9-]+).*?(?:[?&]user=)([a-z0-9_-]+)", html.unescape(body), re.I | re.S)
                    # expect_user 为空时只按 sender+otp 提取（与 Graph 分支一致，避免白等）
                    if not match or (expect_user and match.group(2).lower() != expect_user.lower()):
                        continue
                    return match.group(1)
        except Exception as e:
            logger.warning("    [outlook] IMAP 轮询异常: %s", e)
        finally:
            if M:
                try: M.logout()
                except Exception: pass
        time.sleep(3)
    raise TimeoutError(f"Outlook 确认邮件超时 {timeout}s: {email}")


# ---------- Hotmail 号池（复用微软 OAuth/IMAP 通道，替代 fmail/Temp-Mail） ----------

def hotmail_import_accounts(lines: list[str]) -> dict:
    """导入 hotmail 4 段号（email----password----client_id----refresh_token）。

    与 outlook 共用 outlook_accounts 表（微软域统一通道），按域名区分台账。
    2026-10-08（复审修复）：BEGIN IMMEDIATE + upsert 消除 TOCTOU；终态号不复活。
    """
    # 锁外先解析，缩短写锁持有时间
    parsed: list[tuple[str, str, str, str]] = []
    skipped = 0
    for line in lines:
        line = (line or "").strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("----")
        if len(parts) != 4:
            continue
        email, password, client_id, refresh = (p.strip() for p in parts)
        email = email.lower()
        if not email or "@" not in email or not client_id or len(refresh) < 20:
            continue
        dom = email.split("@")[-1].lower()
        if dom not in HOTMAIL_DOMAINS:
            skipped += 1
            continue
        parsed.append((email, password, client_id, refresh))
    conn = _db()
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    inserted = updated = 0
    now = time.time()
    try:
        for email, password, client_id, refresh in parsed:
            row = conn.execute(
                "SELECT refresh_token FROM outlook_accounts WHERE email=?",
                (email,)).fetchone()
            if row is not None and row[0] == refresh:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO outlook_accounts(email,password,client_id,refresh_token,"
                "status,imported_at) VALUES(?,?,?,?,'available',?) "
                "ON CONFLICT(email) DO UPDATE SET "
                "password=excluded.password, client_id=excluded.client_id, "
                "refresh_token=excluded.refresh_token, imported_at=excluded.imported_at, "
                # 终态号（done/in_use/disabled/failed）不复活，fail_reason 保留
                "status=CASE WHEN outlook_accounts.status IN ('done','in_use','disabled','failed') "
                "            THEN outlook_accounts.status ELSE 'available' END, "
                "fail_reason=CASE WHEN outlook_accounts.status IN ('done','in_use','disabled','failed') "
                "                 THEN outlook_accounts.fail_reason ELSE NULL END",
                (email, password, client_id, refresh, now))
            if row is None:
                inserted += 1
            else:
                updated += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def hotmail_count(status: str = "") -> int:
    conn = _db()
    if status:
        return conn.execute(
            "SELECT count(*) FROM outlook_accounts WHERE status=? AND "
            "substr(email, instr(email,'@')+1) IN (" + ",".join("?" * len(HOTMAIL_DOMAINS)) + ")",
            (status, *sorted(HOTMAIL_DOMAINS))).fetchone()[0]
    return conn.execute(
        "SELECT count(*) FROM outlook_accounts WHERE "
        "substr(email, instr(email,'@')+1) IN (" + ",".join("?" * len(HOTMAIL_DOMAINS)) + ")",
        tuple(sorted(HOTMAIL_DOMAINS))).fetchone()[0]


def hotmail_list(limit: int = 50, offset: int = 0) -> list[dict]:
    conn = _db()
    rows = conn.execute(
        "SELECT email,status,imported_at,last_used_at,fail_reason,"
        "COALESCE(health_status,''),health_checked_at,COALESCE(health_reason,'') "
        "FROM outlook_accounts WHERE "
        "substr(email, instr(email,'@')+1) IN (" + ",".join("?" * len(HOTMAIL_DOMAINS)) + ") "
        "ORDER BY imported_at DESC LIMIT ? OFFSET ?",
        (*sorted(HOTMAIL_DOMAINS), limit, offset)).fetchall()
    return [{"email": r[0], "status": r[1], "imported_at": r[2],
             "last_used_at": r[3], "fail_reason": r[4], "health_status": r[5],
             "health_checked_at": r[6], "health_reason": r[7]} for r in rows]


def hotmail_check_tokens(emails: list[str]) -> dict:
    """只验证 hotmail refresh_token 能否换 Graph access token。"""
    return outlook_check_tokens(emails)


def hotmail_reset_failed() -> int:
    return outlook_reset_failed()


def hotmail_delete(email: str) -> bool:
    return outlook_delete(email)


# ---------- iCloud 隐藏邮箱号池（一号一链接中转取件，替代 fmail/Temp-Mail） ----------

class RelayInvalid(RuntimeError):
    """relay 链接失效/非法（不可重试，需回写 failed）。"""


def _check_relay_url(url: str) -> None:
    """SSRF 防护：仅允许 http(s)、无内嵌凭据、解析 IP 必须公网（拦截内网/元数据地址）。
    策略违规抛 ValueError；DNS 临时失败抛 socket.gaierror（调用方按可重试处理）。"""
    import ipaddress
    import socket as _socket
    from urllib.parse import urlparse
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("relay_url 必须是 http(s) 且含主机名")
    if u.username or u.password:
        raise ValueError("relay_url 不允许内嵌凭据")
    port = u.port or (443 if u.scheme == "https" else 80)
    for info in _socket.getaddrinfo(u.hostname, port, proto=_socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):      # ::ffff:127.0.0.1 之类
            ip = ip.ipv4_mapped
        if not ip.is_global:                      # 拦截 loopback/私网/链路本地/保留段
            raise ValueError(f"relay_url 解析到非公网地址 {ip}")

def icloud_import_accounts(lines: list[str]) -> dict:
    """导入 iCloud 隐藏邮箱 2 段号（alias@icloud.com----relay_url）。relay_url 是敏感凭据。

    2026-10-08（批 B，6 模型交叉）：BEGIN IMMEDIATE 持锁整批导入 + upsert 撞键不抛异常；
    deleted/failed/in_use 状态不复活（CASE 保护），异常 rollback。
    """
    conn = _db()
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    inserted = updated = skipped = 0
    now = time.time()
    try:
        for line in lines:
            line = (line or "").strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("----")
            if len(parts) != 2:
                continue
            email, relay_url = (p.strip() for p in parts)
            email = email.lower()
            if not email or "@" not in email or not relay_url.startswith(("http://", "https://")):
                continue
            dom = email.split("@")[-1].lower()
            if dom not in ICLOUD_DOMAINS:
                continue
            # 已持写锁：SELECT 仅用于分类统计，无 TOCTOU
            row = conn.execute(
                "SELECT relay_url FROM icloud_accounts WHERE email=?", (email,)).fetchone()
            if row is not None and row[0] == relay_url:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO icloud_accounts(email,relay_url,status,imported_at) "
                "VALUES(?,?,'available',?) "
                "ON CONFLICT(email) DO UPDATE SET "
                "relay_url=excluded.relay_url, imported_at=excluded.imported_at, "
                # 软删/失败/占用中的号不复活，fail_reason 保留
                "status=CASE WHEN icloud_accounts.status IN ('deleted','failed','in_use') "
                "            THEN icloud_accounts.status ELSE 'available' END, "
                "fail_reason=CASE WHEN icloud_accounts.status IN ('deleted','failed','in_use') "
                "                 THEN icloud_accounts.fail_reason ELSE NULL END "
                "WHERE icloud_accounts.relay_url IS NOT excluded.relay_url",
                (email, relay_url, now))
            if row is None:
                inserted += 1
            else:
                updated += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def icloud_count(status: str = "") -> int:
    conn = _db()
    if status:
        return conn.execute(
            "SELECT count(*) FROM icloud_accounts WHERE status=?", (status,)).fetchone()[0]
    return conn.execute("SELECT count(*) FROM icloud_accounts").fetchone()[0]


def icloud_pick_account() -> dict:
    """轮换取一个可用 iCloud 号。并发安全：BEGIN IMMEDIATE 认领。"""
    conn = _db()
    if conn.in_transaction:
        conn.rollback()  # 批 B：清残留隐式事务，避免 BEGIN IMMEDIATE 冲突
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 回收超时 in_use（30 分钟未还视为过期）
        try:
            conn.execute(
                "UPDATE icloud_accounts SET status='available' "
                "WHERE status='in_use' AND last_used_at IS NOT NULL "
                "AND last_used_at < ?", (time.time() - 1800,))
        except Exception:
            pass
        row = conn.execute(
            "SELECT email, relay_url FROM icloud_accounts "
            "WHERE status='available' ORDER BY last_used_at IS NOT NULL, "
            "last_used_at ASC LIMIT 1").fetchone()
        if not row:
            conn.rollback()
            raise RuntimeError("iCloud 号池为空，先导入 iCloud 隐藏邮箱")
        email, relay_url = row
        owner_ts = time.time()  # 兼作 owner token（2026-10-08：防 ABA 误释放）
        cur = conn.execute(
            "UPDATE icloud_accounts SET status='in_use', last_used_at=? "
            "WHERE email=? AND status='available'",
            (owner_ts, email))
        if cur.rowcount != 1:
            conn.rollback()
            raise RuntimeError("iCloud 号认领竞争失败，重试")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"email": email, "relay_url": relay_url, "owner_ts": owner_ts}


def icloud_release(email: str, ok: bool = True, reason: str = "",
                   owner_ts: float | None = None) -> None:
    """用完释放：成功→回 available；失败→标记 failed。ok=True 只处理 in_use。
    2026-10-08：owner_ts 传入时仅释放自己持有的占用（追加 last_used_at=owner_ts），防 ABA。"""
    conn = _db()
    guard, gp = ("", ()) if owner_ts is None else (
        " AND last_used_at=?", (owner_ts,))
    if ok:
        conn.execute(
            "UPDATE icloud_accounts SET status='available', fail_reason=NULL "
            "WHERE email=? AND status='in_use'" + guard, (email,) + gp)
    else:
        conn.execute(
            "UPDATE icloud_accounts SET status='failed', fail_reason=? "
            "WHERE email=? AND status='in_use'" + guard,
            (reason[:200] or "unknown", email) + gp)
    conn.commit()


def icloud_check_relay(email: str) -> dict:
    """预检 iCloud 中转链接可访问性（不判空邮箱为故障）。"""
    import requests
    conn = _db()
    row = conn.execute("SELECT relay_url FROM icloud_accounts WHERE email=?", (email,)).fetchone()
    if not row:
        return {"status": "missing", "reason": "账号不存在"}
    try:
        # 2026-10-08（中危修复）：SSRF 防护——relay_url 来自导入数据，先校验公网；
        # allow_redirects=False 防重定向到内网（DNS rebinding 规避校验）
        _check_relay_url(row[0])
        r = requests.get(row[0], timeout=20, allow_redirects=False)
        if r.status_code in (200, 204):
            status, reason = "ok", ""
        elif r.status_code in (401, 403, 404, 410):
            status, reason = "failed", f"relay 失效 HTTP {r.status_code}"
        else:
            status, reason = "unknown", f"HTTP {r.status_code}"
    except ValueError as e:
        # 非法 URL/非公网：明确失败（不请求），防 SSRF
        status, reason = "failed", f"relay_url 非法: {e}"
    except Exception as e:
        status, reason = "unknown", str(e)[:200]
    conn.execute(
        "UPDATE icloud_accounts SET health_status=?, health_checked_at=?, health_reason=? "
        "WHERE email=?", (status, time.time(), reason or None, email))
    conn.commit()
    return {"status": status, "reason": reason}


def icloud_check_tokens(emails: list[str]) -> dict:
    """iCloud 预检：逐个 relay 可访问性。"""
    result = {}
    for email in emails:
        result[email] = icloud_check_relay(email)
    return result


def icloud_list(limit: int = 50, offset: int = 0) -> list[dict]:
    conn = _db()
    rows = conn.execute(
        "SELECT email,status,imported_at,last_used_at,fail_reason,"
        "COALESCE(health_status,''),health_checked_at,COALESCE(health_reason,'') "
        "FROM icloud_accounts ORDER BY imported_at DESC LIMIT ? OFFSET ?",
        (limit, offset)).fetchall()
    return [{"email": r[0], "status": r[1], "imported_at": r[2],
             "last_used_at": r[3], "fail_reason": r[4], "health_status": r[5],
             "health_checked_at": r[6], "health_reason": r[7]} for r in rows]


def icloud_delete(email: str) -> bool:
    """软禁用单个 iCloud 号（红线：不删行/凭据，仅标记 disabled）。
    2026-10-08（中危修复）：[soft-delete] 标记幂等——已有则不重复追加。"""
    conn = _db()
    cur = conn.execute(
        "UPDATE icloud_accounts SET status='disabled', fail_reason=CASE "
        "WHEN instr(COALESCE(fail_reason,''),'[soft-delete]')>0 THEN fail_reason "
        "ELSE COALESCE(fail_reason,'')||' [soft-delete]' END "
        "WHERE email=? AND status!='done'", (email,))
    conn.commit()
    return cur.rowcount > 0


def icloud_wait_confirm_mail(email: str, relay_url: str,
                             timeout: int = 300, issued_after: float | None = None) -> str:
    """轮询 iCloud relay 取件，提取 DDG 确认 OTP。

    relay_url 是隐藏邮箱专属中转页（HTML 或 JSON pickup URL）。只接受 DDG 发件人，
    用 extract_otp 提取链接 OTP。401/403/404/410 判 relay 失效；429/网络异常继续轮询。
    """
    import requests
    import re as _re
    from email.utils import parsedate_to_datetime, parseaddr
    deadline = time.time() + timeout
    baseline = issued_after if issued_after is not None else time.time() - 90
    seen: set = set()
    poll_interval = 4.0
    max_interval = 15.0
    s = requests.Session()
    # 2026-10-08（复审修复）：SSRF 防护——轮询前校验 relay_url 公网（导入数据不可信），
    # 且禁重定向防 302 引向内网/元数据地址（DNS rebinding 规避校验）
    try:
        _check_relay_url(relay_url)
    except ValueError as _vse:
        s.close()
        raise RelayInvalid(f"relay_url 非法: {_vse}")
    try:
        while time.time() < deadline:
            try:
                r = s.get(relay_url, timeout=20, params={"limit": 20}, allow_redirects=False)
                if r.status_code in (401, 403, 404, 410):
                    # 2026-10-08（中危修复）：relay 失效=不可重试，直接上抛（不再被
                    # except Exception 吞掉空转 300s）
                    raise RelayInvalid(f"iCloud relay 失效 HTTP {r.status_code}")
                if r.status_code == 429:
                    time.sleep(poll_interval)
                    poll_interval = min(max_interval, poll_interval * 1.3)
                    continue
                if r.status_code != 200:
                    time.sleep(poll_interval)
                    poll_interval = min(max_interval, poll_interval * 1.3)
                    continue
                # 解析：优先 JSON，否则 HTML
                messages = _icloud_parse_messages(r)
                for m in messages:
                    mid = m.get("id") or m.get("uid")
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    ts = m.get("ts") or 0
                    if ts and ts < baseline - 5:
                        continue
                    sender = (m.get("from") or "").lower()
                    # 2026-10-08（中危修复）：复用 _ddg_sender_ok 精确域校验
                    # （parseaddr 取真地址 + 仅 @duck.com，不再误匹配 evilduck.com.）
                    if not _ddg_sender_ok(sender, ""):
                        continue
                    body = m.get("body") or ""
                    try:
                        otp = extract_otp(body)
                    except Exception:
                        # 单封邮件未含 OTP（普通 Duck 通知/无效块）→ 继续遍历本页其余邮件，
                        # 不让一条非确认信中断本轮（2026-09-27 交叉验证修复）
                        continue
                    if otp:
                        return otp
            except RelayInvalid:
                raise
            except Exception as e:
                logger.warning(f"    [icloud] relay 轮询异常: {type(e).__name__}: {e}")
            time.sleep(poll_interval)
            poll_interval = min(max_interval, poll_interval * 1.3)
    finally:
        s.close()
    raise TimeoutError(f"iCloud 确认邮件超时 {timeout}s: {email}")


def _icloud_parse_messages(resp) -> list[dict]:
    """从 relay 响应解析邮件列表：JSON 通用扫描 + HTML 兜底。"""
    import json as _json
    import html as _html
    import re as _re
    out: list[dict] = []
    try:
        d = _json.loads(resp.text)
    except Exception:
        d = None
    if isinstance(d, dict):
        # 递归找 messages/items/results 数组
        def _walk(o):
            if isinstance(o, dict):
                for v in o.values():
                    _walk(v)
            elif isinstance(o, list):
                for v in o:
                    if isinstance(v, dict) and any(k in v for k in ("from", "sender", "body", "subject", "text")):
                        out.append({
                            "id": str(v.get("id") or v.get("uid") or ""),
                            "from": str(v.get("from") or v.get("sender") or ""),
                            "subject": str(v.get("subject") or ""),
                            "body": str(v.get("body") or v.get("text") or v.get("bodyHtml") or ""),
                            "ts": _parse_any_ts(v.get("date") or v.get("timestamp") or v.get("receivedAt") or v.get("created_at")),
                        })
                    _walk(v)
        _walk(d)
    if out:
        return out
    # HTML 兜底：剥样式/脚本后按邮件卡片找
    text = _html.unescape(re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", resp.text))
    text = re.sub(r"<[^>]+>", "\n", text)
    # 粗提取：找含 @duck.com 的块作为疑似邮件
    for blk in re.split(r"\n\s*\n", text):
        if "@duck.com" in blk or "duckduckgo" in blk.lower() or "confirm" in blk.lower():
            out.append({"id": "", "from": "support@duck.com", "subject": "",
                        "body": blk[:2000], "ts": 0})
    return out


def _parse_any_ts(v) -> float:
    if not v:
        return 0.0
    import datetime
    try:
        if isinstance(v, (int, float)):
            # 2026-10-08（复审修复）：毫秒时间戳（>1e12）转秒，两个分支不再相同
            return float(v) / 1000.0 if v > 1e12 else float(v)
        s = str(v).replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def duck_cf_proxy() -> str:
    """默认收信代理（CF/worker 场景）。"""
    return CF_PROXY


# ---------- 注册单账号 ----------

def register_one(proxy: str, verbose: bool = True, mail_source: str = "cf",
                 recover: bool = True) -> dict:
    http = _HTTP(proxy)

    log = logger.info if verbose else (lambda *a: None)
    user = email = ""
    # 2026-10-08：认领的 outlook/icloud 号统一由 finally 兜底释放（防失败滞留 in_use）
    outlook_acc: Optional[dict] = None
    icloud_acc: Optional[dict] = None
    issued_after = None  # 恢复半成品没有本次 signup 时间，收信函数用当前安全基线
    mail_credential = ""
    rec = None
    try:
        # ── 恢复半成品：signup 已创建但未验证的账号（不换号重开） ──
        # 批量任务传 recover=False：起批时已清理半成品，运行中不再消耗名额
        if recover:
            rec = attempt_find_recoverable()
            if rec:
                user, email, mail_source = rec[0], rec[1], rec[2] or mail_source
                log(f"[恢复] 继续半成品注册 user={user} email={email}")
                if mail_source == "outlook":
                    row = _db().execute(
                        "SELECT password,client_id,refresh_token FROM outlook_accounts "
                        "WHERE email=? AND "
                        "substr(email, instr(email,'@')+1) NOT IN (" + ",".join("?" * len(HOTMAIL_DOMAINS)) + ")",
                        (email, *sorted(HOTMAIL_DOMAINS))).fetchone()
                    if not row:
                        raise RuntimeError(f"恢复失败: outlook 号 {email} 不在池中")
                    outlook_acc = {"email": email, "password": row[0] or "",
                                   "client_id": row[1], "refresh_token": row[2]}
                elif mail_source == "hotmail":
                    row = _db().execute(
                        "SELECT password,client_id,refresh_token FROM outlook_accounts "
                        "WHERE email=? AND "
                        "substr(email, instr(email,'@')+1) IN (" + ",".join("?" * len(HOTMAIL_DOMAINS)) + ")",
                        (email, *sorted(HOTMAIL_DOMAINS))).fetchone()
                    if not row:
                        raise RuntimeError(f"恢复失败: hotmail 号 {email} 不在池中")
                    outlook_acc = {"email": email, "password": row[0] or "",
                                   "client_id": row[1], "refresh_token": row[2]}
                elif mail_source == "icloud":
                    row = _db().execute(
                        "SELECT relay_url FROM icloud_accounts WHERE email=?", (email,)).fetchone()
                    if not row or not row[0]:
                        raise RuntimeError(f"恢复失败: iCloud 号 {email} 不在池中")
                    mail_credential = row[0]
        if rec is None:
            if mail_source == "cf":
                email = cf_create_email()
                log(f"[0/6] CF 邮箱: {email}")
            elif mail_source == "outlook":
                outlook_acc = outlook_pick_account(domains=set(OUTLOOK_ALL_DOMAINS) - HOTMAIL_DOMAINS)
                email = outlook_acc["email"]
                log(f"[0/6] Outlook 绑定邮箱: {email}")
            elif mail_source == "hotmail":
                outlook_acc = hotmail_pick_account()
                email = outlook_acc["email"]
                log(f"[0/6] Hotmail 绑定邮箱: {email}")
            elif mail_source == "icloud":
                icloud_acc = icloud_pick_account()
                email = icloud_acc["email"]
                mail_credential = icloud_acc["relay_url"]
                bind_mailbox_upsert(email, "icloud", mail_credential)
                log(f"[0/6] iCloud 隐藏邮箱: {email}")
            else:
                raise ValueError(f"未知 mail_source: {mail_source}（仅 cf/outlook/hotmail/icloud）")
            user = gen_username()

            # 2026-10-06（HAR 多智能体）：域级预检 validate-email-address（TTL 6h 缓存）。
            # 拦截域策略拒绝（封禁域空响应/域策略 error），防 signup 白试烧绑定邮箱。
            _domain = email.split("@")[-1].lower()
            _dc = domain_check_get(_domain)
            if _dc is None:
                _dc = domain_validate_now(http, _domain)
            if _dc == "invalid":
                # 释放已认领的绑定邮箱（域被拒，号本身没坏，回 available 不滞留 in_use）
                try:
                    if mail_source in ("outlook", "hotmail") and outlook_acc:
                        outlook_release(outlook_acc.get("email") or email, ok=True)
                        log(f"[域预检] 已释放认领邮箱 {outlook_acc.get('email')}")
                    elif mail_source == "icloud" and icloud_acc:
                        icloud_release(email, ok=True)
                except Exception:
                    pass
                raise RuntimeError(f"域预检拦截: {_domain} 被 DDG 域策略拒绝")

            log(f"[1/6] 预检 user={user} email={email}")
            code, d = api_dry_run(http, user, email)
            if code == 0:   # 网络层错误（代理断连/抖动）→ 重建 session 重试一次
                log("    dry_run 网络错误，重建会话重试")
                try:
                    http.close()
                except Exception:
                    pass
                http = _HTTP(proxy)
                code, d = api_dry_run(http, user, email)
            if code != 200 or d.get("status") != "valid":
                raise RuntimeError(f"dry_run 失败 {code}: {d}")

            time.sleep(random.uniform(2, 5))   # 人工节奏：dry_run 到 signup 间隔，防 timing_block

            log("[2/6] signup")
            code, d = api_signup(http, user, email)
            if code == 200 and d.get("status") == "created":
                log("    (无挑战，直接创建)")
            elif code == 401 and d.get("error") == "rc":
                cp = d.get("c", {}).get("cp", "")
                ar = int(d.get("c", {}).get("ar") or 3)
                log(f"    触发鸭子验证码，开始识别 ({len(cp.split('-'))} tiles, ar={ar})")
                ok = False
                # 答案被拒时 DDG 会给新 cp，按实时 ar 收敛重试（不固定 +1 盲跑）
                attempt = 0
                while attempt < min(ar + 1, 4):
                    attempt += 1
                    ca = solve_captcha(http, cp)
                    log(f"    答案({attempt}): {ca}")
                    if not ca:
                        # 全判无鸭/识别失败 → 裸 signup 会触发 timing_notfound，直接放弃换外层重试
                        raise RuntimeError("验证码识别结果为空（全判无鸭/无法解析）")
                    submit_ca = ca
                    _humanize = 0.15
                    try:
                        _humanize = float(os.environ.get("DUCK_CAPTCHA_HUMANIZE", "0.15"))
                    except ValueError:
                        pass
                    _ca_parts = ca.split("-")
                    if (attempt == 1 and ar >= 3 and len(_ca_parts) == 3
                            and random.random() < _humanize):
                        wrong_pool = [tile for tile in cp.split("-") if tile not in _ca_parts]
                        if wrong_pool:
                            _ca_parts[random.randrange(len(_ca_parts))] = random.choice(wrong_pool)
                            submit_ca = "-".join(_ca_parts)
                            log("    故意提交错误答案")
                    time.sleep(random.uniform(0.5, 3.0))
                    code, d = api_signup(http, user, email, ca=submit_ca, cp=cp)
                    if code == 200 and d.get("status") == "created":
                        mark_captcha_ok(cp)   # 答案被 DDG 接受 → 这轮样本标为真值
                        _tele = 1.0
                        try:
                            _tele = float(os.environ.get("DUCK_CAPTCHA_TELEMETRY", "1"))
                        except ValueError:
                            pass
                        if _tele:
                            try:
                                event_id = random.randint(100000, 9999999)
                                tiles_clicked = urllib.parse.quote(
                                    ",".join(str(random.randint(400, 3000)) for _ in range(3)), safe="")
                                http.req(
                                    f"https://duckduckgo.com/t/tqadbt?event_id_{event_id}"
                                    f"&submittedTiming={random.randint(6000, 9000)}"
                                    f"&tilesClickedTiming={tiles_clicked}&success=true&cc=emailsignup_sl"
                                    f"&gk=none&sc=1&e=false&p={cp}", "GET", timeout=8)
                                http.req(
                                    f"https://duckduckgo.com/t/tqadbs?event_id_{event_id + 1}"
                                    f"&cc=emailsignup_sl&gk=none&sc=1&e=false&p={cp}", "GET", timeout=8)
                            except Exception:
                                pass
                        ok = True
                        log("    挑战通过，账号创建成功")
                        break
                    if code == 401 and (d.get("error") in ("icr",) or "cp" in (d.get("c") or {})):
                        new_cp = d.get("c", {}).get("cp", "")
                        new_ar = d.get("c", {}).get("ar")
                        log(f"    答案被拒(401 {attempt})，剩余 ar={new_ar}")
                        if new_ar is not None:
                            try:
                                if int(new_ar) <= 0:
                                    raise RuntimeError(f"挑战次数耗尽 ar={new_ar}")
                            except ValueError:
                                pass
                        if new_cp:
                            cp = new_cp     # 换新挑战（或同一挑战重新答）
                        continue            # ar 次数内继续重试
                    raise RuntimeError(f"挑战提交失败 {code}: {d}")
                if not ok:
                    raise RuntimeError(f"挑战提交失败(重试耗尽): {d}")
            else:
                raise RuntimeError(f"signup 失败 {code}: {d}")
            # 记录已创建（可恢复点）
            issued_after = time.time()
            attempt_record(user, email, "signup_created", proxy, mail_source)

        log("[3/6] 等确认邮件")
        if mail_source == "cf":
            otp = cf_wait_confirm_mail(email)
        elif mail_source in ("outlook", "hotmail"):
            try:
                otp = outlook_wait_confirm_mail(
                    email, outlook_acc["password"], outlook_acc["client_id"],
                    outlook_acc["refresh_token"], issued_after=issued_after, expected_sender="forwarded-by@duck.com", expect_user=user)
            except Exception as _we:
                # 2026-10-06（6 模型交叉结论）：确认信超时/拒发类失败不烧号——号本身没坏，
                # 只是 DDG 侧拒发/投递延迟，回 available 下轮可重试；token 失效等确定性坏号才标 failed。
                if isinstance(_we, TimeoutError) or "确认邮件超时" in str(_we) or "confirm mail" in str(_we).lower():
                    outlook_release(email, ok=True)   # in_use -> available（条件更新，不误伤新认领）
                    logger.warning(f"[收信] {email} 确认信超时/拒发：号回 available 不烧（{type(_we).__name__}）")
                    source_circuit_record(mail_source, False, "confirm_timeout")
                else:
                    outlook_release(email, ok=False, reason="收信失败")
                    source_circuit_record(mail_source, False, "read_fail")
                # 2026-10-08（修复#10）：熔断已在本分支记录，标记异常防外层重复记 register_fail
                try:
                    _we.counted = True
                except Exception:
                    pass
                raise
        elif mail_source == "icloud":
            try:
                otp = icloud_wait_confirm_mail(
                    email, mail_credential, issued_after=issued_after)
            except Exception:
                icloud_release(email, ok=False, reason="收信失败")
                raise
        else:
            raise ValueError(f"未知 mail_source: {mail_source}（仅 cf/outlook/hotmail/icloud）")
        log(f"    OTP: {(otp[:4] + '***') if otp else '***'}")

        log("[4/6] verify")
        code, d = api_verify(http, user, otp)
        if code != 200 or not d.get("token"):
            raise RuntimeError(f"verify 失败 {code}: {d}")
        token = d["token"]
        # 2026-10-08（修复#9）：OTP 已消耗、绑定已生效 → 标 verified_pending，
        # 后续 dashboard 失败不得降级为 failed（防邮箱被复用白烧）。
        # 注意：无密码体系（无 loginlink/重登 API），token 丢失不可补取；
        # 滞留由 attempt_reclaim_verified_pending 超 TTL 收尾（起批 + 每 50 个周期触发）
        attempt_record(user, email, "verified_pending", proxy, mail_source)

        log("[5/6] dashboard 拿 access_token")
        code, d = api_dashboard(http, token)
        if code != 200:
            raise RuntimeError(f"dashboard 失败 {code}: {d}")
        at = d.get("user", {}).get("access_token", "")
        if not at:
            raise RuntimeError(f"access_token 为空: {d}")

        verified_addr = ""
        v_code, v_d = api_generate_address(http, at)
        if v_code in (200, 201) and isinstance(v_d, dict) and v_d.get("address"):
            verified_addr = str(v_d["address"]).lower()
        elif v_code in (401, 403):
            # 账号被暂停：verify 已成功=绑定邮箱已绑该号，标 failed 防回收复用
            try:
                if mail_source in ("outlook", "hotmail"):
                    outlook_release(email, ok=False, reason="产址验证失败(账号被暂停)")
                elif mail_source == "icloud":
                    icloud_release(email, ok=False, reason="产址验证失败(账号被暂停)")
            except Exception:
                pass
            # 2026-10-08（修复#9）：被暂停是确定性失败——强制标 failed，
            # 但带 done 守卫防并发完成覆盖（attempt_mark_failed 内部条件 UPSERT）
            attempt_mark_failed(user, email, proxy, mail_source)
            raise RuntimeError(f"注册后产址验证失败 {v_code}: {str(v_d)[:150]}（账号被暂停/不可用）")
        else:
            logger.warning(f"[注册] {user} 产址验证未确认 {v_code}: {str(v_d)[:150]}，放行")

        log("[6/6] 存库")
        # 绑定主邮箱持久化：按来源保存收信恢复所需的凭据。
        bind_mailbox_upsert(email, mail_source, mail_credential)
        # 2026-09-27b：母号指纹绑定——保存实际 DDG 注册会话指纹（http 可能被 dry_run
        # 网络错误重建，必须用当前实际实例的 _imp，不能用初始局部值）
        reg_fp = getattr(http, "_imp", "") if getattr(http, "_cc", None) is not None else ""
        if not reg_fp:
            logger.warning("[注册] 母号 %s 无有效 TLS 指纹（可能回退 urllib），fingerprint 留空", user)
        conn = _db()
        # 2026-10-04 定案：register_one 成功 = 确认绑定完成 → 打标 forwarding_enabled=1。
        # 2026-10-08（修复#7，5 模型交叉）：本地台账合并单事务——要么全 done 要么全回滚，
        # 中途崩溃不留半成品；release 放主事务后，finally 兜底复写 done 防 failed 残留。
        try:
            conn.execute("BEGIN IMMEDIATE")
            db_add_account(user, email, at, reg_fp, commit=False)
            conn.execute(
                "UPDATE accounts SET forwarding_enabled=1 WHERE username=?",
                (user,))
            if verified_addr:
                conn.execute(
                    "INSERT OR IGNORE INTO addresses(address, username, created_at, remote_active, active_checked_at) "
                    "VALUES(?,?,?,?,?)",
                    (f"{verified_addr}@duck.com", user,
                     time.strftime("%Y-%m-%d %H:%M:%S"), 1, time.time()))
            attempt_record(user, email, "done", proxy, mail_source, commit=False)
            # 一个邮箱只能绑一个 DDG 母号 → 同事务标 done，不再复用
            if mail_source in ("outlook", "hotmail"):
                conn.execute(
                    "UPDATE outlook_accounts SET status='done', fail_reason=NULL "
                    "WHERE email=?", (email,))
            elif mail_source == "icloud":
                conn.execute(
                    "UPDATE icloud_accounts SET status='done', fail_reason=NULL "
                    "WHERE email=?", (email,))
            conn.commit()
        except Exception:
            conn.rollback()  # 回滚后 stage 仍是 verified_pending，不会被降级
            raise
        # 主台账已落盘；release 为尽力而为（内部自带 commit），失败不影响已 done
        try:
            if mail_source in ("outlook", "hotmail"):
                outlook_release(email, ok=False, reason="已绑定(注册成功)")
            elif mail_source == "icloud":
                icloud_release(email, ok=False, reason="已绑定(注册成功)")
        except Exception as _re:
            logger.warning(f"[注册] {user} 成功后释放邮箱异常（台账已 done，忽略）: {_re}")
        finally:
            # 2026-10-08（5 模型意见）：release 可能把状态写回 failed，finally 兜底复写 done
            try:
                conn = _db()
                if mail_source in ("outlook", "hotmail"):
                    conn.execute(
                        "UPDATE outlook_accounts SET status='done', fail_reason=NULL "
                        "WHERE email=?", (email,))
                elif mail_source == "icloud":
                    conn.execute(
                        "UPDATE icloud_accounts SET status='done', fail_reason=NULL "
                        "WHERE email=?", (email,))
                conn.commit()
            except Exception:
                pass
        log(f"✅ 注册成功: {user}@duck.com (绑定 {email})")
        source_circuit_record(mail_source, True)   # 2026-10-06：源级熔断窗口记成功
        return {"user": user, "email": email, "access_token": at,
                "recovered": bool(rec)}
    except Exception as e:
        # 2026-10-06：所有失败进熔断窗口（成功/收信失败已单独记，这里兜底其余失败类型）。
        # 确认信超时/拒发类已在收信分支记过，避免重复计数。
        # 2026-10-08（修复#10）：异常带 counted=True（收信分支已计过熔断）的不再记 register_fail
        _is_confirm = isinstance(e, TimeoutError) or "确认邮件超时" in str(e) or "confirm mail" in str(e).lower()
        if not _is_confirm and not getattr(e, "counted", False):
            # 2026-10-08（多智能体验证）：失败细分入窗——域策略/验证码/限速/暂停/网络分类
            source_circuit_record(mail_source, False, _circuit_fail_code(e, "register_fail"))
        if user:
            # 等信超时等可恢复错误 → wait_mail；确定性失败 → failed
            # 2026-10-08（修复#8，5 模型交叉）：条件 UPSERT 原子标 failed，
            # done/verified/verified_pending 不降级（消除 SELECT 竞态，DB 异常不回抛）
            # 2026-09-28 修复：确认信无 resend 机制，等信超时 = 一次性死账号
            # （邮箱已绑定 signup 但无法验证），恢复只会干等 300s 循环空耗。
            # 一律标 failed 释放注册 slot；不要留 wait_mail 给恢复逻辑。
            attempt_mark_failed(user, email, proxy, mail_source)
            # 2026-10-08（复审修复）：恢复路径的 outlook 号已绑定半成品且本次恢复失败，
            # 标 failed 防后续被 pick 复用（邮箱占用旧账号，复用它注册必白烧）
            for _acc, _rel in ((outlook_acc, outlook_release), (icloud_acc, icloud_release)):
                if (_acc and _acc.get("email") and _acc.get("owner_ts") is None
                        and mail_source in ("outlook", "hotmail", "icloud")):
                    try:
                        _rel(_acc["email"], ok=False, reason="注册恢复失败")
                    except Exception:
                        pass
        raise
    finally:
        # 2026-10-08：兜底释放认领的 outlook/icloud 号。
        # 成功路径已置 done、显式 release 已改状态 → guard(owner_ts/status='in_use') 使其 no-op；
        # 中途异常未释放 → 归还 available，防号滞留 in_use。
        # 2026-10-08（复审修复）：只释放"新认领"的号（有 owner_ts 守卫）——
        # 恢复路径的号是历史 in_use/available 复用，无条件 ok=True 会误放他人占用。
        for _acc, _rel in ((outlook_acc, outlook_release), (icloud_acc, icloud_release)):
            if _acc and _acc.get("email") and _acc.get("owner_ts") is not None:
                try:
                    _rel(_acc["email"], ok=True, owner_ts=_acc.get("owner_ts"))
                except Exception:
                    pass
        try:
            http.close()
        except Exception:
            pass


# ---------- 命令实现 ----------


# 2026-10-08（多智能体验证）熔断 fail_code 稳定集合（含历史 code，向后兼容）
CIRCUIT_FAIL_CODES = frozenset({
    "register_fail", "confirm_timeout", "read_fail",
    "domain_rejected", "captcha_failed", "rate_limited", "suspended", "network", "other"})


def _circuit_fail_code(e, default: str = "other") -> str:
    """熔断 fail_code 规范化：异常/消息/已有 code -> 稳定 code 集合。
    顺序即优先级（限速 > 账号状态 > 域策略 > 验证码 > 网络）；未命中返回 default。"""
    s = str(e or "").strip()
    if s in CIRCUIT_FAIL_CODES:
        return s
    s = s.lower()
    for code, pats in (
            ("rate_limited", ("418", "429", "err_bn", "rate limit", "too many")),
            ("suspended", ("suspend", "暂停", "banned", "disabled", "封禁", "冻结")),
            ("domain_rejected", ("invalid domain", "domain not allowed", "domain rejected", "域名")),
            ("captcha_failed", ("captcha", "识别", "验证码")),
            ("network", ("curl", "connect", "ssl", "proxy", "dns", "reset by peer", "network"))):
        if any(p in s for p in pats):
            return code
    return default if default in CIRCUIT_FAIL_CODES else "other"


def _fail_code(e) -> str:
    """失败码归一化（AIMD/指标用）：418/429/timing/90023/70000/timeout/network/captcha/other。"""
    s = str(e).lower()
    for pat, code in (("err_bn", "418"), ("418", "418"), ("429", "429"),
                      ("timing", "timing"), ("90023", "90023"), ("70000", "70000"),
                      ("超时", "timeout"), ("timeout", "timeout"),
                      ("识别", "captcha"), ("curl", "network"), ("connect", "network")):
        if pat in s:
            return code
    return "other"


def cmd_register(args) -> None:
    n = args.count or 1
    mail_source = args.mail_source or "cf"
    # 2026-10-06（6 模型交叉结论）：源级熔断——冷却/连续失败中直接拒绝启动
    if source_circuit_blocked(mail_source):
        st = source_circuit_state(mail_source)
        until = time.strftime("%H:%M:%S", time.localtime(st.get("cooldown_until", 0)))
        logger.error(f"[熔断] 邮箱源 {mail_source} 处于熔断冷却中（至 {until}，"
                     f"连续失败 {st.get('consecutive', 0)}），拒绝启动注册")
        sys.exit(2)
    # 2026-09-28 修复：wait_mail/signup_created 半成品没有 resend 机制（DDG 不会
    # 重发确认信），恢复只会干等 300s。起批前把死半成品标 failed，避免注册 slot
    # 被同一半成品循环消耗（实测 3/3 全烧在同一半成品上）。
    try:
        # 2026-10-08（批 D，4 模型交叉）：只清理 15 分钟前的"旧"半成品——
        # 避免误杀其他进程正在跑的账号（等信超时 300s << 15min，窗口安全）。
        _stale_cut = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 15 * 60))
        _db().execute(
            "UPDATE attempts SET stage='failed', updated_at=? "
            "WHERE stage IN ('wait_mail','signup_created') "
            "AND (updated_at IS NULL OR updated_at < ?)",
            (time.strftime("%Y-%m-%d %H:%M:%S"), _stale_cut))
        _db().commit()
        logger.info("[register] 已清理 15 分钟前的 wait_mail/signup_created 死半成品（无 resend 机制）")
    except Exception as ce:
        logger.warning(f"[register] 半成品清理失败(不影响注册): {ce}")
    # 2026-10-08（多智能体验证）：起批先收尾滞留的 verified_pending 死号（token 丢失不可补取）
    try:
        attempt_reclaim_verified_pending()
    except Exception:
        pass
    # 默认走环境变量 DUCK_PROXIES 或内置出口；用户显式 --proxy 时以其为准
    if getattr(args, "proxy", None) and args.proxy != PROXY_DEFAULT:
        proxies = [args.proxy]
    else:
        env_px = os.environ.get("DUCK_PROXIES", "")
        proxies = args.proxies or ([x.strip() for x in env_px.split(",") if x.strip()] or ["socks5h://127.0.0.1:1081"])
    # 2026-10-06（HAR 多智能体）：域级预检批量门——代表域未缓存时测一次，invalid 整批拒绝启动
    # 放在 proxies 初始化后（依赖 proxies[0]）
    _rep_domain = {"hotmail": "hotmail.com", "outlook": "outlook.com"}.get(mail_source)
    if _rep_domain and domain_check_get(_rep_domain) is None:
        try:
            _h = _HTTP(proxies[0])
            _r = domain_validate_now(_h, _rep_domain)
            _h.close()
        except Exception:
            _r = "unknown"
        if _r == "invalid":
            logger.error(f"[域预检] 代表域 {_rep_domain} 被 DDG 拒绝，拒绝启动注册（{mail_source} 源）")
            sys.exit(2)
    ok = 0
    # ---- 2026-10-06：并发自适应（AIMD 线程池；--concurrency 0=自动，N=固定） ----
    import concurrent.futures
    fixed_conc = int(getattr(args, "concurrency", 0) or 0)
    conc_max = max(1, min(int(os.environ.get("DUCK_REG_CONC_MAX", "16") or 16), 50))
    conc = 3
    try:
        _meta_table()
        _row = _db().execute("SELECT value FROM meta WHERE key='reg_conc_advice'").fetchone()
        if _row and _row[0]:
            conc = max(1, min(int(_row[0]), conc_max))
    except Exception:
        pass
    if fixed_conc:
        conc = max(1, min(fixed_conc, 50))
    _aimd = {"win": [], "cooldown_until": 0}
    _lk = threading.Lock()
    _results_seen = 0
    try:
        _reg_interval_min, _reg_interval_max = map(
            float, os.environ.get("DUCK_REG_INTERVAL", "10-30").split("-", 1))
        if _reg_interval_min < 0 or _reg_interval_max < _reg_interval_min:
            raise ValueError
    except (TypeError, ValueError):
        _reg_interval_min, _reg_interval_max = 10, 30

    def _do_one(_i):
        """单号注册（3 次出口尝试，等信失败不重试）。返回 (ok_bool, fail_code)。"""
        _last = ""
        for _attempt in range(3):
            _px = proxies[(_i * 3 + _attempt) % len(proxies)]
            logger.info(f"\n===== 注册账号 {_i+1}/{n}  出口={_px}  邮箱={mail_source} =====")
            try:
                _res = register_one(_px, mail_source=mail_source)
                if getattr(args, "verify_fwd", False) and isinstance(_res, dict):
                    try:
                        import verify_forwarding as _vf
                        _vr = _vf.verify_one(_res.get("user", ""))
                        logger.info(f"  转发验证: {_vr.get('detail', '?')}")
                    except Exception as _ve:
                        logger.warning(f"  转发验证失败(不影响注册): {_ve}")
                if _i + 1 < n:
                    time.sleep(random.uniform(_reg_interval_min, _reg_interval_max))
                return (True, "")
            except Exception as _e:
                _last = str(_e)
                if any(k in _last for k in ("确认邮件超时", "收信失败", "确认信", "confirm mail")):
                    logger.warning(f"[!] {_e} (等信失败不再重试)")
                    break
                logger.warning(f"[!] 出口失败: {_e} (换出口重试)")
                time.sleep(5)
        logger.error(f"[!] 账号 {_i+1} 三次出口均失败: {_last}")
        if _i + 1 < n:
            time.sleep(random.uniform(_reg_interval_min, _reg_interval_max))
        return (False, _fail_code(RuntimeError(_last)))

    futs: list = []
    _idx = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=conc_max) as _ex:
        # 2026-10-08（批 D，4 模型交叉）：_idx=n 仅表示停止补新任务；
        # 在途 futs 必须继续 wait+收集（ok/canary/AIMD 才不漏统计）
        while _idx < n or futs:
            while len(futs) < conc and _idx < n:
                futs.append(_ex.submit(_do_one, _idx))
                _idx += 1
            if not futs:
                break
            _done, _pending = concurrent.futures.wait(
                futs, return_when=concurrent.futures.FIRST_COMPLETED)
            for _f in list(_done):
                try:
                    _okb, _fc = _f.result()
                except Exception as _fe:
                    _okb, _fc = False, _fail_code(_fe)
                futs.remove(_f)
                with _lk:
                    _results_seen += 1
                    if _okb:
                        ok += 1
                    # AIMD 窗口（最近 6 个）：全成功零风控 +1；风控信号减半+冷却；失败率>50% -1
                    _aimd["win"].append(("ok" if _okb else "fail", _fc))
                    _aimd["win"] = _aimd["win"][-6:]
                    _now = time.time()
                    _w = _aimd["win"]
                    _risk = [x for x in _w if x[1] in ("418", "429", "timing", "network")]
                    # 2026-10-08（批 D，4 模型交叉）：增/降只在自动模式（fixed 固定并发不自动调）
                    if not fixed_conc and _now >= _aimd["cooldown_until"] and len(_w) >= 5:
                        _fails = sum(1 for x in _w if x[0] == "fail")
                        if _fails == 0 and not _risk:
                            if conc < conc_max:
                                conc += 1
                                logger.info(f"[AIMD] 窗口全成功，并发 {conc}")
                        elif _fails / len(_w) > 0.5:
                            conc = max(1, conc - 1)
                            logger.info(f"[AIMD] 失败率>50%，并发降 {conc}")
                    # 风控减半：仅非冷却期触发；触发后置 900s 冷却并**消费**窗口中的
                    # 风控条目（防止冷却到期后旧风险再次减半塌缩）。fixed 模式保留降速保护。
                    if _risk and _now >= _aimd["cooldown_until"]:
                        conc = max(1, conc // 2)
                        _aimd["cooldown_until"] = _now + 900
                        _aimd["win"] = [x for x in _aimd["win"]
                                        if x[1] not in ("418", "429", "timing", "network")]
                        logger.warning(f"[AIMD] 风控信号({_risk[0][1]}) 并发减半 {conc}，冷却 900s（风险已消费）")
                    # 自动模式才写建议值（fixed 模式不污染下次自动模式的 reg_conc_advice）
                    if not fixed_conc:
                        try:
                            _meta_table()
                            _db().execute(
                                "INSERT OR REPLACE INTO meta(key,value) VALUES('reg_conc_advice',?)",
                                (str(conc),))
                            _db().commit()
                        except Exception:
                            pass
                    # canary：前 3 个结果全失败 -> 不再补新任务
                    if _results_seen == 3 and ok == 0:
                        logger.error("[canary] 前 3 个探针全部失败，停批（源可能拒发/风控）")
                        _idx = n
                    # 批间评估：每 50 个检查源窗口失败率
                    if _results_seen > 0 and _results_seen % 50 == 0:
                        # 2026-10-08（多智能体验证）：长跑周期收尾 verified_pending 死号
                        try:
                            attempt_reclaim_verified_pending()
                        except Exception:
                            pass
                        _st = source_circuit_state(mail_source)
                        _win = _st.get("window", [])
                        # 2026-10-08：窗口三元组兼容（x[-1] 恒为时间戳）
                        _recent = [x for x in _win if x[-1] > time.time() - 1800][-30:]
                        if len(_recent) >= 10 and sum(1 for x in _recent if x[0] == "fail") / len(_recent) > 0.5:
                            logger.error(f"[批间评估] 近 {len(_recent)} 个名额失败率 >50%，停批")
                            _idx = n
            if _idx >= n and not futs:
                break
    logger.info(f"\n完成: 成功 {ok}/{n}")


def cmd_addresses(args) -> None:
    conn = _db()
    row = conn.execute(
        "SELECT access_token, COALESCE(fingerprint,'') FROM accounts WHERE username=?",
        (args.user,)).fetchone()
    if not row:
        logger.error(f"[!] 找不到账号 {args.user}（先 register）")
        sys.exit(1)
    # 2026-09-27b：子号生成复用母号注册指纹（无指纹=老号，回退随机）
    http = _HTTP(args.proxy, imp=(row[1] or None))
    n = args.count or 5
    ok = 0
    try:
        for i in range(n):
            code, d = api_generate_address(http, row[0])
            if code in (200, 201) and d.get("address"):
                addr = f"{d['address']}@duck.com"
                if db_add_address(addr, args.user):   # 2026-09-27：按实际入库计数（重复不虚增）
                    ok += 1
                logger.info(f"  {i+1}. {addr}")
            else:
                logger.warning(f"  [{i+1}] 失败 {code}")
            time.sleep(1)
    finally:
        try:
            http.close()
        except Exception:
            pass
    # 2026-10-08（中危修复）：提示语修正确——不误导剩余额度
    logger.info(f"完成: 请求 {n} 个，新增入库 {ok} 个（重复或失败的不计入；额度以 DDG 返回为准）")


def cmd_accounts(args) -> None:
    rows = db_accounts()
    if not rows:
        print("（无账号）")
        return
    print(f"共 {len(rows)} 个账号：")
    for u, e, pd, c in rows:
        print(f"  {pd:28s} <- {e:30s} ({c})")


def cmd_list(args) -> None:
    rows = db_addresses(args.limit or 50, args.unused)
    if not rows:
        print("（暂无地址）")
        return
    print(f"共 {len(rows)} 个地址：")
    for a, u, c, used in rows:
        tag = used or "未使用"
        print(f"  {a:32s} {u:16s} {c}  [{tag}]")


def cmd_export(args) -> None:
    rows = db_addresses(10_000, True)
    path = args.path or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "duck_pool_unused.csv")
    with open(path, "w") as f:
        for a, u, c, _ in rows:
            f.write(f"{a}\n")
    print(f"已导出 {len(rows)} 个未用地址 -> {path}")


def main() -> None:
    setup_logging()
    p = argparse.ArgumentParser(prog="duck_pool.py",
                                description="DDG Email Protection 邮箱池自动化")
    p.add_argument("--proxy", default=PROXY_DEFAULT, help="http 代理，默认 7890")
    p.add_argument("-v", "--verbose", action="store_true", help="详细日志")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("register", help="注册新 DDG 账号")
    r.add_argument("--count", type=int, default=1)
    r.add_argument("--mail-source", choices=["cf", "outlook", "hotmail", "icloud"],
                   default="cf",
                   help="绑定邮箱来源：cf=Cloudflare自建(默认)，outlook=Outlook号池，hotmail=Hotmail号池，icloud=iCloud隐藏邮箱")
    r.add_argument("--proxies", nargs="*",
                   help="出口代理列表（轮换），默认 [1080, 1091, 1084, 7890]")
    r.add_argument("--verify-fwd", action="store_true",
                   help="注册后自动验证转发启用（163发测试信→读绑定箱，真启用才打标可提号）")
    r.add_argument("--concurrency", type=int, default=0,
                   help="并发数：0=自动（AIMD 自适应，上限 DUCK_REG_CONC_MAX 默认 16）；N=固定并发")
    r.set_defaults(func=cmd_register)

    a = sub.add_parser("addresses", help="给账号生成私密地址")
    a.add_argument("--user", required=True)
    a.add_argument("--count", type=int, default=5)
    a.set_defaults(func=cmd_addresses)

    s = sub.add_parser("accounts", help="列出账号")
    s.set_defaults(func=cmd_accounts)

    l_ = sub.add_parser("list", help="列出地址池")
    l_.add_argument("--limit", type=int, default=50)
    l_.add_argument("--unused", action="store_true")
    l_.set_defaults(func=cmd_list)

    e = sub.add_parser("export", help="导出未用地址 CSV")
    e.add_argument("--path")
    e.set_defaults(func=cmd_export)

    args = p.parse_args()
    if args.verbose:
        setup_logging(logging.DEBUG)
    args.func(args)


if __name__ == "__main__":
    main()
