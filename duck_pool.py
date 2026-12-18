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
import hashlib
import json
import logging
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
DB_PATH = os.environ.get("DDG_DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_pool.db")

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
DAILY_ADDR_LIMIT = 20          # 单母号每日子号上限（实测 2026-09 封顶 20）

# 验证码样本收集（本地训鸭子二分类模型用）
SAMPLE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")

# tid 判定知识库：跨挑战累积投票，tile 复用直接命中，准确率随样本增长
_TID_KB_PATH = os.path.join(SAMPLE_DIR, "tid_kb.json")
_TID_KB_LOCK = threading.Lock()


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


def _db() -> sqlite3.Connection:
    """线程级连接复用。若连接已被调用方关闭（如 webui 旧代码的 conn.close()），
    自动重建——防御性设计，不要求调用方配合。"""
    conn: Optional[sqlite3.Connection] = getattr(_conn_local, 'conn', None)
    if conn is not None:
        try:
            conn.execute("SELECT 1")   # 健康检查（连接被 close 会抛异常）
        except Exception:
            conn = None
    if conn is None:
        # Set permissions before SQLite opens the file or creates sidecars.
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(DB_PATH, flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                _init_schema(conn)
        except Exception:
            conn.close()
            raise
        _conn_local.conn = conn
    return conn


def acquire_lease(op_type: str, base_email: str, owner: str, ttl: float = 900) -> str | bool:
    """Atomically acquire a cross-process operation lease; return its id or False."""
    import uuid
    now = time.time()
    lease_id = uuid.uuid4().hex
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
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
        conn.execute("INSERT INTO operations(id,op_type,base_email,status,created_at,expires_at,owner) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (lease_id, op_type, base_email, 'active', now, now + max(float(ttl), 1), owner))
        conn.commit()
        return lease_id
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def release_lease(lease_id: str) -> bool:
    """Release an active operation lease. Returns whether this call released it."""
    conn = _db()
    cur = conn.execute("UPDATE operations SET status='released', expires_at=? "
                       "WHERE id=? AND status='active'", (time.time(), lease_id))
    conn.commit()
    return cur.rowcount == 1


def lease_owner(lease_id: str) -> str | None:
    """Return the owner of a still-active lease, otherwise None."""
    row = _db().execute("SELECT owner FROM operations WHERE id=? AND status='active' "
                        "AND expires_at>?", (lease_id, time.time())).fetchone()
    return row[0] if row else None


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS accounts(
        username TEXT PRIMARY KEY, email TEXT, access_token TEXT,
        personal_duck TEXT, created_at TEXT, status TEXT DEFAULT '',
        fingerprint TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS addresses(
        address TEXT PRIMARY KEY, username TEXT, created_at TEXT,
        used_for TEXT, remark TEXT)""")
    # 轻量迁移：子号元数据列（tags 逗号分隔；remark 已存在用作 note）
    acols = [r[1] for r in conn.execute("PRAGMA table_info(addresses)").fetchall()]
    if "tags" not in acols:
        conn.execute("ALTER TABLE addresses ADD COLUMN tags TEXT DEFAULT ''")
    # 2026-10-05：DDG 侧别名 active 健康状态（逆向报告 9.1 实测 GET active 可用）。
    # remote_active: 1=active / 0=inactive / NULL=未检查；active_checked_at 检查时间戳。
    if "remote_active" not in acols:
        conn.execute("ALTER TABLE addresses ADD COLUMN remote_active INTEGER")
    if "active_checked_at" not in acols:
        conn.execute("ALTER TABLE addresses ADD COLUMN active_checked_at REAL")
    if "active_check_error" not in acols:
        conn.execute("ALTER TABLE addresses ADD COLUMN active_check_error TEXT")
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_icloud_pick "
                 "ON icloud_accounts(status, last_used_at)")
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
    # 2026-09-27：高频查询索引（恢复、提号、禁用名单、Outlook 取号/列表）
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attempts_recover "
                 "ON attempts(stage, updated_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_addresses_extract "
                 "ON addresses(used_for, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_binds_health "
                 "ON bind_mailboxes(health_status, email)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outlook_pick "
                 "ON outlook_accounts(status, last_used_at)")
    # 轻量迁移：主号邮箱 Token 测活状态（与业务占用 status 分离）
    ocols = [r[1] for r in conn.execute("PRAGMA table_info(outlook_accounts)").fetchall()]
    for col, ddl in (("health_status", "TEXT DEFAULT ''"),
                     ("health_checked_at", "REAL"),
                     ("health_reason", "TEXT")):
        if col not in ocols:
            conn.execute(f"ALTER TABLE outlook_accounts ADD COLUMN {col} {ddl}")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(name TEXT PRIMARY KEY)")
    migration = "mailbox_binding_sources_v1"
    if conn.execute("SELECT 1 FROM schema_migrations WHERE name=?", (migration,)).fetchone() is None:
        # 迁移旧绑定：从历史 accounts/attempts 回填来源。
        # 2026-09-27：fmail/Temp-Mail 源已下线——历史 fmail/tempmail 绑定标 retired 不可用，
        # 未知来源不再默认为 fmail（避免错误网络访问）。
        rows = conn.execute("SELECT a.email, COALESCE((SELECT t.mail_source FROM attempts t WHERE t.username=a.username ORDER BY t.updated_at DESC LIMIT 1), '') FROM accounts a").fetchall()
        for email, source in rows:
            email = (email or "").lower()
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
                source = source
                hs, reason = "retired", "已下线：fmail/Temp-Mail 源不再支持"
            elif source:
                source = source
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
                      WHERE source <> 'icloud' AND EXISTS (SELECT 1 FROM icloud_accounts o WHERE lower(o.email)=lower(b.email))""")
        # 2026-09-29：CF 自建域存量纠正——此前迁移把 CF 绑定误标 legacy_unknown/fmail+retired，
        # 仅 INSERT OR IGNORE 无法覆盖已有错误行；按 CF 域名单定向纠正（不覆盖已有正确 source）。
        cf_doms = _cf_domain_list()
        if cf_doms:
            ph = ",".join("?" * len(cf_doms))
            conn.execute(
                f"UPDATE bind_mailboxes SET source='cf', health_status='', health_reason=NULL "
                f"WHERE source IN ('legacy_unknown','fmail','tempmail') "
                f"AND lower(substr(email, instr(email,'@')+1)) IN ({ph})", list(cf_doms))
        conn.execute("INSERT INTO schema_migrations(name) VALUES(?)", (migration,))
    # 轻量迁移：老库补 status 列（accounts.status 供测活标记用）
    cols = [r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()]
    if "status" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN status TEXT DEFAULT ''")
    # 母号子号冷却：额度满/403 后标记到次日，产号跳过（避免定时产号全池白试）
    if "addr_cooldown_until" not in cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN addr_cooldown_until REAL DEFAULT 0")
    # 母号指纹绑定（2026-09-27b）：注册时实际 TLS 指纹，子号生成复用
    if "fingerprint" not in cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN fingerprint TEXT NOT NULL DEFAULT ''")
    # 母号转发启用标记（2026-09-28）：提号只提转发已启用号（空壳号地址 DDG 550 拒收）
    if "forwarding_enabled" not in cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN forwarding_enabled INTEGER DEFAULT 0")


# ---------- 注册状态机（防半成品账号 + 重试上限 + 超时放弃） ----------

def attempt_record(username: str, email: str, stage: str,
                   proxy: str = "", mail_source: str = "cf") -> None:
    """记录注册阶段。stage: signup_created / verified / wait_mail / done / failed。"""
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = _db()
    # 先查当前 retry_count
    row = conn.execute("SELECT retry_count FROM attempts WHERE username=?", (username,)).fetchone()
    cur_retry = (row[0] or 0) if row else 0
    # 只有从 "半成品" 阶段迁移时才 +1（signup_created/verified/wait_mail → recovering）
    # 其他场景保持不变
    conn.execute(
        "INSERT INTO attempts(username,email,stage,proxy,mail_source,retry_count,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(username) DO UPDATE SET "
        "stage=excluded.stage, proxy=excluded.proxy, updated_at=excluded.updated_at, "
        "retry_count=CASE "
        "  WHEN excluded.stage='recovering' THEN retry_count + 1 "
        "  ELSE retry_count END",
        (username, email, stage, proxy, mail_source, cur_retry, now, now))
    conn.commit()


def attempt_find_recoverable() -> Optional[tuple]:
    """原子认领一个可恢复的半成品账号（24h 内且未超重试上限）。

    BEGIN IMMEDIATE + stage 更新为 recovering，防并发进程捞到同一行。
    返回 (username, email, mail_source)。
    """
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                           time.localtime(time.time() - ATTEMPT_HALF_LIFE_SEC))
    conn = _db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 2026-09-27：只认领当前四源半成品；fmail/tempmail 已下线，历史半成品不抢名额
        row = conn.execute(
            "SELECT username,email,mail_source,retry_count FROM attempts "
            "WHERE stage IN ('signup_created','verified','wait_mail') "
            "AND mail_source IN ('cf','outlook','hotmail','icloud') "
            "AND updated_at > ? AND (retry_count IS NULL OR retry_count < ?) "
            "ORDER BY updated_at DESC LIMIT 1",
            (cutoff, ATTEMPT_MAX_RETRY)).fetchone()
        if not row:
            conn.rollback()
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


def _meta_table() -> None:
    """确保 meta 键值表存在（产号顺序游标等元数据）。"""
    _db().execute(
        "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")


def gen_cursor_get() -> str:
    """产号顺序游标：上次产号任务最后处理到的母号 username（空=从头开始）。

    用户要求（2026-10-03）：补号/产子号从游标顺序续进，已生成子号的
    今天标记不生成，绝不每次从头抽干前几个号。手动/自动/定时共用。
    """
    _meta_table()
    row = _db().execute(
        "SELECT value FROM meta WHERE key='addr_gen_cursor'").fetchone()
    return (row[0] or "") if row else ""


def gen_cursor_set(username: str) -> None:
    """记录产号游标：每处理完一个母号即更新，任务中断也不丢进度。"""
    _meta_table()
    _db().execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('addr_gen_cursor', ?)",
        (username,))
    _db().commit()


# ---------- 源级熔断（2026-10-06，6 模型交叉结论） ----------

def source_circuit_state(mail_source: str) -> dict:
    """读某邮箱源的熔断状态。meta 表 JSON 持久化，跨进程/重启生效。"""
    try:
        _meta_table()
        row = _db().execute(
            "SELECT value FROM meta WHERE key=?", (f"circuit:{mail_source}",)).fetchone()
        if row and row[0]:
            import json as _json
            return _json.loads(row[0])
    except Exception:
        pass
    return {"window": [], "cooldown_until": 0, "consecutive": 0}


def source_circuit_blocked(mail_source: str, threshold: int = 6,
                           window_n: int = 10, cooldown_s: int = 1800) -> bool:
    """判定源是否熔断：冷却期内 或 最近 window_n 个名额里确认信超时>=threshold。
    连续失败触发写冷却（source_circuit_record 内），冷却过期即半开重试——下个失败会重新写冷却。"""
    st = source_circuit_state(mail_source)
    now = time.time()
    if st.get("cooldown_until", 0) > now:
        return True
    if len(st.get("window", [])) >= max(1, window_n - 1):
        recent = [x for x in st["window"] if x[1] > now - 3600][-window_n:]
        if len(recent) >= window_n and sum(1 for x in recent if x[0] == "fail") >= threshold:
            return True
    return False


def source_circuit_record(mail_source: str, ok: bool, fail_code: str = "",
                          cooldown_s: int = 1800) -> None:
    """记录一个名额结果：成功入窗、失败入窗+连续失败计数；连续 3 失败或窗口超阈值写冷却。
    窗口口径与 source_circuit_blocked 一致：最近 1 小时、满 10 条、失败>=6。"""
    try:
        _meta_table()
        st = source_circuit_state(mail_source)
        now = time.time()
        win = [x for x in st.get("window", []) if x[1] > now - 3600][-10:]
        win.append(("ok" if ok else "fail", now))
        st["window"] = win
        st["consecutive"] = st.get("consecutive", 0) + 1 if not ok else 0
        # 连续 3 失败 或 最近 10 名额 6 失败 -> 冷却 cooldown_s
        if st["consecutive"] >= 3 or (
                len(win) >= 10 and sum(1 for x in win if x[0] == "fail") >= 6):
            st["cooldown_until"] = now + cooldown_s
            logger.warning(f"[熔断] 邮箱源 {mail_source} 连续失败熔断，冷却至 "
                           f"{time.strftime('%H:%M:%S', time.localtime(st['cooldown_until']))} "
                           f"（window={[(x[0], time.strftime('%H:%M', time.localtime(x[1]))) for x in win[-8:]]}）")
        import json as _json
        _db().execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
            (f"circuit:{mail_source}", _json.dumps(st)))
        _db().commit()
    except Exception as _ce:
        # 2026-10-06：熔断记录失败不影响主流程，但留日志可查
        try:
            logger.warning(f"[熔断] source_circuit_record 记录失败: {type(_ce).__name__}: {_ce}")
        except Exception:
            pass


def db_add_account(username: str, email: str, at: str, fingerprint: str = "") -> None:
    """登记 DDG 母号。红线：已存在的 access_token 一律不覆盖（防止错误 token 换掉有效凭证）。

    2026-09-27 交叉验证修复：改为原子条件 UPSERT——只有旧 token 为空时才写入新 token，
    消除 SELECT+INSERT 的 TOCTOU 竞态（两个并发进程同时读到空 token 时后者覆盖前者）。
    2026-09-27b：fingerprint 记录母号注册时实际 TLS 指纹；已有非空指纹不覆盖（恢复/并发路径保护）。
    """
    conn = _db()
    cur = conn.execute(
        "INSERT INTO accounts(username,email,access_token,personal_duck,created_at,fingerprint) "
        "VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(username) DO UPDATE SET email=excluded.email, "
        "access_token=CASE WHEN COALESCE(accounts.access_token,'')!='' "
        "   THEN accounts.access_token ELSE excluded.access_token END, "
        "personal_duck=excluded.personal_duck, "
        "fingerprint=CASE WHEN COALESCE(accounts.fingerprint,'')!='' "
        "   THEN accounts.fingerprint ELSE excluded.fingerprint END",
        (username, email, at, f"{username}@duck.com",
         time.strftime("%Y-%m-%d %H:%M:%S"), fingerprint))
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
                    bad.add(b)   # 本轮也排除，避免刚禁用下一次又被提出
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
    conn.close()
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
        "WHERE lower(email)=lower(?)", (email,))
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
        for (em,) in dconn.execute(
                "SELECT email FROM bind_mailboxes WHERE health_status='disabled'").fetchall():
            if em:
                bad.add(em.lower())
        dconn.close()
    except Exception as _e:
        try:
            logger.warning(f"[extract] 持久禁用/坏cid 排除处理失败: {_e}")
        except Exception:
            pass
    conn = _db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        sql = (
            "SELECT a.address, a.username FROM addresses a "
            "JOIN accounts ac ON ac.username = a.username "
            "WHERE (a.used_for IS NULL OR a.used_for='') "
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
        params: list = []
        if require_healthy:
            # 2026-10-05：仅提 DDG 侧确认 active 且检查未过期的地址（fail-closed）。
            # remote_active IS NULL（旧数据未检查）不交付；健康检查缓存 TTL 默认 12h。
            sql += ("AND a.remote_active=1 AND a.active_checked_at IS NOT NULL "
                    "AND a.active_checked_at >= ? ")
            params.append(time.time() - healthy_ttl)
        if bad:
            ph = ",".join("?" * len(bad))
            sql += f"AND ac.email NOT IN ({ph}) "
            params.extend(sorted(bad))
        sql += "ORDER BY a.created_at ASC LIMIT ?"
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
                "WHERE address=? AND (used_for IS NULL OR used_for='')",
                (f"{used_for_prefix}:{now}", batch, addr))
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
                        conn.execute(
                            "INSERT OR IGNORE INTO bind_mailboxes(email,source,credential,created_at,health_status,health_reason) "
                            "VALUES(?,?,'','','','')", (bem, bsrc))
                        conn.execute(
                            "UPDATE bind_mailboxes SET source=?, health_status='', health_reason=NULL "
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


def db_mark_used(address: str, used_for: str) -> bool:
    """标记地址已用；返回是否成功更新（False=地址不存在或已用，后端可回 404）。"""
    conn = _db()
    cur = conn.execute(
        "UPDATE addresses SET used_for=? WHERE address=? AND (used_for IS NULL OR used_for='')",
        (used_for, address))
    conn.commit()
    return cur.rowcount > 0


def db_soft_delete_addresses(addresses: list[str]) -> dict:
    """软删除一批未用地址（保留行，标记 used_for='deleted:<ts>'）。

    红线：只处理未用(used_for 空)地址——已提取/已消费(gpt/extracted/claimed)的
    一律 skipped 保护，绝不触碰。返回 {deleted, skipped}。
    """
    if not addresses:
        return {"deleted": 0, "skipped": 0}
    conn = _db()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    deleted = skipped = 0
    for addr in addresses:
        cur = conn.execute(
            "UPDATE addresses SET used_for=?, remark=COALESCE(remark,'')||' [deleted]' "
            "WHERE address=? AND (used_for IS NULL OR used_for='')",
            (f"deleted:{now}", addr))
        if cur.rowcount:
            deleted += 1
        else:
            skipped += 1
    conn.commit()
    return {"deleted": deleted, "skipped": skipped}


def db_clear_unused_addresses() -> int:
    """软删除全部未用地址（保留行）。返回删除数。"""
    conn = _db()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        "UPDATE addresses SET used_for=?, remark=COALESCE(remark,'')||' [deleted]' "
        "WHERE used_for IS NULL OR used_for=''", (f"deleted:{now}",))
    conn.commit()
    return cur.rowcount


def db_release_address(address: str) -> bool:
    """将已提取(extracted:)但下游未成功消费的地址恢复为未用库存。

    2026-09-27：地址提取后若消费失败/崩溃，extracted 标记会让地址永久丢失。
    该函数供恢复流程显式调用：只释放 extracted 前缀的标记，不影响已消费地址。
    """
    conn = _db()
    cur = conn.execute(
        "UPDATE addresses SET used_for=NULL, remark=NULL "
        "WHERE address=? AND used_for LIKE 'extracted:%'", (address,))
    conn.commit()
    return cur.rowcount > 0


def db_release_extracted_batch(prefix: str = "") -> int:
    """批量释放一批 extracted 地址（prefix 为空=全部已提取未消费）。返回释放数。"""
    conn = _db()
    if prefix:
        cur = conn.execute(
            "UPDATE addresses SET used_for=NULL, remark=NULL "
            "WHERE used_for LIKE 'extracted:%' AND remark=?",
            (prefix,))
    else:
        cur = conn.execute(
            "UPDATE addresses SET used_for=NULL, remark=NULL "
            "WHERE used_for LIKE 'extracted:%'")
    conn.commit()
    return cur.rowcount


# ---------- 子号元数据 + 批量导入统计 + 反向别名（Qwacky/Duckmail 借鉴） ----------

def normalize_alias(text: str) -> str:
    """归一化子号别名：去空格/转小写/剥 @duck.com 后缀。返回规范化别名或 ''。"""
    s = (text or "").strip().lower()
    if s.endswith("@duck.com"):
        s = s[:-len("@duck.com")]
    # 只保留合法字符（Qwacky: ^[a-z0-9._-]{1,64}$）
    import re
    if re.fullmatch(r"[a-z0-9._-]{1,64}", s):
        return s
    return ""


def import_addresses_stats(text: str) -> dict:
    """批量导入三分类统计（只统计不入库）：{count, duplicates, invalid, valid, items}。
    参考 Qwacky 导入逻辑：按 [\\r\\n,;]+ 分隔 → 归一化 → 库内去重 → 报告。"""
    import re as _re
    conn = _db()
    existing = {r[0] for r in conn.execute("SELECT address FROM addresses")}
    seen: set = set()
    count = duplicates = invalid = 0
    valid_items: list[str] = []
    for raw in _re.split(r"[\r\n,;]+", text or ""):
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


def import_addresses_commit(text: str, username: str = "") -> dict:
    """批量导入子号并入库（带 username 关联）。返回三分类统计。"""
    if not username or not username.strip():
        raise ValueError("username 不能为空；请关联有效 DDG 账号后再导入")
    username = username.strip()
    st = import_addresses_stats(text)
    conn = _db()
    if not conn.execute("SELECT 1 FROM accounts WHERE username=?", (username,)).fetchone():
        raise ValueError(f"username 不存在于账号池: {username}")
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    for full in st["items"]:
        cur = conn.execute(
            "INSERT OR IGNORE INTO addresses(address, username, created_at, used_for, remark) "
            "VALUES(?,?,?,?,?)",
            (full, username, now, "", ""))
        inserted += cur.rowcount
    conn.commit()
    st["inserted"] = inserted
    return st


def set_address_meta(address: str, tags: str = "", note: str = "") -> bool:
    """保存子号元数据：tags（逗号分隔字符串）+ note（remark 列）。返回是否命中行。"""
    conn = _db()
    cur = conn.execute(
        "UPDATE addresses SET tags=?, remark=? WHERE address=?",
        (tags or "", note or "", address))
    conn.commit()
    return cur.rowcount > 0


def reverse_alias(recipient: str, duck_user: str) -> str:
    """DDG 反向别名：recipient 首个 @ 换成 _at_ + _duckuser@duck.com。
    例: hoge@gmail.com + my-duck → hoge_at_gmail.com_my-duck@duck.com"""
    r = (recipient or "").strip().lower()
    u = (duck_user or "").strip().lower()
    if "@" not in r or not u:
        raise ValueError("recipient 需含 @，duck_user 不能为空")
    return r.replace("@", "_at_", 1) + f"_{u}@duck.com"


def db_accounts() -> list[tuple]:
    conn = _db()
    rows = conn.execute(
        "SELECT username,email,personal_duck,created_at FROM accounts "
        "ORDER BY created_at DESC").fetchall()
    return rows


def db_addresses(limit: int = 50, unused: bool = False) -> list[tuple]:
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


def db_healthy_unused_count(ttl: float = 43200) -> int:
    """healthy 口径未提取数：remote_active=1 且检查未过期（fail-closed 可提口径）。

    2026-10-06（3 模型交叉）：supply/prod 水位必须用此口径——raw unused 高但
    healthy=0 时（近空/TTL 过期）补货不触发，是今日 14:08 空池事故没被自动挡住的原因。
    """
    conn = _db()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM addresses a JOIN accounts ac ON ac.username=a.username "
            "WHERE (a.used_for IS NULL OR a.used_for='') "
            "AND COALESCE(ac.forwarding_enabled,0)=1 AND a.remote_active=1 "
            "AND a.active_checked_at >= ?", (time.time() - ttl,)).fetchone()[0]
        return n
    except Exception:
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------- DDG API ----------

def gen_username() -> str:
    # 2026-09-24 修复：duck 前缀被 DDG 全局风控（实测 duckXXX dry_run=418 ERR_BN_LIMIT，
    # uXXX/纯随机=200 valid）。批量工具都爱用 duck+随机命名 → DDG 直接拒。
    return "".join(random.choices(string.ascii_lowercase, k=11))


def api_validate_email(http: _HTTP, email: str) -> tuple[int, dict]:
    """域级预检端点（2026-10-06 HAR 发现）：GET /api/auth/validate-email-address?email=xxx。
    真实 App 在 dry_run 后 signup 前调用一次。空响应/error = 域被 DDG 域策略拒绝（封禁域型）。"""
    return http.req(
        f"{API_AUTH}/validate-email-address?email={urllib.parse.quote(email)}", "GET",
        headers={"Origin": "https://duckduckgo.com", "Referer": "https://duckduckgo.com/"})


_DOMAIN_CHECK_TTL = 6 * 3600   # 域预检缓存 TTL（真实 App 每会话只调 1 次）


def domain_check_get(domain: str):
    """读域预检缓存：返回 None(未缓存/过期) / 'valid' / 'invalid'。meta 表持久化跨进程。"""
    try:
        _meta_table()
        row = _db().execute(
            "SELECT value FROM meta WHERE key=?", (f"domain_check:{domain}",)).fetchone()
        if row and row[0]:
            import json as _json
            d = _json.loads(row[0])
            if d.get("ts", 0) > time.time() - _DOMAIN_CHECK_TTL:
                return d.get("result")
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
    if code == 0:
        # 网络层错误：不硬拦截（防死代理误杀），按未知处理，dry_run 仍会兜底
        return "unknown"
    # 空响应/非 valid/error = 域被拒（封禁域空响应 / 域策略 error）
    reason = json.dumps(d, ensure_ascii=False)[:120] if isinstance(d, dict) else str(d)[:120] or f"http_{code}"
    domain_check_set(domain, "invalid", reason)
    logger.warning(f"[域预检] {domain} validate 异常（{reason}），标记 invalid 跳过该域")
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
               ca: str = "", cp: str = "") -> tuple[int, dict]:
    fields = {"user": user, "email": email, "disable_secure_reply": "1"}
    if ca and cp:
        fields["ca"] = ca
        fields["cp"] = cp
    body = urllib.parse.urlencode(fields).encode()
    return http.req(f"{API_AUTH}/signup", "POST", body,
                    headers={"Content-Type": "application/x-www-form-urlencoded",
                             "Origin": "https://duckduckgo.com",
                             "Referer": "https://duckduckgo.com/"})


def api_verify(http: _HTTP, user: str, otp: str) -> tuple[int, dict]:
    url = f"{API_EMAIL}/verify?otp={urllib.parse.quote(otp)}&user={user}"
    return http.req(url, "GET")


def api_dashboard(http: _HTTP, token: str) -> tuple[int, dict]:
    return http.req(f"{API_EMAIL}/dashboard", "GET",
                    headers={"Authorization": f"Bearer {token}"})


def api_generate_address(http: _HTTP, at: str) -> tuple[int, dict]:
    return http.req(f"{API_EMAIL}/addresses", "POST", b"{}",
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
                     proxy: str = "", timeout: int = 30) -> dict:
    """单个地址健康检查：GET active -> 写回 addresses(remote_active/checked_at/error)。

    401 不把地址标 inactive（可能是母号 token 失效，不是地址停用）；
    429/网络错误只记 error，保留上次结论，避免误杀健康地址。
    """
    at = None
    try:
        conn = _db()
        row = conn.execute(
            "SELECT access_token FROM accounts WHERE username=?", (username,)).fetchone()
        conn.close()
        at = row[0] if row else None
    except Exception:
        at = None
    if not at:
        return {"local": local_addr, "code": 0, "active": None, "error": "无母号token"}
    http = _HTTP(proxy or PROXY_DEFAULT, imp=(fp or None))
    try:
        code, d = api_address_active(http, local_addr, at, timeout=timeout)
    except Exception:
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
        conn.execute(
            "UPDATE addresses SET remote_active=?, active_checked_at=?, "
            "active_check_error=? WHERE address=?",
            (active, time.time(), error or None, f"{local_addr}@duck.com"))
        conn.commit()
        conn.close()
    except Exception:
        pass
    return {"local": local_addr, "code": code, "active": active, "error": error}


def db_health_candidates(limit: int = 10, ttl: float = 43200) -> list:
    """选需检查的未提取地址：remote_active IS NULL 或 checked_at 过期。

    返回 [(address, username, fingerprint, local)]，最多 limit 个。
    只选转发已启用母号的未提取地址，避免无效请求。
    """
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT a.address, a.username, COALESCE(ac.fingerprint,''), "
            "substr(a.address, 1, instr(a.address,'@')-1) FROM addresses a "
            "JOIN accounts ac ON ac.username=a.username "
            "WHERE (a.used_for IS NULL OR a.used_for='') "
            "AND COALESCE(ac.status,'') NOT IN ('deleted','bind_lost') "
            "AND COALESCE(ac.forwarding_enabled,0)=1 "
            "AND (a.remote_active IS NULL OR a.active_checked_at IS NULL "
            "     OR a.active_checked_at < ?) "
            "ORDER BY COALESCE(a.active_checked_at,0) ASC LIMIT ?",
            (time.time() - ttl, limit)).fetchall()
    except Exception:
        rows = []
    finally:
        try:
            conn.close()
        except Exception:
            pass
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
    results = []
    with _cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(health_check_one, u, local, fp, proxy, timeout)
                for _addr, u, fp, local in cands]
        for f in _cf.as_completed(futs):
            try:
                results.append(f.result())
            except Exception:
                pass
    ok = sum(1 for r in results if r.get("active") == 1)
    inactive = sum(1 for r in results if r.get("active") == 0)
    err = len(results) - ok - inactive
    return {"checked": len(results), "ok": ok, "inactive": inactive, "err": err}


# ---------- captcha 视觉识别（自建视觉网关） ----------

def save_captcha_samples(cp: str, tiles: list[str], imgs: list[bytes],
                         label_map: dict) -> None:
    """把一轮验证码的 9 张 tile 落盘，供本地训练鸭子二分类模型。

    labels: {tid: 1(有鸭子)/0(没有)}（视觉网关判定，挑战通过后由
    mark_captcha_ok() 确认为真值）。目录名用 cp 的 md5（cp 本身 296 字符
    超文件系统 255 限制），完整 cp 存 labels.json 里。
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
        with open(os.path.join(d, "labels.json"), "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except Exception as e:
        logger.warning(f"样本落盘失败: {e}")


def mark_captcha_ok(cp: str) -> None:
    """挑战通过（DDG 接受了识别答案）→ 该批次标签视为真值。"""
    try:
        d = os.path.join(SAMPLE_DIR, hashlib.md5(cp.encode()).hexdigest())
        p = os.path.join(d, "labels.json")
        if not os.path.exists(p):
            return
        meta = json.load(open(p))
        meta["verified_ok"] = True
        with open(p, "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        # 真值回灌知识库：这些 tid 的判定被 DDG 验证过
        with _TID_KB_LOCK:
            kb = _load_tid_kb()
            for tid, lab in (meta.get("labels") or {}).items():
                e = kb.setdefault(tid, {"yes": 0, "no": 0})
                e["yes" if lab else "no"] += 5          # 真值权重高
                e["v_yes" if lab else "v_no"] = e.get("v_yes" if lab else "v_no", 0) + 1
            _save_tid_kb(kb)
    except Exception:
        pass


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
    """容错解析视觉模型输出：1/0、有/没有、是/否、yes/no 等。"""
    a = ans.strip().lower()
    if a.startswith(("1", "有", "yes", "是")):
        return 1
    if a.startswith(("0", "没有", "没", "no", "否", "不含", "无", "不")):
        return 0
    if "有鸭子" in a and not any(x in a for x in ("没有", "不含", "无鸭", "不是")):
        return 1
    if any(x in a for x in ("没有鸭子", "无鸭子", "不含鸭子")):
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
        # 识别模型识图够准，同模型双票即可（温度0=结果稳定）
        for _ in range(2):
            ans = _vision_ask(vision_http, img_b64, DUCK_QUESTION,
                            model=_vision_model()).strip()
            vv = _parse_duck_ans(ans)
            if vv >= 0:
                votes.append(vv)
            else:
                logger.warning(f"    tile{i+1} 识别无法解析: {ans[:40]}")
        final = 1 if sum(votes) >= 2 else 0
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
    """
    import requests
    cfg = _cf_settings()
    s = _cf_session(proxy)
    try:
        _prefixes = os.environ.get(
            "CF_BIND_PREFIXES",
            "duk,mvx,qza,wpn,xkl,gvt,rsh,mpl,cny,vbd,hon,kir",
        ).split(",")
        _prefixes = [x.strip() for x in _prefixes if x.strip()]
        local = random.choice(_prefixes) + "".join(
            random.choices(string.ascii_lowercase + string.digits, k=random.randint(8, 10)))
        enable = random.random() < 0.7
        r = s.post(
            f"{cfg['url']}/admin/new_address",
            data=json.dumps({"enablePrefix": enable, "name": local, "domain": cfg["domain"]}),
            timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"CF new_address 失败 {r.status_code}: {r.text[:200]}")
        d = r.json()
        email = d.get("address") or d.get("email") or ""
        if not email:
            raise RuntimeError(f"CF new_address 响应缺地址: {d}")
        # 2026-09-27：校验返回地址域名与配置一致（防配置漂移串域）
        domain = cfg["domain"].lower().lstrip("@")
        got = (email or "").split("@")[-1].lower()
        if got != domain:
            raise RuntimeError(f"CF new_address 返回域名 {got} != 配置 {domain}")
        return email
    finally:
        s.close()


def _decode_mail_raw(raw) -> str:
    """CF worker 存的 raw 是 quoted-printable 编码，解码后提取 OTP 才可靠。"""
    import quopri
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "ignore")
    try:
        return quopri.decodestring(raw.encode()).decode("utf-8", "ignore")
    except Exception:
        return str(raw)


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
                        if str(m.get("address", "")) != email:
                            continue
                        mid = str(m.get("id", ""))
                        if not mid or mid in seen:
                            continue
                        seen.add(mid)
                        raw = _decode_mail_raw(str(m.get("raw") or ""))
                        # 2026-09-27：限定目标收件人（防串号）——worker 按 address 过滤了，
                        # 这里再对 raw 头做二次确认；同时只处理 DDG 转发（source 含 duck.com）。
                        if email and email.lower() not in raw.lower()[:2000]:
                            continue
                        src = str(m.get("source") or "") or str(m.get("from") or "")
                        if src and "duck.com" not in src.lower():
                            continue
                        otp = extract_otp(raw)
                        if otp:
                            return otp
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
OTP_RE = re.compile(r"(?:verify|/email/login)\?(?:[^&#]*&)*(?:&amp;)?otp=([a-z0-9-]+)", re.I)
OTP_ALT_RE = re.compile(r"[?&]otp=([a-z0-9-]+)", re.I)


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
    """
    conn = _db()
    inserted = updated = skipped = 0
    now = time.time()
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
        row = conn.execute(
            "SELECT refresh_token FROM outlook_accounts WHERE email=?",
            (email,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO outlook_accounts(email,password,client_id,refresh_token,"
                "status,imported_at) VALUES(?,?,?,?,'available',?)",
                (email, password, client_id, refresh, now))
            inserted += 1
        elif row[0] != refresh:
            conn.execute(
                "UPDATE outlook_accounts SET password=?, client_id=?, refresh_token=?,"
                "status='available', imported_at=?, fail_reason=NULL WHERE email=?",
                (password, client_id, refresh, now, email))
            updated += 1
        else:
            skipped += 1
    conn.commit()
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
                "AND last_used_at < ?",
                (time.time() - 1800,))
        except Exception:
            pass
        row = conn.execute(
            "SELECT email,password,client_id,refresh_token FROM outlook_accounts "
            f"WHERE status='available'{dom_where} ORDER BY last_used_at IS NOT NULL, "
            "last_used_at ASC LIMIT 1", dom_params).fetchone()
        if not row:
            conn.rollback()
            raise RuntimeError("Outlook 号池为空，先导入 outlook 号")
        email, password, client_id, refresh = row
        conn.execute(
            "UPDATE outlook_accounts SET status='in_use', last_used_at=? "
            "WHERE email=?", (time.time(), email))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"email": email, "password": password or "",
            "client_id": client_id, "refresh_token": refresh}


def hotmail_pick_account() -> dict:
    """轮换取一个可用 hotmail 号（限定 HOTMAIL_DOMAINS，与 outlook 池隔离）。"""
    return outlook_pick_account(domains=HOTMAIL_DOMAINS)


def outlook_release(email: str, ok: bool = True, reason: str = "") -> None:
    """用完释放：成功→回 available；失败→标记 failed。

    ok=True 只处理 in_use（防止误把 done/failed 复活）；失败释放仅标记不可用。
    """
    conn = _db()
    if ok:
        conn.execute(
            "UPDATE outlook_accounts SET status='available', fail_reason=NULL "
            "WHERE email=? AND status='in_use'", (email,))
    else:
        conn.execute(
            "UPDATE outlook_accounts SET status='failed', fail_reason=? "
            "WHERE email=? AND status='in_use'", (reason[:200] or "unknown", email))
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


def outlook_check_tokens(emails: list[str]) -> dict:
    """只验证 Outlook refresh_token 能否换取 Graph access token，不读邮件、不改业务占用状态。"""
    conn = _db()
    emails = list(dict.fromkeys(e.lower().strip() for e in emails if e and e.strip()))[:100]
    result = {}
    for email in emails:
        row = conn.execute("SELECT client_id,refresh_token FROM outlook_accounts WHERE email=?", (email,)).fetchone()
        if not row:
            result[email] = {"status": "missing", "reason": "主号不存在"}
            continue
        try:
            _outlook_refresh_access_token(row[1], row[0], OUTLOOK_GRAPH_SCOPE)
            status, reason = "ok", ""
        except Exception as e:
            status, reason = "failed", str(e)[:200]
        conn.execute("UPDATE outlook_accounts SET health_status=?, health_checked_at=?, health_reason=? WHERE email=?",
                     (status, time.time(), reason or None, email))
        result[email] = {"status": status, "reason": reason}
    conn.commit()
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
    bad = {r[0] for r in conn.execute(
        f"SELECT email FROM outlook_accounts WHERE email IN ({ph}) AND health_status='failed'", emails).fetchall()}
    if bad != set(emails):
        raise ValueError("只能清理已 Token 测活明确失效的勾选主号")
    now = time.time()
    with conn:
        outlook = conn.execute(
            f"UPDATE outlook_accounts SET status='failed', fail_reason=COALESCE(fail_reason,'')||' [soft-delete]' "
            f"WHERE email IN ({ph}) AND status!='done'", emails).rowcount
        # 只软禁关联到「非 done」Outlook 号的母号与绑定邮箱（done=已完成注册，保护其状态）
        active_emails = [r[0] for r in conn.execute(
            f"SELECT email FROM outlook_accounts WHERE email IN ({ph}) AND status!='done'",
            emails).fetchall()]
        accounts = 0
        if active_emails:
            aph = ", ".join("?" * len(active_emails))
            accounts = conn.execute(
                f"UPDATE accounts SET status='bind_lost' WHERE email IN ({aph}) "
                f"AND (status IS NULL OR status='' OR status='bind_lost')", active_emails).rowcount
            conn.execute(
                f"UPDATE bind_mailboxes SET health_status='disabled', health_checked_at=?, "
                f"health_reason=COALESCE(health_reason,'')||' [soft-delete]' WHERE email IN ({aph})",
                (now, *active_emails))
    return {"outlook": outlook, "accounts": accounts, "addresses": 0, "attempts": 0}


def outlook_delete(email: str) -> bool:
    """软禁用单个 outlook 号（红线：不删除行/凭据，仅标记 disabled 不再取号）。"""
    conn = _db()
    cur = conn.execute(
        "UPDATE outlook_accounts SET status='disabled', fail_reason=COALESCE(fail_reason,'')||' [soft-delete]' "
        "WHERE email=? AND status!='done'", (email,))
    conn.commit()
    return cur.rowcount > 0


def outlook_reset_failed() -> int:
    conn = _db()
    cur = conn.execute(
        "UPDATE outlook_accounts SET status='available', fail_reason=NULL "
        "WHERE status='failed'")
    conn.commit()
    return cur.rowcount


# ---------- Outlook 收信（绑定邮箱收 DDG 确认信） ----------

def _outlook_persist_refresh_token(email: str, old_rt: str, new_rt: str) -> bool:
    if not new_rt or new_rt == old_rt:
        return False
    try:
        conn = _db()
        try:
            cur = conn.execute(
                "UPDATE outlook_accounts SET refresh_token=? WHERE lower(email)=lower(?) AND refresh_token=?",
                (new_rt, email, old_rt))
            conn.commit()
            if not cur.rowcount:
                logger.warning("    [outlook] refresh_token CAS 回写未更新: %s", email)
                return False
            return True
        finally:
            conn.close()
    except Exception as e:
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


def _ddg_sender_ok(sender: str, expected: str) -> bool:
    """DDG 确认信发件人判断：精确匹配 expected 或任何 @duck.com 域。

    2026-09-27 实测：DDG 确认信 From 为 support@duck.com / support-reply@duck.com /
    forwarded-by@duck.com 等多种——旧代码只匹配 expected_sender 导致确认信到了却被
    过滤掉（Graph/IMAP 都白等超时）。只要邮件的发件人是 duck.com 官方域就接受，
    再用 expect_user 精确防串号。
    """
    s = (sender or "").strip().lower()
    if not s:
        return False
    if expected and s == expected.lower():
        return True
    return s.endswith("@duck.com") or s.endswith("duck.com.")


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
    """
    import sqlite3 as _sq
    conn = _db()
    inserted = updated = skipped = 0
    now = time.time()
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
            continue
        row = conn.execute(
            "SELECT refresh_token FROM outlook_accounts WHERE email=?", (email,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO outlook_accounts(email,password,client_id,refresh_token,"
                "status,imported_at) VALUES(?,?,?,?,'available',?)",
                (email, password, client_id, refresh, now))
            inserted += 1
        elif row[0] != refresh:
            conn.execute(
                "UPDATE outlook_accounts SET password=?, client_id=?, refresh_token=?,"
                "status='available', imported_at=?, fail_reason=NULL WHERE email=?",
                (password, client_id, refresh, now, email))
            updated += 1
        else:
            skipped += 1
    conn.commit()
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

def icloud_import_accounts(lines: list[str]) -> dict:
    """导入 iCloud 隐藏邮箱 2 段号（alias@icloud.com----relay_url）。relay_url 是敏感凭据。"""
    conn = _db()
    inserted = updated = skipped = 0
    now = time.time()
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
        row = conn.execute(
            "SELECT relay_url FROM icloud_accounts WHERE email=?", (email,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO icloud_accounts(email,relay_url,status,imported_at) "
                "VALUES(?,?,'available',?)", (email, relay_url, now))
            inserted += 1
        elif row[0] != relay_url:
            conn.execute(
                "UPDATE icloud_accounts SET relay_url=?, status='available', "
                "imported_at=?, fail_reason=NULL WHERE email=?",
                (relay_url, now, email))
            updated += 1
        else:
            skipped += 1
    conn.commit()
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
        conn.execute(
            "UPDATE icloud_accounts SET status='in_use', last_used_at=? "
            "WHERE email=?", (time.time(), email))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"email": email, "relay_url": relay_url}


def icloud_release(email: str, ok: bool = True, reason: str = "") -> None:
    """用完释放：成功→回 available；失败→标记 failed。ok=True 只处理 in_use。"""
    conn = _db()
    if ok:
        conn.execute(
            "UPDATE icloud_accounts SET status='available', fail_reason=NULL "
            "WHERE email=? AND status='in_use'", (email,))
    else:
        conn.execute(
            "UPDATE icloud_accounts SET status='failed', fail_reason=? "
            "WHERE email=? AND status='in_use'", (reason[:200] or "unknown", email))
    conn.commit()


def icloud_check_relay(email: str) -> dict:
    """预检 iCloud 中转链接可访问性（不判空邮箱为故障）。"""
    import requests
    conn = _db()
    row = conn.execute("SELECT relay_url FROM icloud_accounts WHERE email=?", (email,)).fetchone()
    if not row:
        return {"status": "missing", "reason": "账号不存在"}
    try:
        r = requests.get(row[0], timeout=20)
        if r.status_code in (200, 204):
            status, reason = "ok", ""
        elif r.status_code in (401, 403, 404, 410):
            status, reason = "failed", f"relay 失效 HTTP {r.status_code}"
        else:
            status, reason = "unknown", f"HTTP {r.status_code}"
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
    """软禁用单个 iCloud 号（红线：不删行/凭据，仅标记 disabled）。"""
    conn = _db()
    cur = conn.execute(
        "UPDATE icloud_accounts SET status='disabled', fail_reason=COALESCE(fail_reason,'')||' [soft-delete]' "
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
    s.proxies = {"http": duck_cf_proxy(), "https": duck_cf_proxy()} if False else {}
    try:
        while time.time() < deadline:
            try:
                r = s.get(relay_url, timeout=20, params={"limit": 20})
                if r.status_code in (401, 403, 404, 410):
                    raise RuntimeError(f"iCloud relay 失效 HTTP {r.status_code}")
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
                    mid = m.get("id") or m.get("uid") or f"{m.get('ts','')}-{m.get('subject','')}"
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    ts = m.get("ts") or 0
                    if ts and ts < baseline - 5:
                        continue
                    sender = (m.get("from") or "").lower()
                    if not (sender.endswith("@duck.com") or sender.endswith("duck.com.")):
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
            except Exception as e:
                logger.warning(f"    [icloud] relay 轮询异常: {e}")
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
            return float(v) if v > 1e12 else float(v)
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
    # 收信用独立 session，避免 cookie 污染 DDG 注册会话
    mail_http = _HTTP(proxy)

    log = logger.info if verbose else (lambda *a: None)
    user = email = ""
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

            time.sleep(3)   # 人工节奏：dry_run 到 signup 间隔，防 timing_block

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
                    code, d = api_signup(http, user, email, ca=ca, cp=cp)
                    if code == 200 and d.get("status") == "created":
                        mark_captcha_ok(cp)   # 答案被 DDG 接受 → 这轮样本标为真值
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
        attempt_record(user, email, "verified", proxy, mail_source)

        log("[5/6] dashboard 拿 access_token")
        code, d = api_dashboard(http, token)
        if code != 200:
            raise RuntimeError(f"dashboard 失败 {code}: {d}")
        at = d.get("user", {}).get("access_token", "")
        if not at:
            raise RuntimeError(f"access_token 为空: {d}")

        log("[6/6] 存库")
        # 绑定主邮箱持久化：按来源保存收信恢复所需的凭据。
        bind_mailbox_upsert(email, mail_source, mail_credential)
        # 2026-09-27b：母号指纹绑定——保存实际 DDG 注册会话指纹（http 可能被 dry_run
        # 网络错误重建，必须用当前实际实例的 _imp，不能用初始局部值）
        reg_fp = getattr(http, "_imp", "") if getattr(http, "_cc", None) is not None else ""
        if not reg_fp:
            logger.warning("[注册] 母号 %s 无有效 TLS 指纹（可能回退 urllib），fingerprint 留空", user)
        db_add_account(user, email, at, reg_fp)
        # 2026-10-04 多智能体交叉验证定案：register_one 成功（确认信+verify+dashboard/access_token）
        # = 确认绑定完成可放行 → 自动打标 forwarding_enabled=1（统一 cf/outlook/hotmail/icloud 全部源）。
        # 仅精确标记本注册状态机成功的账号，不污染 db_add_account 的导入/旁路调用方；
        # 恢复路径也须先走完收信/verify/dashboard 才到这里，半成品不会误标。
        conn = _db()
        conn.execute(
            "UPDATE accounts SET forwarding_enabled=1 WHERE username=?",
            (user,))
        conn.commit()
        attempt_record(user, email, "done", proxy, mail_source)
        if mail_source in ("outlook", "hotmail"):
            # 绑定邮箱已绑该 DDG 账号，一个邮箱只能绑一个 → 标 done 不再复用
            outlook_release(email, ok=False, reason="已绑定(注册成功)")
            conn = _db()
            conn.execute(
                "UPDATE outlook_accounts SET status='done', fail_reason=NULL "
                "WHERE email=?", (email,))
            conn.commit()
        elif mail_source == "icloud":
            # 绑定后不可复用（一个 iCloud 隐藏邮箱只绑一个 DDG 母号）
            icloud_release(email, ok=False, reason="已绑定(注册成功)")
            conn = _db()
            conn.execute(
                "UPDATE icloud_accounts SET status='done', fail_reason=NULL "
                "WHERE email=?", (email,))
            conn.commit()
        log(f"✅ 注册成功: {user}@duck.com (绑定 {email})")
        source_circuit_record(mail_source, True)   # 2026-10-06：源级熔断窗口记成功
        return {"user": user, "email": email, "access_token": at,
                "recovered": bool(rec)}
    except Exception as e:
        # 2026-10-06：所有失败进熔断窗口（成功/收信失败已单独记，这里兜底其余失败类型）。
        # 确认信超时/拒发类已在收信分支记过，避免重复计数。
        _is_confirm = isinstance(e, TimeoutError) or "确认邮件超时" in str(e) or "confirm mail" in str(e).lower()
        if not _is_confirm:
            source_circuit_record(mail_source, False, "register_fail")
        if user:
            # 等信超时等可恢复错误 → wait_mail；确定性失败 → failed
            # failed 前检查：若已被并发进程完成（done）则绝不覆盖
            conn = _db()
            st = conn.execute("SELECT stage FROM attempts WHERE username=?", (user,)).fetchone()
            if st and st[0] == "done":
                raise
            # 2026-09-28 修复：确认信无 resend 机制，等信超时 = 一次性死账号
            # （邮箱已绑定 signup 但无法验证），恢复只会干等 300s 循环空耗。
            # 一律标 failed 释放注册 slot；不要留 wait_mail 给恢复逻辑。
            attempt_record(user, email, "failed", proxy, mail_source)
        raise
    finally:
        for session in (http, mail_http):
            try:
                session.close()
            except Exception:
                pass


# ---------- 命令实现 ----------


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
        _db().execute(
            "UPDATE attempts SET stage='failed', updated_at=? "
            "WHERE stage IN ('wait_mail','signup_created')",
            (time.strftime("%Y-%m-%d %H:%M:%S"),))
        _db().commit()
        logger.info("[register] 已清理 wait_mail/signup_created 死半成品（无 resend 机制）")
    except Exception as ce:
        logger.warning(f"[register] 半成品清理失败(不影响注册): {ce}")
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
                return (True, "")
            except Exception as _e:
                _last = str(_e)
                if any(k in _last for k in ("确认邮件超时", "收信失败", "确认信", "confirm mail")):
                    logger.warning(f"[!] {_e} (等信失败不再重试)")
                    break
                logger.warning(f"[!] 出口失败: {_e} (换出口重试)")
                time.sleep(5)
        logger.error(f"[!] 账号 {_i+1} 三次出口均失败: {_last}")
        return (False, _fail_code(RuntimeError(_last)))

    futs: list = []
    _idx = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=conc_max) as _ex:
        while _idx < n:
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
                    if _now >= _aimd["cooldown_until"] and len(_w) >= 5:
                        _fails = sum(1 for x in _w if x[0] == "fail")
                        if _fails == 0 and not _risk:
                            if conc < conc_max:
                                conc += 1
                                logger.info(f"[AIMD] 窗口全成功，并发 {conc}")
                        elif _fails / len(_w) > 0.5:
                            conc = max(1, conc - 1)
                            logger.info(f"[AIMD] 失败率>50%，并发降 {conc}")
                    if _risk:
                        conc = max(1, conc // 2)
                        _aimd["cooldown_until"] = _now + 900
                        logger.warning(f"[AIMD] 风控信号({_risk[0][1]}) 并发减半 {conc}，冷却 900s")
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
                        _st = source_circuit_state(mail_source)
                        _win = _st.get("window", [])
                        _recent = [x for x in _win if x[1] > time.time() - 1800][-30:]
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
    for i in range(n):
        code, d = api_generate_address(http, row[0])
        if code in (200, 201) and d.get("address"):
            addr = f"{d['address']}@duck.com"
            if db_add_address(addr, args.user):   # 2026-09-27：按实际入库计数（重复不虚增）
                ok += 1
            logger.info(f"  {i+1}. {addr}")
        else:
            logger.warning(f"  [{i+1}] 失败 {code}: {d}")
        time.sleep(1)
    logger.info(f"完成: 新增 {ok} 个（今日剩余额度可能少于 {30 - n}）")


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
