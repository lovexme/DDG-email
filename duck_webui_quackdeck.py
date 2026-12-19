#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DDG 邮箱池 WebUI —— CF 生成绑定邮箱 → 多线程注册 DDG 账号 → 批量生成 @duck.com 地址 → 接码池。

独立端口 5910。核心逻辑复用本目录 duck_pool.py。

功能：
  - 账号池：列表 / 多线程注册（选出口代理数）
  - 地址池（接码池）：列表 / 批量生成 / 标记使用 / 导出 CSV / 查收件箱(邮件+OTP)
  - 配置：CF worker / 出口代理 / 并发数

用法：
  python3 duck_webui.py [--port 5910]
"""
from __future__ import annotations

import json
import re
import os
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Header
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "duck_webui.json")

# CF 域名回退判断集合：来自配置（cf_domain / cf_domains）与部署环境；私有域名不写死
_CF_DOMAINS_HINT = tuple(
    x.strip() for x in (
        os.environ.get("CF_DOMAIN", "") + "," + os.environ.get("CF_DOMAINS", "")
    ).split(",") if x.strip()
) or ("example.com",)

# Outlook 基底排除列表（历史卡号）：由环境变量 DUCK_EXCLUDED_MAILS 注入（逗号分隔）
# 未配置时为永假条件（'' 不等于任何邮箱），不排除任何账号
_EXCLUDED_MAILS = [x.strip().replace("'", "") for x in os.environ.get("DUCK_EXCLUDED_MAILS", "").split(",") if x.strip()]
_excl_ph = ",".join(f"'{x}'" for x in _EXCLUDED_MAILS) or "''"

# 脚本所在目录优先（防止旧版路径遮蔽新版代码）
sys.path.insert(0, ROOT)
import duck_pool
from duck_pool import _HTTP, api_generate_address, _db, db_add_address, db_unused_count, db_extract_addresses

app = FastAPI(title="DDG 邮箱池", docs_url=None, redoc_url=None)

# ── 配置（可前端修改；默认值全部可用环境变量覆盖，新机器一键部署改 .env 即可）──
def _env_list(name: str, default: list) -> list:
    v = os.environ.get(name)
    if v:
        return [x.strip() for x in v.split(",") if x.strip()]
    return default

DEFAULT_CONFIG = {
    "cf_api_url": os.environ.get("CF_API_URL", "https://cf-temp-mail.example.workers.dev"),
    "cf_admin_token": os.environ.get("CF_ADMIN_TOKEN", "cfadmin"),
    "cf_domain": os.environ.get("CF_DOMAIN", "example.com"),   # 2026-09-27：与 duck_pool.py 默认对齐（实际绑定池）
    "cf_proxy": os.environ.get("CF_PROXY", "socks5h://127.0.0.1:1081"),
    "proxies": _env_list("DUCK_PROXIES", ["socks5://127.0.0.1:1081"]),
    "concurrency": 3,
    "mail_source": "cf",   # cf | outlook | hotmail | icloud
    "mail_sources_enabled": {"cf": True, "outlook": True, "hotmail": True, "icloud": True},
    "extract_token": os.environ.get("DUCK_EXTRACT_TOKEN", ""),
    "auto_supply": False,      # 自动供给开关：池子水位低时自动补货（注册账号+生成地址）
    "supply_min": 20,          # 未用地址低于此值触发补货
    "supply_target": 50,       # 补货目标水位
    "supply_interval": 120,    # 补货检查间隔（秒）
    "prod_enabled": False,     # 定时产号开关
    "prod_interval": 1,        # 产号间隔（小时）
    "prod_count": 30,          # 每次产号数量
    "prod_next_at": 0,         # 下次产号时间戳
    "vision": {"base": "", "model": "", "api_key": ""},  # 视觉识别网关（留空=代码内置默认）
}


CONFIG_LOCK = threading.RLock()   # 配置文件读改写锁（防丢更新/半文件）

# 2026-09-27：邮箱源统一白名单（fmail/Temp-Mail 已下线，替换为 hotmail/iCloud）
SOURCE_SPECS = {
    "cf": {"label": "CF 自建域", "has_pool": False},
    "outlook": {"label": "Outlook 号池", "has_pool": True},
    "hotmail": {"label": "Hotmail 号池", "has_pool": True},
    "icloud": {"label": "iCloud 隐藏邮箱", "has_pool": True},
}
SOURCE_KEYS = tuple(SOURCE_SPECS.keys())


def load_config() -> dict:
    with CONFIG_LOCK:
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH) as f:
                    d = json.load(f)
                cfg = dict(DEFAULT_CONFIG)
                cfg.update(d)
                # 兼容旧版：proxies 是纯字符串列表 → 迁移为代理对象
                if cfg.get("proxies") and isinstance(cfg["proxies"][0], str):
                    cfg["proxies"] = [
                        {"url": s.strip(), "enabled": True, "name": "",
                         "disabled_until": 0, "fail_reason": "",
                         "last_check": 0, "last_result": ""}
                        for s in cfg["proxies"] if s.strip()
                    ]
                return cfg
            except Exception:
                pass
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    with CONFIG_LOCK:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)   # 原子替换，避免读半截


def proxy_pool() -> list[dict]:
    """返回代理池（对象列表）。"""
    cfg = load_config()
    ps = cfg.get("proxies") or []
    if ps and isinstance(ps[0], str):
        ps = [{"url": s.strip(), "enabled": True, "name": "",
               "disabled_until": 0, "fail_reason": "",
               "last_check": 0, "last_result": ""} for s in ps if s.strip()]
    return ps


def available_proxies() -> list[str]:
    """可用代理 URL 列表：启用 且 未在禁用期内。"""
    now = time.time()
    out = []
    for p in proxy_pool():
        if not p.get("enabled", True):
            continue
        until = p.get("disabled_until", 0) or 0
        if until and until > now:
            continue
        out.append(p["url"])
    return out


def disable_proxy(url: str, reason: str, hours: float = 1.0) -> None:
    """禁用代理 N 小时（如被 DDG 限号/产号失败）。白名单(never_disable)跳过。"""
    with CONFIG_LOCK:   # 复合读改写整体加锁，防丢更新
        cfg = load_config()
        changed = False
        for p in cfg.get("proxies") or []:
            if isinstance(p, str):
                continue
            if p.get("url") == url:
                if p.get("never_disable"):
                    continue   # 白名单代理不禁用（如长驻出口，失败不代表出口死）
                p["disabled_until"] = time.time() + hours * 3600
                p["fail_reason"] = reason
                p["last_check"] = time.time()
                p["last_result"] = f"禁用: {reason}"
                changed = True
        if changed:
            save_config(cfg)


# ── 后台任务管理 ──
_TASKS_DB_SCHEMA = """CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, kind TEXT, title TEXT, status TEXT,
    started_at REAL, finished_at REAL, total INTEGER, done INTEGER,
    ok INTEGER, fail INTEGER, log_json TEXT, updated_at REAL)"""


def _task_db_init():
    try:
        conn = sqlite3.connect(duck_pool.DB_PATH, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(_TASKS_DB_SCHEMA)
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[tasks] 建表失败: {e}")


def _task_db_write(task, finished_at=None):
    try:
        with task._lock:
            values = (task.id, task.kind, task.title, task.status, task.started_at,
                      finished_at, task.total, task.done, task.ok, task.fail,
                      json.dumps(task.log[-300:], ensure_ascii=False), time.time())
        conn = sqlite3.connect(duck_pool.DB_PATH, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("INSERT INTO tasks(id,kind,title,status,started_at,finished_at,total,done,ok,fail,log_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                     "ON CONFLICT(id) DO UPDATE SET status=excluded.status,finished_at=COALESCE(excluded.finished_at, tasks.finished_at),total=excluded.total,done=excluded.done,ok=excluded.ok,fail=excluded.fail,log_json=excluded.log_json,updated_at=excluded.updated_at", values)
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[tasks] 落库失败: {e}")


def _task_db_items():
    try:
        conn = sqlite3.connect(duck_pool.DB_PATH, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        rows = conn.execute("SELECT id,kind,title,status,started_at,finished_at,total,done,ok,fail,log_json FROM tasks").fetchall()
        conn.close()
        now = time.time()
        out = []
        for r in rows:
            try:
                logs = json.loads(r[10] or "[]")
            except Exception:
                logs = []
            out.append({"id": r[0], "kind": r[1], "title": r[2], "status": r[3], "total": r[6], "done": r[7], "ok": r[8], "fail": r[9], "log": logs[-80:], "started_at": r[4], "finished_at": r[5], "elapsed": round((r[5] or now) - r[4], 1)})
        return out
    except Exception as e:
        print(f"[tasks] 读取失败: {e}")
        return []


_task_db_init()

class Task:
    def __init__(self, kind: str, title: str, total: int):
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.title = title
        self.total = total
        self.done = 0
        self.ok = 0
        self.fail = 0
        self.status = "running"   # running | done | error | cancelled
        self.log: list[str] = []
        self.started_at = time.time()
        self._lock = threading.Lock()
        self.stop_event = threading.Event()
        _task_db_write(self)

    def request_stop(self):
        self.stop_event.set()
        with self._lock:
            self.status = "cancelled"
        _task_db_write(self, time.time())

    def add_log(self, line: str):
        with self._lock:
            self.log.append(f"[{time.strftime('%H:%M:%S')}] {line}")
            if len(self.log) > 300:
                self.log = self.log[-300:]
        _task_db_write(self)

    def bump(self, ok: int = 0, fail: int = 0, done: int = 0):
        """线程安全地更新计数。"""
        with self._lock:
            self.ok += ok
            self.fail += fail
            self.done += done
            result = self.ok, self.fail, self.done
        _task_db_write(self)
        return result

    def snapshot(self) -> tuple:
        with self._lock:
            return self.ok, self.fail, self.done

    def progress(self) -> dict:
        with self._lock:
            return {
                "id": self.id, "kind": self.kind, "title": self.title,
                "total": self.total, "done": self.done, "ok": self.ok,
                "fail": self.fail, "status": self.status,
                "log": list(self.log[-80:]),
                "started_at": self.started_at,
                "elapsed": round(time.time() - self.started_at, 1),
            }


TASKS: dict[str, Task] = {}
TASKS_LOCK = threading.Lock()
EXTRACT_LOCK = threading.Lock()   # 提号并发限流锁（防止瞬时打爆 DB）
# SQLite lease is the authoritative cross-process lock; historical process-local
# locks do not coordinate with standalone batch/8897 workers.


def _reserve_alias_pending(base: str, prefix: str) -> tuple[bool, str]:
    """Atomically enforce 10-total/2-per-rolling-week/1-per-day (successful only).

    failed 记录不占额度：微软只对创建成功的别名计数，失败尝试不消耗配额，
    否则大批 failed 会让账号「假满」跳过（04:52 那批 asyncio 秒败的教训）。
    """
    from datetime import datetime, timedelta
    alias = f"{prefix}@outlook.com"
    now = datetime.now()
    created_at = now.strftime("%Y-%m-%d %H:%M:%S")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    today = now.strftime("%Y-%m-%d")
    conn = _db()
    try:
        # 2026-10-08（v3 复审修复）：BEGIN IMMEDIATE 前清残留事务（防 DDL/读写残留
        # 导致 "cannot start a transaction within a transaction"）；不 close 共享连接
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE")
        total = conn.execute(
            "SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? AND status IN ('used','ready')",
            (base,)).fetchone()[0]
        weekly = conn.execute(
            "SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? AND created_at>=? "
            "AND status IN ('used','ready')",
            (base, week_ago)).fetchone()[0]
        daily = conn.execute(
            "SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? AND substr(created_at,1,10)=? "
            "AND status IN ('used','ready')",
            (base, today)).fetchone()[0]
        if total >= 10:
            conn.rollback()
            return False, "累计别名额度已满(10/10)"
        if weekly >= 2:
            conn.rollback()
            return False, "7天滚动别名额度已满(2/2)"
        if daily >= 1:
            conn.rollback()
            return False, "今日别名额度已满(1/1)"
        cur = conn.execute("INSERT OR IGNORE INTO outlook_aliases(base_email,alias_email,status,created_at) "
                           "VALUES(?,?, 'pending', ?)", (base, alias, created_at))
        if cur.rowcount != 1:
            conn.rollback()
            return False, "别名预留冲突，未创建"
        conn.commit()
        return True, alias
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def _set_alias_creation_state(base: str, alias: str, state: str) -> None:
    conn = _db()
    try:
        if state == "delete":
            conn.execute("DELETE FROM outlook_aliases WHERE base_email=? AND alias_email=? AND status='pending'",
                         (base, alias))
        else:
            conn.execute("UPDATE outlook_aliases SET status=? WHERE base_email=? AND alias_email=? AND status='pending'",
                         (state, base, alias))
        conn.commit()
    finally:
        conn.close()


def _register_one_wrapper(task: Task, proxy: str, mail_source: str):
    try:
        res = duck_pool.register_one(proxy.replace("socks5://", "socks5h://"),
                                     mail_source=mail_source)
        task.add_log(f"✅ {proxy} 注册成功")
        task.bump(ok=1, done=1)
        # 2026-09-28：注册成功≠转发启用。注册后自动验证转发（163 发测试信 →
        # 读绑定箱确认到达 → forwarding_enabled=1 才可提号），空壳号不打标防烧号。
        try:
            import verify_forwarding as _vf
            vr = _vf.verify_one(res.get("user", ""))
            task.add_log(f"  转发验证: {vr.get('detail', '?')}")
            if not vr.get("enabled"):
                task.add_log("  ⚠️ 该号转发未启用，地址不会被提号（空壳防烧号）")
        except Exception as ve:
            task.add_log(f"  [!] 转发验证失败(不影响注册): {str(ve)[:120]}")
    except Exception as e:
        msg = str(e)
        task.add_log(f"[!] {proxy} 失败: {msg[:160]}")
        task.bump(fail=1, done=1)
        # DDG 侧限制类错误（quota/timing/风控）→ 禁用该代理 1 小时，下轮巡检恢复
        if any(k in msg.lower() for k in ("quota", "timing", "err_bn", "418", "rate_limit")):
            disable_proxy(proxy, "DDG 限号", 1.0)
            task.add_log(f"  ⏸ {proxy} 已禁用 1 小时（DDG 限号）")


def _mark_addr_cooldown(username: str) -> None:
    """标记母号子号冷却到次日 0 点（DDG 子号额度按自然日刷新）。
    产号任务跳过冷却中的号，避免定时产号全池白试。"""
    import datetime as _dt
    now = _dt.datetime.now()
    nxt = now.replace(hour=0, minute=0, second=0, microsecond=0) + _dt.timedelta(days=1)
    conn = _db()
    try:
        conn.execute(
            "UPDATE accounts SET addr_cooldown_until=? WHERE username=?",
            (nxt.timestamp(), username))
        conn.commit()
    except Exception:
        # 2026-10-08（v3 复审修复）：异常时回滚，避免写事务残留/写锁长期持有
        try:
            conn.rollback()
        except Exception:
            pass
        raise


ADDR_BATCH_PER_ACCT = max(1, int(os.environ.get("ADDR_BATCH_PER_ACCT", "5") or "5"))
_GEN_LOCK = threading.Lock()   # 产号任务(手动/自动补号/定时)全局互斥


def _gen_addresses_wrapper(task: Task, count: int):
    """顺序游标产号：从上次游标后按 username 顺序生成 @duck.com 地址。

    用户要求（2026-10-03）：自动补号/自动产子号/手动按钮统一逻辑——
    从游标顺序续进，今日已生成过子号的母号标记跳过（不重复产），
    到尾末回绕继续，绝不每次从头抽干前几个号；每号每批
    ADDR_BATCH_PER_ACCT 个，全局 total 达标即停。游标每处理完一个号
    即写入 meta 表，任务中断也不丢进度。
    """
    if not _GEN_LOCK.acquire(blocking=False):
        task.add_log("[!] 已有产号任务进行中，本次跳过（防并发重复产号）")
        if task.status != "cancelled":
            task.status = "done"
            _task_db_write(task, time.time())
        task.done = task.total
        return
    try:
        conn = _db()
        today = time.strftime("%Y-%m-%d")
        now_ts = time.time()
        rows = conn.execute(
            "SELECT a.username, a.access_token, "
            "COALESCE((SELECT count(*) FROM addresses ad "
            "          WHERE ad.username=a.username AND ad.created_at LIKE ?),0) AS today_cnt, "
            "COALESCE(a.fingerprint,'') AS fingerprint "
            "FROM accounts a "
            "WHERE a.access_token != '' AND (a.status IS NULL OR a.status='' OR a.status='ok') "
            "AND (a.addr_cooldown_until IS NULL OR a.addr_cooldown_until=0 "
            "     OR a.addr_cooldown_until <= ?) "
            "ORDER BY a.username",
            (today + '%', now_ts)).fetchall()
        # 冷却中的号跳过（日志可见，但不再遍历白试）
        cooled = conn.execute(
            "SELECT count(*) FROM accounts WHERE access_token != '' "
            "AND (status IS NULL OR status='' OR status='ok') "
            "AND addr_cooldown_until > ?", (now_ts,)).fetchone()[0]
        if cooled:
            task.add_log(f"[跳过] {cooled} 个母号在子号冷却中（明日恢复），不遍历")
        # conn 由线程本地管理，无需 close
        # 顺序游标续进：先在完整排序列表定位上次号（含今日已产号，避免
        # "上次号今日已产被过滤后查不到→从头"的缺口），从其后开始到尾末回绕，
        # 再过滤今日已生成过子号的号（用户要求：已产今天标记不生成）
        cursor = duck_pool.gen_cursor_get()
        start = 0
        if cursor:
            idx = next((i for i, r in enumerate(rows) if r[0] == cursor), -1)
            if idx != -1:
                start = idx + 1
                task.add_log(f"[游标] 从 {cursor} 后继续")
            else:
                task.add_log(f"[游标] 上次号 {cursor} 已不在池中，从头开始")
        else:
            task.add_log("[游标] 首次/无记录，从第一个号开始")
        ordered = rows[start:] + rows[:start]
        # 2026-10-05（逆向报告 4.1 预取模型）：按剩余日配额补货，而非"今日 0 产才产"。
        # today_cnt=r[2]；达到 DAILY_ADDR_LIMIT(20) 的母号不再进本轮，其余按剩余额度补。
        accounts = [r for r in ordered if r[2] < duck_pool.DAILY_ADDR_LIMIT]
        if not accounts:
            task.add_log("[!] 所有可用母号的今日地址配额均已用尽（或均处于冷却/无效），无需生成")
            if task.status != "cancelled":
                task.status = "done"
            _task_db_write(task, time.time())
            task.done = task.total
            return
        task.add_log(f"[产号] 可产 {len(accounts)} 个母号，每号按剩余配额补产（上限 {ADDR_BATCH_PER_ACCT}/批，日配额 {duck_pool.DAILY_ADDR_LIMIT}），达标 {task.total} 即停")

        used_addrs: set = set()
        lock = threading.Lock()
        stop = threading.Event()
        pool_proxies = available_proxies() or [duck_pool.CF_PROXY]
        if not pool_proxies:
            pool_proxies = [duck_pool.CF_PROXY]
        batch = ADDR_BATCH_PER_ACCT

        next_idx = 0
        idx_lock = threading.Lock()

        def _worker():
            if task.stop_event.is_set() or stop.is_set():
                return
            with idx_lock:
                nonlocal next_idx
                i = next_idx
                next_idx += 1
            if i >= len(accounts):
                return
            acct = accounts[i]
            px = pool_proxies[i % len(pool_proxies)]
            u, at, today_cnt, fp = acct
            # 2026-10-05：批大小 = min(每批上限, 今日剩余配额)，防超产到 DAILY_ADDR_LIMIT
            batch = min(ADDR_BATCH_PER_ACCT,
                        max(0, duck_pool.DAILY_ADDR_LIMIT - (today_cnt or 0)))
            if batch <= 0:
                return
            # 2026-09-27b：子号生成复用母号注册指纹（无=老号回退随机）
            http = _HTTP(px.replace("socks5://", "socks5h://"), imp=(fp or None))
            local_ok = 0
            dup_same = 0
            fail_reason = ""
            for _ in range(batch):   # 每号每批固定 batch 个，顺序轮转不抽干
                if stop.is_set() or task.stop_event.is_set():
                    break
                # 全局配额：以 DB 实际插入成功数为准，达标即全员停止
                ok_n, _, _ = task.snapshot()
                if ok_n >= task.total:
                    stop.set()
                    break
                code, d = api_generate_address(http, at)
                if code not in (200, 201) or not d.get("address"):
                    # 2026-10-08（v3 复审修复）：403/400 与 quota 区分——
                    # quota/max_number 明确=额度满才冷却；403 无 quota 字样=疑似 token 失效/风控不冷却；
                    # 400=参数错误不冷却（参照 accounts/check 的 403 区分模式）
                    if (code == 403 and ("quota" in str(d).lower() or "max_number" in str(d).lower())
                            or "quota" in str(d).lower() or "max_number" in str(d).lower()):
                        _mark_addr_cooldown(u)
                        fail_reason = "额度满"
                    elif code == 403:
                        fail_reason = "疑似 token 失效/风控"
                    elif code == 0:
                        # 仅连接类失败（code==0 网络/代理不可达）才禁用代理
                        disable_proxy(px, "代理不可达", 1.0)
                        fail_reason = f"网络错({px})"
                    else:
                        fail_reason = f"HTTP {code}"
                    break
                addr = f"{d['address']}@duck.com"
                inserted = False
                with lock:
                    # 全局配额检查 + 插入收敛到同一把锁内（防多线程超额：done > total）
                    ok_n, _, _ = task.snapshot()
                    if ok_n >= task.total:
                        stop.set()
                        break
                    if addr in used_addrs:
                        dup_same += 1
                        if dup_same >= 8:   # 额度满：DDG 反复返回同一地址，跳过该号
                            _mark_addr_cooldown(u)
                            fail_reason = "额度满(重复地址)"
                            break
                        continue
                    dup_same = 0   # 地址已变，重置重复计数
                    used_addrs.add(addr)
                    # 只有 DB 真正插入（新地址）才计数，重复地址不算成功
                    inserted = db_add_address(addr, u)
                if inserted:
                    task.bump(ok=1, done=1)
                    local_ok += 1
                else:
                    continue   # 重复地址：不计数（done 仅随 ok 增长），继续尝试
                ok_n, _, _ = task.snapshot()
                if ok_n >= task.total:
                    stop.set()
                time.sleep(1.2)
            # 游标推进：仅当本号实际产过地址或明确失败（额度满/网络/HTTP）时
            # 才记录，防止中断（0 成功且无失败）把未产号越过导致丢进度
            if local_ok >= 1 or fail_reason:
                try:
                    duck_pool.gen_cursor_set(u)
                except Exception:
                    pass
            # 每账号一行汇总（成功/失败原因），不再每地址刷屏
            if local_ok:
                task.add_log(f"✅ {u} +{local_ok} 地址")
            elif fail_reason:
                task.add_log(f"⚠️ {u} 跳过: {fail_reason}")
                task.bump(fail=1)

        with ThreadPoolExecutor(max_workers=min(len(accounts), 4)) as ex:
            futs = [ex.submit(_worker) for _ in accounts]
            for f in futs:
                f.result()
        if task.status != "cancelled":
            task.status = "done"
            _task_db_write(task, time.time())
        ok_n, fail_n, _ = task.snapshot()
        task.add_log(f"📊 完成: 新增 {ok_n} 地址 / 跳过 {fail_n}")
    except Exception as e:
        # 2026-10-09（组2 补充）：产号包装器无 except 保护——异常会传播到
        # _do_supply/_do_produce（它们也无保护），Task 状态永久 running → DB 幽灵任务。
        # 这里兜底：记日志 + 落 error 终态，保证 DB 不残留 running。
        try:
            task.add_log(f"[!] 产号任务异常: {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass
        try:
            with task._lock:
                if task.status not in ("done", "cancelled"):
                    task.status = "error"
            _task_db_write(task, time.time())
        except Exception as we:
            print(f"[!] _task_db_write 失败(task={task.id}): {type(we).__name__}: {str(we)[:150]}", flush=True)
    finally:
        _GEN_LOCK.release()


def _start_task(task: Task, fn, *args):
    with TASKS_LOCK:
        # 清理已完成且超 10 分钟的历史任务，防 TASKS 无界增长（每个 Task 持有日志）
        now = time.time()
        stale = [k for k, t in TASKS.items()
                 if t.status in ("done", "error", "cancelled") and (now - t.started_at) > 600]
        for k in stale:
            TASKS.pop(k, None)
        TASKS[task.id] = task

    def _runner():
        try:
            fn(task, *args)
        except Exception as e:
            # 防 worker 未捕获异常导致任务永久 running、阻塞该 kind 的 single-flight
            try:
                task.add_log(f"[!] 任务异常: {type(e).__name__}: {str(e)[:150]}")
            except Exception:
                pass
            # 2026-10-08（v3 复审修复）：done/cancelled 不被覆盖成 error（晚到异常不污染终态）
            with task._lock:
                if task.status not in ("done", "cancelled"):
                    task.status = "error"
            try:
                _task_db_write(task, time.time())
            except Exception as we:
                # 不再静默吞：落 stdout 便于排查状态未持久化
                print(f"[!] _task_db_write 失败(task={task.id}): {type(we).__name__}: {str(we)[:150]}", flush=True)

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    return task


# ── 自动供给（生产-消费闭环） ──

SUPPLY_LOCK = threading.Lock()
SUPPLY_WAKE = threading.Event()   # 可唤醒的补货间隔等待：配置改动/手动触发后立即醒来
SUPPLY_STATE = {"running": False, "last_at": 0, "last_result": "", "last_log": []}


def _unused_count() -> int:
    return db_unused_count()


def _do_supply() -> dict:
    """补货：先尽量用现有账号生成地址；水位（healthy 口径）仍低则注册新账号再生成。"""
    cfg = load_config()
    log: list[str] = []
    free0 = _unused_count()
    healthy0 = duck_pool.db_healthy_unused_count()
    log.append(f"当前未用 {free0}（healthy 可提 {healthy0 if healthy0 is not None else '?'}），目标 {cfg.get('supply_target')}")
    # 1) 现有账号生成
    need = cfg.get("supply_target", 50) - free0
    if need > 0:
        t = Task("supply", f"自动生成 {need} 个地址", need)
        _gen_addresses_wrapper(t, need)
        log += [l for l in t.log if not l.startswith("[") or True][-6:]
    free1 = _unused_count()
    healthy1 = duck_pool.db_healthy_unused_count()
    log.append(f"生成后未用 {free1}（healthy 可提 {healthy1 if healthy1 is not None else '?'}）")
    # 2) 水位（healthy 口径，2026-10-06：raw 高但 healthy=0 也要触发补货）仍低 → 注册新账号
    #    2026-10-08：查询失败(healthy1=None)=未知，本轮不补货（不当作 0 误触发）
    if healthy1 is not None and healthy1 < cfg.get("supply_min", 20):
        proxies = available_proxies()   # dict 迁移后必须用可用代理 URL 列表
        if not proxies:
            log.append("无可用代理，跳过注册补货（代理池全禁用/为空）")
        else:
            n_reg = max(1, min(3, len(proxies)))
            enabled = cfg.get("mail_sources_enabled") or {}
            src = cfg.get("mail_source") or "cf"
            if not enabled.get(src, True):
                src = next((s for s in SOURCE_KEYS
                            if enabled.get(s, True)), None)
            if not src:
                log.append("所有邮箱源均已禁用，跳过注册补货")
            elif duck_pool.source_circuit_blocked(src):
                # 2026-10-06：源级熔断——连续失败冷却中，跳过自动注册补货（防空转烧号）
                _st = duck_pool.source_circuit_state(src)
                _until = time.strftime("%H:%M:%S", time.localtime(_st.get("cooldown_until", 0)))
                log.append(f"[熔断] 邮箱源 {src} 冷却中（至 {_until}），跳过注册补货")
            else:
                log.append(f"尝试注册 {n_reg} 个新 DDG 账号补充产能 (邮箱源 {src})")
                t2 = Task("supply-reg", f"自动注册 {n_reg} 账号", n_reg)
                _run_register_batch(t2, n_reg, proxies, src)
                log.append(f"注册结果 成功{t2.ok}/失败{t2.fail}")
                # 2026-10-06：注册结果进熔断窗口（连续失败自动冷却 30 分钟）
                # 2026-10-08（v3 复审修复）：以「至少成功 1 个」判成功；
                # ok+fail==0（未实际执行）不记，避免取消/跳过误计
                if t2.ok + t2.fail > 0:
                    duck_pool.source_circuit_record(src, t2.ok > 0, "supply-reg")
            # 注册完再生成一轮
            free2 = _unused_count()
            need2 = cfg.get("supply_target", 50) - free2
            if need2 > 0:
                t3 = Task("supply", f"注册后补生成 {need2} 个", need2)
                _gen_addresses_wrapper(t3, need2)
                # 2026-10-08（v3 复审修复）：t3 结果落日志（被 _GEN_LOCK 跳过时也能看到原因）
                log.append(f"注册后补生成 新增{t3.ok}/跳过{t3.fail}")
                log += t3.log[-3:]
            log.append(f"最终未用 {_unused_count()}")
    return {"log": log, "ok": True}


def _supply_loop():
    """守护线程：周期检查水位，低了自动补货。"""
    while True:
        try:
            # 先 clear 再 wait：保证 wait 期间发生的 set 必被捕获；信号已消费不会空转
            SUPPLY_WAKE.clear()
            interval = max(5, int(load_config().get("supply_interval", 120)))
            SUPPLY_WAKE.wait(timeout=interval)
            cfg = load_config()
            if not cfg.get("auto_supply"):
                continue
            with SUPPLY_LOCK:
                if SUPPLY_STATE["running"]:
                    continue
                SUPPLY_STATE["running"] = True
            try:
                free = _unused_count()
                healthy = duck_pool.db_healthy_unused_count()
                if healthy is not None and healthy < cfg.get("supply_min", 20):
                    res = _do_supply()
                    with SUPPLY_LOCK:
                        SUPPLY_STATE["last_at"] = time.time()
                        h2 = duck_pool.db_healthy_unused_count()
                        SUPPLY_STATE["last_result"] = f"补货完成，未用 {_unused_count()}（healthy 可提 {h2 if h2 is not None else '?'}）"
                        SUPPLY_STATE["last_log"] = res["log"][-12:]
                else:
                    with SUPPLY_LOCK:
                        SUPPLY_STATE["last_result"] = f"水位正常 (raw={free} healthy={healthy if healthy is not None else '?'})"
            finally:
                with SUPPLY_LOCK:
                    SUPPLY_STATE["running"] = False
        except Exception as e:
            with SUPPLY_LOCK:
                SUPPLY_STATE["last_result"] = f"补货异常: {str(e)[:120]}"
                try:
                    SUPPLY_STATE["running"] = False
                except Exception:
                    pass


# 启动守护线程（FastAPI import 时启动一次）
_SUPPLY_THREAD = threading.Thread(target=_supply_loop, daemon=True)
_SUPPLY_THREAD.start()


# ── 定时产号（主人指定 N 小时自动生成一批 @duck.com 地址） ──

PROD_STATE = {"running": False, "last_at": 0, "last_result": "未运行"}
PROD_LOCK = threading.Lock()   # 手动/定时产号互斥


def _do_produce(count: int) -> dict:
    """产号一批：生成 count 个地址。返回日志。"""
    t = Task("prod", f"定时产号 {count} 个", count)
    _gen_addresses_wrapper(t, count)
    return {"log": t.log[-10:], "ok": t.ok, "fail": t.fail}


def _prod_loop():
    """定时产号守护线程：每 20s 检查是否到点。"""
    while True:
        try:
            time.sleep(20)
            cfg = load_config()
            if not cfg.get("prod_enabled"):
                continue
            now = time.time()
            nxt = cfg.get("prod_next_at", 0) or 0
            if nxt == 0:
                # 首次启用：默认 1 分钟后产第一批
                nxt = now + 60
                cfg["prod_next_at"] = nxt
                save_config(cfg)
                continue
            if now < nxt:
                continue
            with PROD_LOCK:
                if PROD_STATE["running"]:
                    continue
                PROD_STATE["running"] = True
            try:
                cnt = max(1, min(int(cfg.get("prod_count", 30) or 30), 1000))
                res = _do_produce(cnt)
                with PROD_LOCK:   # 2026-10-09（组2 qd-5）：状态位写统一进锁
                    PROD_STATE["last_at"] = now
                    PROD_STATE["last_result"] = f"产号 {res['ok']} 个，未用 {_unused_count()}"
                # 推进下次产号
                iv = max(0.1, float(cfg.get("prod_interval", 1) or 1))
                cfg["prod_next_at"] = now + iv * 3600
                save_config(cfg)
            finally:
                with PROD_LOCK:
                    PROD_STATE["running"] = False
        except Exception as e:
            with PROD_LOCK:
                PROD_STATE["last_result"] = f"产号异常: {str(e)[:120]}"
                try:
                    PROD_STATE["running"] = False
                except Exception:
                    pass


_PROD_THREAD = threading.Thread(target=_prod_loop, daemon=True)
_PROD_THREAD.start()


# ---- 2026-10-05：地址 active 健康检查后台预热线程（逆向报告 9.1）----
HEALTH_STATE = {"last_at": 0, "last_result": ""}


def _health_loop():
    """地址健康检查守护线程：每 30s 看是否有 TTL 过期/未检查的未提取地址，
    有则低并发补一轮（每轮最多 10 个、3 worker），结果写回 remote_active 缓存。
    只预热缓存，真正的 fail-closed 判定在 api_extract 的 require_healthy 提取里。"""
    while True:
        try:
            time.sleep(30)
            cfg = load_config()
            try:
                res = duck_pool.db_health_check_once(
                    limit=10, max_workers=3, ttl=43200,
                    proxy=str(cfg.get("cf_proxy") or ""))
                if res.get("checked"):
                    HEALTH_STATE["last_at"] = time.time()
                    HEALTH_STATE["last_result"] = (
                        f"检查 {res['checked']} 个: active={res['ok']} "
                        f"inactive={res['inactive']} err={res['err']}")
            except Exception:
                pass
        except Exception:
            pass


_HEALTH_THREAD = threading.Thread(target=_health_loop, daemon=True)
_HEALTH_THREAD.start()


# ── 代理池（检测/禁用/恢复） ──

def check_proxy_ok(url: str) -> bool:
    """测代理连通性：请求 DDG quack（返回 401/200 即通）。"""
    import requests
    norm = url.replace("socks5://", "socks5h://")
    try:
        r = requests.get("https://quack.duckduckgo.com/api/auth/validate-token",
                         proxies={"http": norm, "https": norm}, timeout=12)
        return r.status_code in (200, 401, 403, 429)
    except Exception:
        return False


def _proxy_loop():
    """每小时巡检代理池：失效禁用 1h；禁用期到恢复检测。

    锁外做网络检测（慢），短锁回写，避免长时间持锁阻塞配置操作。
    """
    while True:
        try:
            time.sleep(3600)
            # 锁内快照待检代理
            with CONFIG_LOCK:
                cfg = load_config()
                now = time.time()
                targets = [p.get("url") for p in cfg.get("proxies") or []
                           if isinstance(p, dict) and p.get("enabled", True)
                           and not p.get("never_disable")
                           and not (p.get("disabled_until", 0) or 0) > now]
            if not targets:
                continue
            results = [(url, check_proxy_ok(url)) for url in targets]
            # 短锁回写检测结果
            with CONFIG_LOCK:
                cfg = load_config()
                now = time.time()
                changed = False
                for url, ok in results:
                    for p in cfg.get("proxies") or []:
                        if isinstance(p, dict) and p.get("url") == url:
                            # 快照到回写期间被并发禁用 → 保留禁用，只刷检测时间
                            if (p.get("disabled_until", 0) or 0) > now:
                                p["last_check"] = now
                                changed = True
                                continue
                            p["last_check"] = now
                            if ok or p.get("never_disable"):
                                p["disabled_until"] = 0
                                p["last_result"] = "正常" if ok else "白名单: 检测失败不禁用"
                            else:
                                p["disabled_until"] = now + 3600
                                p["fail_reason"] = "连通失败"
                                p["last_result"] = "禁用: 连通失败"
                            changed = True
                if changed:
                    save_config(cfg)
        except Exception:
            pass


_PROXY_THREAD = threading.Thread(target=_proxy_loop, daemon=True)
_PROXY_THREAD.start()

@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(ROOT, "quackdeck_webui.html")) as f:
        return HTMLResponse(content=f.read(), headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
        })


@app.get("/api/config")
def api_config():
    return {"ok": True, "config": _redact_config(load_config())}


# 敏感配置键：GET 一律掩码回显，POST 空值/掩码时保留原值（防前端误覆盖）
_CONFIG_SECRET_KEYS = ("cf_admin_token", "extract_token", "clear_key")


def _redact_config(cfg: dict) -> dict:
    c = dict(cfg)
    for k in _CONFIG_SECRET_KEYS:
        if k in c and c[k]:
            c[k] = "***"
    vis = c.get("vision")
    if isinstance(vis, dict) and vis.get("api_key"):
        c["vision"] = {**vis, "api_key": "***"}
    return c


class ConfigReq(BaseModel):
    config: dict


@app.post("/api/config")
def api_save_config(req: ConfigReq):
    CONFIG_LOCK.acquire()  # 2026-10-08（v3 复审修复）：复合读改写整体加锁，防 _prod_loop 旧快照覆盖
    try:
        old_cfg = load_config()
        cfg = dict(old_cfg)
        cfg.update(req.config)
        # 敏感键空值/掩码 → 保留原值（GET 掩码回显后前端保存不能覆盖真实 secret）
        for k in _CONFIG_SECRET_KEYS:
            if str(cfg.get(k, "")).strip() in ("", "***"):
                cfg[k] = old_cfg.get(k, "")
        # vision 节深度合并：只允许提交覆盖 base/model/api_key 的新值，
        # 未提交的字段保留原值（防浅更新把 base/model 清空），api_key 空值/掩码保留原值
        vis = cfg.get("vision")
        old_vis = old_cfg.get("vision") or {}
        if isinstance(vis, dict):
            merged_vis = {**old_vis, **vis}
            if str(merged_vis.get("api_key", "")).strip() in ("", "***"):
                merged_vis["api_key"] = old_vis.get("api_key", "")
            cfg["vision"] = merged_vis
        # 归一化 mail_sources_enabled：强制新源键 bool，防非 dict/字符串 "false" 混入
        ms = cfg.get("mail_sources_enabled")
        if not isinstance(ms, dict):
            ms = {}
        cfg["mail_sources_enabled"] = {
            k: bool(ms.get(k, True)) for k in SOURCE_KEYS
        }
        # 默认源若被禁用 → 自动回退到第一个启用源，避免「默认源名不副实」
        cur = cfg.get("mail_source") or "cf"
        if cur not in SOURCE_KEYS:
            cur = "cf"
        if not cfg["mail_sources_enabled"].get(cur, True):
            cfg["mail_source"] = next(
                (s for s in SOURCE_KEYS
                 if cfg["mail_sources_enabled"].get(s, True)),
                cur)
        save_config(cfg)
    finally:
        CONFIG_LOCK.release()
    return {"ok": True, "config": _redact_config(cfg)}


@app.get("/api/accounts")
def api_accounts(page: int = 1, page_size: int = 25):
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    conn = _db()
    total = conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
    rows = conn.execute(
        "SELECT username, email, access_token, created_at, COALESCE(status,''), "
        "COALESCE(fingerprint,'') FROM accounts "
        "ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (page_size, (page - 1) * page_size)).fetchall()
    # conn 由线程本地管理，无需 close
    items = [{"username": r[0], "bind_email": r[1],
              "at_len": len(r[2] or ""), "created_at": r[3], "status": r[4],
              "fingerprint": r[5] or ""} for r in rows]
    return {"ok": True, "total": total, "page": page,
            "page_size": page_size, "items": items}


class ClearAllReq(BaseModel):
    confirm: bool


def _require_clear_key(x_clear_key: str) -> None:
    """破坏性端点独立密钥校验（X-Clear-Key 头）。未配置 clear_key -> 503 fail-closed。
    2026-10-06（6 模型交叉结论）：面板整体无鉴权是主人既有决定，破坏性端点单独加密钥。
    2026-10-08（v3 复审修复）：常数时间比较防时序攻击。"""
    cfg = load_config()
    k = str(cfg.get("clear_key") or "")
    if not k:
        raise HTTPException(503, "未配置 clear_key（duck_webui.json），拒绝破坏性操作")
    if not secrets.compare_digest((x_clear_key or "").encode("utf-8"), k.encode("utf-8")):
        raise HTTPException(403, "clear_key 无效")


@app.post("/api/accounts/clear_all")
def api_accounts_clear_all(req: ClearAllReq, x_clear_key: str = Header(default="")):
    """真删除全部母号及其关联子号；必须显式确认 + X-Clear-Key 头。"""
    _require_clear_key(x_clear_key)
    if req.confirm is not True:
        raise HTTPException(422, "confirm 必须为 true")
    conn = _db()
    try:
        accounts = conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
        addresses = conn.execute("SELECT count(*) FROM addresses").fetchone()[0]
        conn.execute("DELETE FROM addresses")
        conn.execute("DELETE FROM accounts")
        conn.commit()
        return {"ok": True, "accounts": accounts, "addresses": addresses}
    except Exception:
        conn.rollback()
        raise


class AcctDeleteReq(BaseModel):
    usernames: list[str] = []


@app.post("/api/accounts/delete")
def api_accounts_delete(req: AcctDeleteReq):
    """软删除勾选的母号（红线：不删行不清凭证，标记 status='deleted'）。

    子号(addresses)保留：已生成的可继续提号用。
    """
    us = (req.usernames or [])[:500]
    if not us:
        return {"ok": True, "deleted": 0}
    conn = _db()
    ph = ", ".join("?" * len(us))
    cur = conn.execute(
        f"UPDATE accounts SET status='deleted' WHERE username IN ({ph}) "
        # 2026-10-08（v3 复审修复）：原条件 status IS NULL/''/deleted 排除了所有有状态号，
        # 软删语义应为「非 deleted 都可删」——改为排除已删过的
        f"AND COALESCE(status,'') != 'deleted'", us)
    conn.commit()
    return {"ok": True, "deleted": cur.rowcount}


class AcctCheckReq(BaseModel):
    usernames: list[str] = []


_CHECK_LOCK = threading.Lock()   # 测活互斥：防并发点击重复产子号/重复请求


@app.post("/api/accounts/check")
def api_accounts_check(req: AcctCheckReq):
    """母号测活：POST /email/addresses 生成一个子号验证 token（200/201=有效）。

    dashboard 端点有会话/IP 绑定，换 IP 必 401，不能用来测活；
    generate 端点接受纯 token。测活成功顺带把子号入库（测活即产号）。
    网络错误/限流 → status='unknown'，不误标失效，也不覆盖已有 ok。
    """
    if not _CHECK_LOCK.acquire(blocking=False):
        raise HTTPException(409, "测活进行中，请稍候")
    try:
        conn = _db()
        proxies = available_proxies() or [duck_pool.CF_PROXY]
        us = list(dict.fromkeys((req.usernames or [])[:100]))   # 去重 + 上限
        results = {}
        for i, u in enumerate(us):
            row = conn.execute(
                "SELECT access_token, COALESCE(status,''), COALESCE(addr_cooldown_until,0), "
                "COALESCE(fingerprint,'') "
                "FROM accounts WHERE username=?", (u,)).fetchone()
            if not row or not row[0]:
                results[u] = {"status": "bad", "detail": "无 token"}
                continue
            old_st = row[1]
            cooldown_until = row[2] or 0
            fp = row[3]
            # 子号冷却中：直接跳过（次日 0 点自动恢复），不消耗额度也不误标
            if cooldown_until > time.time():
                results[u] = {"status": old_st or "unknown", "detail": "子号冷却中（额度满，次日恢复）"}
                continue
            px = proxies[i % len(proxies)].replace("socks5://", "socks5h://")  # 轮换出口
            try:
                # 2026-09-27b：测活产号复用母号注册指纹（无=老号回退随机）
                http = duck_pool._HTTP(px, imp=(fp or None))
                code, d = duck_pool.api_generate_address(http, row[0])
                if code in (200, 201) and d.get("address"):
                    st, detail = "ok", "正常"
                    try:   # 测活顺带产子号（每号日限 15-20，闲置产能利用）
                        duck_pool.db_add_address(f"{d['address']}@duck.com", u, "")
                    except Exception:
                        pass
                elif code == 403:
                    # 403 区分「额度满」与「真封禁」：quota/reach 类错误 → 标冷却而非 banned
                    low = str(d).lower()
                    if "quota" in low or "reach" in low or "limit" in low:
                        st, detail = old_st or "unknown", "额度满（标记子号冷却，次日恢复）"
                        _mark_addr_cooldown(u)
                    else:
                        st, detail = "banned", "被封禁/拒绝"
                elif code == 401:
                    st, detail = "bad", "token 失效"
                elif code == 0 or code == 429 or code >= 500:
                    st, detail = "unknown", f"网络/限流 HTTP {code}"
                    if old_st == "ok":
                        continue   # 已有 ok 不被网络错覆盖
                else:
                    st, detail = "unknown", f"HTTP {code} {str(d)[:60]}"
            except Exception as e:
                st, detail = "unknown", str(e)[:60]
                if old_st == "ok":
                    continue
            conn.execute("UPDATE accounts SET status=? WHERE username=?", (st, u))
            results[u] = {"status": st, "detail": detail}
        conn.commit()
        return {"ok": True, "results": results}
    finally:
        _CHECK_LOCK.release()


class RegisterReq(BaseModel):
    count: int = Field(1, ge=1, le=1000, description="注册数量，上限 1000")
    proxies: Optional[list[str]] = Field(None, max_length=50)
    mail_source: str = "cf"   # cf | outlook | hotmail | icloud
    concurrency: Optional[int] = Field(None, ge=1, le=20, description="注册并发 1-20")


@app.post("/api/register")
def api_register(req: RegisterReq):
    if req.mail_source not in SOURCE_KEYS:
        raise HTTPException(400, f"不支持的邮箱来源: {req.mail_source}（可选 {'/'.join(SOURCE_KEYS)}）")
    cfg = load_config()
    enabled = cfg.get("mail_sources_enabled") or {}
    if not any(enabled.get(source, True) for source in SOURCE_KEYS):
        raise HTTPException(400, "请先启用至少一个邮箱源")
    if not enabled.get(req.mail_source, True):
        raise HTTPException(400, "该邮箱源未启用，请到配置页启用")
    # 2026-10-06：源级熔断——冷却/连续失败中拒绝启动新注册
    if duck_pool.source_circuit_blocked(req.mail_source):
        _st = duck_pool.source_circuit_state(req.mail_source)
        _until = time.strftime("%H:%M:%S", time.localtime(_st.get("cooldown_until", 0)))
        raise HTTPException(409, f"邮箱源 {req.mail_source} 熔断冷却中（至 {_until}），拒绝注册")
    # 优先请求指定代理，否则用代理池中当前可用（未被禁用的）
    proxies = req.proxies or available_proxies() or []
    proxies = [p for p in proxies if p.strip()]
    if not proxies:
        raise HTTPException(400, "请配置出口代理列表")
    # 输入边界：代理条数/格式/长度校验（防恶意大 payload 打爆配额）
    if len(proxies) > 50:
        raise HTTPException(400, "代理列表最多 50 条")
    bad = [p for p in proxies
           if len(p) > 200 or not p.startswith(("http://", "https://", "socks5://", "socks5h://"))]
    if bad:
        raise HTTPException(400, f"代理格式不合法: {bad[0][:60]}（需 http(s)/socks5 前缀）")
    task = Task("register", f"注册 {req.count} 个 DDG 账号", req.count)
    # 预分配代理：每个任务轮换出口
    _start_task(task, _run_register_batch, req.count, proxies, req.mail_source, req.concurrency or 0)
    return {"ok": True, "task_id": task.id}


def _proxy_whitelisted(url: str) -> bool:
    """白名单判断：代理对象 never_disable=true（长驻出口等，失败不禁用）。"""
    with CONFIG_LOCK:
        for p in proxy_pool():
            if p.get("url") == url and p.get("never_disable"):
                return True
    return False


def _proxy_disabled(url: str) -> bool:
    """判断代理当前是否在禁用期内。"""
    with CONFIG_LOCK:
        for p in proxy_pool():
            if p.get("url") == url:
                return (p.get("disabled_until", 0) or 0) > time.time()
    return False


def _run_register_batch(task: Task, count: int, proxies: list[str], mail_source: str, concurrency: int = 0):
    """注册 count 个账号。每个名额自动轮换所有出口——失败换下一个 IP，
    直到成功或出口耗尽（DDG 每出口每天 1 个注册配额）。"""
    proxies = [p for p in proxies if p.strip()]
    src_name = SOURCE_SPECS.get(mail_source, {}).get("label", mail_source)
    # 修复：起批前清理过期半成品，防止恢复路径白吃名额（恢复不 pick 新号却 bump ok，
    # 导致 count 名额被旧半成品消耗、outlook 号残留 available）
    # 时间窗：只清本任务开始前遗留的（updated_at < 任务开始），不清并发任务正在跑的
    task_start_s = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(task.started_at))
    # 2026-10-08（v3 复审修复）：清理写操作用「15 分钟前」阈值——
    # 仅早于任务开始就标 failed 会误杀并发任务里 updated_at 较早（但仍在等信）的账号
    _stale_cut = time.strftime("%Y-%m-%d %H:%M:%S",
                               time.localtime(task.started_at - 15 * 60))
    try:
        conn = _db()
        cur = conn.execute(
            "UPDATE attempts SET stage='failed' WHERE stage IN "
            "('signup_created','recovering','wait_mail','verified') AND updated_at < ?",
            (_stale_cut,))
        conn.commit()
        if cur.rowcount:
            task.add_log(f"[清理] 过期半成品 {cur.rowcount} 条 → failed（防恢复路径吃名额）")
        # Release stale mailboxes associated with failed attempts older than this task.
        # 2026-09-27 四源：outlook/hotmail 释放 outlook_accounts（hotmail 限定域），icloud 释放 icloud_accounts。
        if mail_source in ("outlook", "hotmail"):
            stale_emails = [r[0] for r in conn.execute(
                "SELECT email FROM attempts WHERE stage='failed' AND mail_source=? "
                "AND updated_at < ?", (mail_source, task_start_s)).fetchall()]
            if stale_emails:
                ph = ",".join("?" for _ in stale_emails)
                if mail_source == "hotmail":
                    dom_in = ",".join("?" * len(duck_pool.HOTMAIL_DOMAINS))
                    cur2 = conn.execute(
                        f"UPDATE outlook_accounts SET status='available', fail_reason=NULL "
                        f"WHERE status='in_use' AND email IN ({ph}) AND "
                        f"substr(email, instr(email,'@')+1) IN ({dom_in})",
                        [*stale_emails, *sorted(duck_pool.HOTMAIL_DOMAINS)])
                else:
                    dom_ex = ",".join("?" * len(duck_pool.HOTMAIL_DOMAINS))
                    cur2 = conn.execute(
                        f"UPDATE outlook_accounts SET status='available', fail_reason=NULL "
                        f"WHERE status='in_use' AND email IN ({ph}) AND "
                        f"substr(email, instr(email,'@')+1) NOT IN ({dom_ex})",
                        [*stale_emails, *sorted(duck_pool.HOTMAIL_DOMAINS)])
                conn.commit()
                if cur2.rowcount:
                    task.add_log(f"[清理] 释放本任务关联认领 {cur2.rowcount} 个")
        elif mail_source == "icloud":
            stale_emails = [r[0] for r in conn.execute(
                "SELECT email FROM attempts WHERE stage='failed' AND mail_source='icloud' "
                "AND updated_at < ?", (task_start_s,)).fetchall()]
            if stale_emails:
                ph = ",".join("?" for _ in stale_emails)
                cur2 = conn.execute(
                    f"UPDATE icloud_accounts SET status='available', fail_reason=NULL "
                    f"WHERE status='in_use' AND email IN ({ph})", stale_emails)
                conn.commit()
                if cur2.rowcount:
                    task.add_log(f"[清理] 释放本任务关联认领 {cur2.rowcount} 个")
    except Exception as e:
        task.add_log(f"[!] 半成品清理失败(继续): {e}")
    task.add_log(f"开始注册 {count} 个账号，出口轮换 {len(proxies)} 个，绑定 {src_name}")

    def _try_one(i: int):
        if task.stop_event.is_set():
            task.add_log(f"[停止] 名额 {i + 1} 已跳过")
            return
        idx_base = i
        last_err = ""
        tried = 0
        MAX_TRY = 3   # 每名额最多尝试次数（每次 register_one 都换新连接/新 IP）
        for attempt in range(len(proxies) * MAX_TRY):
            px = proxies[(idx_base + attempt) % len(proxies)]
            if _proxy_disabled(px):
                continue   # 跳过已禁用代理（防重复尝试浪费）
            tried += 1
            try:
                r = duck_pool.register_one(px.replace("socks5://", "socks5h://"),
                                           mail_source=mail_source,
                                           recover=False)   # 批量任务不恢复半成品（起批已清理）
                task.add_log(f"✅ {px} 注册成功: {r.get('user')}")
                task.bump(ok=1, done=1)
                return
            except Exception as e:
                last_err = str(e)
                low = last_err.lower()
                task.add_log(f"[!] {px} 第{tried}次尝试失败: {last_err[:100]}")
                # 白名单出口（never_disable）每次连接换出口 IP，timing/限流
                # 不代表出口死——不禁用，靠重试撞干净 IP
                if _proxy_whitelisted(px):
                    continue
                # 只在最后尝试后禁用本地固定出口
                if attempt == len(proxies) * MAX_TRY - 1:
                    if any(k in low for k in ("quota", "timing", "err_bn", "418", "rate_limit")):
                        disable_proxy(px, "DDG 限号", 1.0)
                    elif any(k in low for k in ("failed to connect", "failed to perform",
                                                "socks5", "cannot complete", "curl: (7)",
                                                "curl: (97)", "connection refused",
                                                "timed out", "proxy")):
                        disable_proxy(px, "代理不可达", 1.0)
        task.add_log(f"[!] 名额 {i + 1} 重试 {MAX_TRY} 次仍失败: {last_err[:120]}")
        task.bump(fail=1, done=1)

    # 并发钳制到 1-20（请求级 concurrency 优先，否则配置值）；显式日志不静默
    cfg_conc = concurrency if concurrency else load_config().get("concurrency", 6)
    if concurrency:
        conc = max(1, min(int(concurrency), 20))
    else:
        try:
            conc = int(cfg_conc) if cfg_conc is not None else 6
        except (TypeError, ValueError):
            conc = 6
        conc = max(1, min(conc, 20))
    task.add_log(f"注册并发 {conc}（配置值 {cfg_conc!r}，钳制范围 1-20）")
    with ThreadPoolExecutor(max_workers=max(1, min(count, conc))) as ex:
        futs = [ex.submit(_try_one, i) for i in range(count)]
        for f in futs:
            # 2026-10-09（组2 qd-3）：单名额未捕获异常不中断主循环——
            # 保证收尾清理与 status=done 照常执行（否则任务永久卡 running）
            try:
                f.result()
            except Exception as e:
                task.add_log(f"[!] 名额执行异常: {type(e).__name__}: {str(e)[:150]}")
    # Release mailboxes recorded by unfinished attempts older than this task;
    # never update the whole pool or touch concurrent tasks' in-flight accounts.
    # 2026-09-27 四源：outlook/hotmail 释放 outlook_accounts（hotmail 限定域），icloud 释放 icloud_accounts。
    try:
        conn = _db()
        if mail_source in ("outlook", "hotmail"):
            claimed = [r[0] for r in conn.execute(
                "SELECT email FROM attempts WHERE mail_source=? AND stage IN "
                "('signup_created','recovering','wait_mail','verified') AND updated_at < ?",
                (mail_source, task_start_s)).fetchall()]
            if claimed:
                ph = ", ".join("?" for _ in claimed)
                if mail_source == "hotmail":
                    dom_in = ",".join("?" * len(duck_pool.HOTMAIL_DOMAINS))
                    cur = conn.execute(
                        f"UPDATE outlook_accounts SET status='available', fail_reason=NULL "
                        f"WHERE status='in_use' AND email IN ({ph}) AND "
                        f"substr(email, instr(email,'@')+1) IN ({dom_in})",
                        [*claimed, *sorted(duck_pool.HOTMAIL_DOMAINS)])
                else:
                    dom_ex = ",".join("?" * len(duck_pool.HOTMAIL_DOMAINS))
                    cur = conn.execute(
                        f"UPDATE outlook_accounts SET status='available', fail_reason=NULL "
                        f"WHERE status='in_use' AND email IN ({ph}) AND "
                        f"substr(email, instr(email,'@')+1) NOT IN ({dom_ex})",
                        [*claimed, *sorted(duck_pool.HOTMAIL_DOMAINS)])
                conn.commit()
                if cur.rowcount:
                    task.add_log(f"[收尾] 释放本任务关联认领 {cur.rowcount} 个")
        elif mail_source == "icloud":
            claimed = [r[0] for r in conn.execute(
                "SELECT email FROM attempts WHERE mail_source='icloud' AND stage IN "
                "('signup_created','recovering','wait_mail','verified') AND updated_at < ?",
                (task_start_s,)).fetchall()]
            if claimed:
                ph = ", ".join("?" for _ in claimed)
                cur = conn.execute(
                    f"UPDATE icloud_accounts SET status='available', fail_reason=NULL "
                    f"WHERE status='in_use' AND email IN ({ph})", claimed)
                conn.commit()
                if cur.rowcount:
                    task.add_log(f"[收尾] 释放本任务关联认领 {cur.rowcount} 个")
    except Exception as e:
        task.add_log(f"[!] 收尾清理失败: {e}")
    if task.status != "cancelled":
        task.status = "done"
    task.add_log(f"完成: 成功 {task.ok} / 失败 {task.fail}")


class GenReq(BaseModel):
    count: int = 10


@app.post("/api/addresses/generate")
def api_gen_addresses(req: GenReq):
    if req.count < 1 or req.count > 10000:
        raise HTTPException(400, "count 范围 1-10000")
    # single-flight 拒重：并发产号任务会同时遍历同一批母号、突破 DAILY_ADDR_LIMIT
    with TASKS_LOCK:
        running = [t for t in TASKS.values() if t.kind == "gen" and t.status == "running"]
    if running:
        raise HTTPException(409, f"已有产号任务在跑（task={running[0].id}），请等它完成或先停止")
    task = Task("gen", f"生成 {req.count} 个地址", req.count)
    _start_task(task, _gen_addresses_wrapper, req.count)
    return {"ok": True, "task_id": task.id}


@app.get("/api/tasks")
def api_tasks():
    db_items = {item["id"]: item for item in _task_db_items()}
    with TASKS_LOCK:
        for task in TASKS.values():
            db_items[task.id] = task.progress()
    items = sorted(db_items.values(), key=lambda x: x["started_at"], reverse=True)
    return {"ok": True, "items": items}


@app.get("/api/overview")
def api_overview():
    """概览页聚合：今日提号 / 今日注册结果 / 绑定来源分布 / 最近地址（A 版风格概览数据源）。"""
    conn = _db()
    today = time.strftime("%Y-%m-%d")
    # 今日提号（used_for = extracted:YYYY-MM-DD HH:MM:SS）
    extracted_today = conn.execute(
        "SELECT count(*) FROM addresses WHERE used_for LIKE ?",
        (f"extracted:{today}%",)).fetchone()[0]
    # 今日注册（attempts.created_at 为发起时间；成功以 accounts.created_at 为准）
    # 口径：失败率 = 今日发起且已失败的尝试 / (今日成功 + 今日发起失败)——非实时终态，仅供参考
    reg_ok_today = conn.execute(
        "SELECT count(*) FROM accounts WHERE created_at LIKE ?",
        (f"{today}%",)).fetchone()[0]
    reg_fail_today = conn.execute(
        "SELECT count(*) FROM attempts WHERE created_at LIKE ? AND stage IN ('failed','dead','retry_limit')",
        (f"{today}%",)).fetchone()[0]
    # 绑定邮箱来源分布
    src_rows = conn.execute(
        "SELECT source, count(*) FROM bind_mailboxes GROUP BY source").fetchall()
    src_dist = {r[0]: r[1] for r in src_rows}
    # 最近 6 条地址（概览只读列表；绑定邮箱由前端按 username 关联避免复杂 JOIN）
    recent_rows = conn.execute(
        "SELECT address, username, created_at, used_for, tags FROM addresses "
        "ORDER BY created_at DESC LIMIT 6").fetchall()
    recent = [{"address": r[0], "username": r[1], "created_at": r[2],
               "used_for": r[3] or "", "tags": r[4] or ""} for r in recent_rows]
    return {"ok": True,
            "today": {"extracted": extracted_today,
                      "reg_ok": reg_ok_today,
                      "reg_fail": reg_fail_today,
                      "fail_rate": round(reg_fail_today * 100 / (reg_ok_today + reg_fail_today), 1) if (reg_ok_today + reg_fail_today) else 0},
            "bind_sources": src_dist,
            "recent": recent}


@app.post("/api/tasks/{task_id}/stop")
def api_task_stop(task_id: str):
    with TASKS_LOCK:
        t = TASKS.get(task_id)
        if not t:
            raise HTTPException(404, "任务不存在")
    # 2026-10-09（组2 qd-3）：request_stop 内含 DB 写（最长等 30s 锁），
    # 移出 TASKS_LOCK 防全局任务锁被长占用阻塞 /api/tasks
    if t.status == "running":
        t.request_stop()
        return {"ok": True, "id": t.id, "status": "cancelled"}
    return {"ok": True, "id": t.id, "status": t.status}


@app.get("/api/addresses")
def api_addresses(limit: int = 50, offset: int = 0, unused: bool = False,
                  search: str = "", filt: str = "all", tag: str = ""):
    limit = min(max(1, limit), 200)
    offset = max(0, offset)
    conn = _db()
    where = []
    params = []
    if filt == "unused" or (unused and filt == "all"):
        where.append("(used_for IS NULL OR used_for='')")
    elif filt == "extracted":
        where.append("used_for LIKE 'extracted:%'")
    elif filt == "gpt":
        where.append("used_for LIKE 'gpt_registered:%'")
    elif filt == "used":
        where.append("(used_for IS NOT NULL AND used_for != '')")
    search_terms = [term.strip() for term in search.split(',') if term.strip()]
    if search_terms:
        search_where = []
        for term in search_terms:
            # 2026-10-09（组2 qd-3）：转义 LIKE 通配符，防用户输入 %/_ 做模糊枚举
            esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            search_where.append(
                "(address LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\' OR remark LIKE ? ESCAPE '\\')")
            params.extend([f"%{esc}%"] * 3)
        where.append("(" + " OR ".join(search_where) + ")")
    tag_terms = [term.strip() for term in tag.split(',') if term.strip()]
    if tag_terms:
        invalid_tags = [term for term in tag_terms if not re.fullmatch(r"[A-Za-z0-9_-]+", term)]
        if invalid_tags:
            raise HTTPException(400, "tag 仅支持字母、数字、-、_")
        tag_where = ["(',' || tags || ',') LIKE ?" for _ in tag_terms]
        where.append("(" + " OR ".join(tag_where) + ")")
        params.extend(f"%,{term},%" for term in tag_terms)
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(
        f"SELECT count(*) FROM addresses {wsql}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT address, username, created_at, used_for, tags, remark FROM addresses {wsql} "
        f"ORDER BY created_at DESC LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
    # conn 由线程本地管理，无需 close
    items = [{"address": r[0], "username": r[1], "created_at": r[2],
              "used_for": r[3] or "", "tags": r[4] or "", "note": r[5] or ""} for r in rows]
    return {"ok": True, "total": total, "items": items}


class MarkReq(BaseModel):
    used_for: str = ""


@app.post("/api/addresses/{address}/mark")
def api_mark_used(address: str, req: MarkReq):
    # 2026-09-27: 地址不存在返回 404（避免前端假成功）
    if not duck_pool.db_mark_used(address, req.used_for):
        raise HTTPException(404, f"地址不存在: {address}")
    return {"ok": True}


class AddrDeleteReq(BaseModel):
    addresses: list[str] = []


@app.post("/api/addresses/delete")
def api_addresses_delete(req: AddrDeleteReq):
    """软删除勾选地址（仅未用；已提取/已消费的 skipped 保护，行与凭证保留）。"""
    addrs = [a.strip() for a in (req.addresses or []) if a and a.strip()][:500]
    if not addrs:
        return {"ok": True, "deleted": 0, "skipped": 0}
    r = duck_pool.db_soft_delete_addresses(addrs)
    return {"ok": True, **r}


@app.post("/api/addresses/clear_all")
def api_addresses_clear_all(req: ClearAllReq, x_clear_key: str = Header(default="")):
    """真删除全部地址；必须显式确认 + X-Clear-Key 头。"""
    _require_clear_key(x_clear_key)
    if req.confirm is not True:
        raise HTTPException(422, "confirm 必须为 true")
    # 2026-10-09（组2 qd-3）：运行中的产号/注册任务互斥——清空期间写库会产生孤儿/半成品。
    # 内存 TASKS + PROD/SUPPLY 状态都查：prod/supply 任务直接调 _gen_addresses_wrapper，不进内存 TASKS
    with TASKS_LOCK:
        running = [t for t in TASKS.values()
                   if t.kind in ("gen", "register", "supply", "supply-reg", "prod")
                   and t.status == "running"]
    if running:
        raise HTTPException(409, f"有任务运行中（task={running[0].id}），请先停止再清空")
    if PROD_STATE["running"] or SUPPLY_STATE["running"]:
        raise HTTPException(409, "产号/补货正在运行，请稍后重试")
    conn = _db()
    try:
        n = conn.execute("SELECT count(*) FROM addresses").fetchone()[0]
        conn.execute("DELETE FROM addresses")
        conn.commit()
        duck_pool.logger.info(f"[clear_all] 已真删除全部 {n} 条地址")
        return {"ok": True, "cleared": n}
    except Exception:
        conn.rollback()
        raise


@app.post("/api/addresses/clear_unused")
def api_addresses_clear_unused():
    """软删除全部未用地址（保留行；已消费地址不受影响）。"""
    n = duck_pool.db_clear_unused_addresses()
    return {"ok": True, "cleared": n}


class MetaReq(BaseModel):
    tags: str = ""
    note: str = ""


@app.post("/api/addresses/{address}/meta")
def api_set_meta(address: str, req: MetaReq):
    """保存子号元数据：tags（逗号分隔）+ note。"""
    # 2026-09-27: 地址不存在返回 404（避免前端假成功）
    if not duck_pool.set_address_meta(address, req.tags, req.note):
        raise HTTPException(404, f"地址不存在: {address}")
    return {"ok": True}


class ImportStatsReq(BaseModel):
    text: str = ""


@app.post("/api/addresses/import_stats")
def api_import_stats(req: ImportStatsReq):
    """批量地址导入三分类统计（只统计不入库）：count/valid/duplicates/invalid。"""
    st = duck_pool.import_addresses_stats(req.text)
    return {"ok": True, **st}


class ImportCommitReq(BaseModel):
    text: str = ""
    username: str = ""


@app.post("/api/addresses/import_commit")
def api_import_commit(req: ImportCommitReq):
    """批量地址导入并入库存（可指定 username 关联）。"""
    st = duck_pool.import_addresses_commit(req.text, req.username)
    return {"ok": True, **st}


class AliasReq(BaseModel):
    recipient: str = ""
    duck_user: str = ""


@app.post("/api/alias/generate")
def api_alias_generate(req: AliasReq):
    """生成 DDG 反向别名：recipient_at_domain_duckuser@duck.com"""
    try:
        alias = duck_pool.reverse_alias(req.recipient, req.duck_user)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "alias": alias}


@app.get("/api/addresses/{address}/inbox")
def api_inbox(address: str):
    """查地址绑定邮箱的收件箱（邮件列表 + OTP）。"""
    try:
        return _api_inbox_impl(address)
    except HTTPException:
        raise
    except Exception as e:
        duck_pool.logger.warning(f"[inbox] {address} 查询失败: {type(e).__name__}: {str(e)[:150]}")
        return {"ok": False, "address": address, "detail": f"收件箱查询失败: {type(e).__name__}: {str(e)[:120]}"}


# ===================== 收件箱修复 helper（2026-10-10）=====================
# 修复：outlook/hotmail 源收件箱改为 Graph 直列最近 15 封（原来只等 OTP 18s 超时空）；
#       cf 源正文/主题/OTP 解析质量提升。只改本文件，不动 duck_pool.py 注册链路函数。

import re as _re
import html as _html
import json as _json
import logging as _logging
import urllib.request as _urq
import urllib.parse as _urp
import urllib.error as _ure
from email import message_from_bytes as _mfbytes, message_from_string as _mfstr
from email.header import decode_header as _dechdr
from email.utils import parseaddr as _parseaddr

_inbox_log = _logging.getLogger("quackdeck.inbox")


def _mime_subject(raw_subject) -> str:
    """RFC2047 解码主题；每片段 decode('utf-8','replace') 拼接，空则 (无主题)"""
    if not raw_subject:
        return "(无主题)"
    try:
        parts = []
        for frag, enc in _dechdr(str(raw_subject)):
            if isinstance(frag, bytes):
                try:
                    parts.append(frag.decode(enc or "utf-8", "replace"))
                except LookupError:  # 未知字符集回退 utf-8
                    parts.append(frag.decode("utf-8", "replace"))
            else:
                parts.append(frag)
        s = "".join(parts).strip()
    except Exception:
        s = str(raw_subject).strip()
    return s or "(无主题)"


def _clean_html_body(s: str, limit: int = 500) -> str:
    """先整块剥 <style>/<script>，再剥标签，再 unescape，压缩空白，截断"""
    s = s or ""
    s = _re.sub(r"(?is)<(style|script)\b.*?</\1\s*>", " ", s)
    s = _re.sub(r"(?is)<!--.*?-->", " ", s)
    s = _re.sub(r"(?s)<[^>]+>", " ", s)
    s = _html.unescape(s)
    s = _re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _safe_otp(text: str) -> str:
    """extract_otp 找不到会抛 RuntimeError，吞掉返回空串。

    收件箱场景补充纯文本验证码兜底。2026-12-11 实测：Meta 邮件主题是
    「Use code 975409 to log in」「Confirm your email for your new Meta account」，
    原兜底只认 "verification code / Verifizierungscode / Bestätigungscode"，
    对 Meta 全系列邮件一律返回空 → 收件箱展示有 subject 无 otp。
    现改为：extract_otp → 多语种关键词 → 主题里的 code → 正文首个独立 6 位数字。
    """
    try:
        v = duck_pool.extract_otp(text) or ""
        if v:
            return v
    except Exception:
        pass
    # 多语种关键词兜底
    m = _re.search(
        r"(?:verification code|verifizierungscode|best[aä]tigungscode|"
        r"c[oó]digo de (?:verificaci[oó]n|confirmaci[oó]n)|code de v[eé]rification|"
        r"codice di (?:verifica|conferma)|use code|login code|your code|confirm your email|"
        r"entering the following code|code\.\s*login)"
        r"[^0-9]{0,200}([0-9]{6})", text, _re.I)
    if m:
        return m.group(1)
    # 主题行直接带 6 位码
    m = _re.search(r"Subject:[^\r\n]*?\b([0-9]{6})\b", text, _re.I)
    if m:
        return m.group(1)
    return ""


def _outlook_graph_list(bind_email: str, cid: str, rt: str, top: int = 15):
    """Graph 直列收件箱最近 N 封，不轮询等待。

    与 _outlook_wait_graph 同款：GRAPH_SCOPE 优先，失败降级 MAILREAD_SCOPE；
    401 重刷一次、403 强制降级 MAILREAD；轮换 refresh_token 用真实签名
    _outlook_persist_refresh_token(email, old, new) 持久化。
    任何失败不抛异常：返回 (mails, detail)，已收集邮件照常返回。
    """
    mails, detail = [], ""
    state = {"rt": rt, "token": None}

    def _refresh(force_scope: str | None = None) -> bool:
        last_err = None
        scopes = [force_scope] if force_scope else \
            (duck_pool.OUTLOOK_GRAPH_SCOPE, duck_pool.OUTLOOK_MAILREAD_SCOPE)
        if force_scope is None and state["token"]:
            return True  # 已有 token 且未强制降级，直接复用
        for scope in scopes:
            try:
                r = duck_pool._outlook_refresh_access_token(state["rt"], cid, scope)
                access = r.get("access_token")
                if not access:
                    raise RuntimeError("空 access_token")
                state["token"] = access
                new_rt = r.get("refresh_token")
                if new_rt and new_rt != state["rt"]:
                    old = state["rt"]
                    state["rt"] = new_rt
                    try:
                        duck_pool._outlook_persist_refresh_token(bind_email, old, new_rt)
                    except Exception as e:
                        _inbox_log.warning("persist refresh_token 失败 %s: %s", bind_email, e)
                return True
            except Exception as e:
                last_err = e
                _inbox_log.warning("graph refresh scope=%s 失败 %s: %s", scope, bind_email, e)
        raise RuntimeError(f"token 刷新失败: {last_err}")

    def _fetch() -> list:
        qs = _urp.urlencode({
            "$top": str(top),
            "$orderby": "receivedDateTime DESC",
            "$select": "id,from,subject,body,bodyPreview,receivedDateTime",
        }, quote_via=_urp.quote)
        url = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?" + qs
        req = _urq.Request(url, headers={"Authorization": "Bearer " + state["token"]})
        with _urq.urlopen(req, timeout=15) as resp:
            return _json.loads(resp.read().decode("utf-8", "replace")).get("value", [])

    try:
        _refresh()
        try:
            items = _fetch()
        except _ure.HTTPError as e:
            # 401：token 过期，重刷一次再试；403：GRAPH scope 权限不足，降级 MAILREAD 重试
            if e.code == 401:
                _refresh()
                items = _fetch()
            elif e.code == 403:
                _refresh(force_scope=duck_pool.OUTLOOK_MAILREAD_SCOPE)
                items = _fetch()
            else:
                raise
    except Exception as e:
        _inbox_log.warning("outlook graph 列收件箱失败 %s: %s", bind_email, e)
        return mails, f"Graph 读取失败: {e}"

    for it in items:
        try:  # 单封解析失败不影响其它邮件
            body_obj = it.get("body") or {}
            content = body_obj.get("content") or ""
            if content:
                full = content
                body = _clean_html_body(content, limit=2000)
            else:
                full = body = it.get("bodyPreview") or ""
                body = body[:2000]
            addr = ((it.get("from") or {}).get("emailAddress") or {}).get("address", "")
            mails.append({
                "id": it.get("id", ""),
                "from": addr,
                "otp": _safe_otp(full),
                "raw_len": len(content or full),
                "subject": (it.get("subject") or "").strip() or "(无主题)",
                "date": it.get("receivedDateTime", ""),
                "body": body,
            })
        except Exception as e:
            _inbox_log.warning("解析 Graph 邮件失败 %s: %s", it.get("id"), e)
    return mails, detail


def _cf_mail_to(raw: str) -> str:
    """从原始邮件头里取 To: 地址（共享母箱下用于精确区分收件人）。"""
    if not raw:
        return ""
    m = _re.search(r"^To:\s*(.+)$", raw, _re.I | _re.M)
    if not m:
        return ""
    return _parseaddr(m.group(1))[1].strip().lower()


def _parse_cf_mail(m: dict) -> dict:
    """解析单封 cf 邮件：真实 From、RFC2047 主题、去 CSS 正文、extract_otp"""
    raw = m.get("raw") or ""
    msg = _mfbytes(raw) if isinstance(raw, bytes) else _mfstr(raw)

    real_from = _parseaddr(str(msg.get("From") or ""))[1]
    sender = real_from or m.get("source") or ""

    plain, htm = "", ""
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            text = str(part.get_payload() or "")
        if ctype == "text/plain" and not plain:
            plain = text
        elif ctype == "text/html" and not htm:
            htm = text

    if plain.strip():
        body = _re.sub(r"\s+", " ", _html.unescape(plain)).strip()[:2000]
    else:
        body = _clean_html_body(htm, limit=2000)

    raw_str = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
    # OTP：优先解析后正文（plain/html 清洗），再回退 raw（与注册链路 extract_otp 行为一致，
    # 避免 base64/HTML 编码正文漏提——多模型审查意见）
    otp_text = (plain + "\n" + htm) if (plain.strip() or htm.strip()) else raw_str
    return {
        "id": m.get("id", ""),
        "_raw": raw_str,
        "from": sender,
        "otp": _safe_otp(otp_text),
        "raw_len": len(raw_str.encode("utf-8", "replace")),
        "subject": _mime_subject(msg.get("Subject")),
        "date": str(msg.get("Date") or m.get("date") or ""),
        "body": body,
    }


def _cf_exits(cfg):
    """构造 CF Worker 读信出口列表。

    2026-12-12 实测：cf_proxy 写 'socks5h://127.0.0.1:1099'、proxies 池里写
    'socks5://127.0.0.1:1099'，是同一个出口的两种写法。原实现按字符串去重，
    等于同一出口翻两遍（8 页 × 20s 超时 = 单次读信可挂 90s+），并发一上来
    整条住宅链被打爆，5911 线程池全堵死，Muse 取 OTP 12 次全超时。
    这里按 (scheme去掉h, host, port) 归一化去重。
    """
    raw = [cfg.get("cf_proxy")] + [x.get("url") for x in (cfg.get("proxies") or [])
                                   if isinstance(x, dict) and x.get("enabled", True)]

    def _key(p):
        m = __import__("re").match(r"^(socks5h?|socks4a?|https?)://([^:/]+):(\d+)", str(p))
        if not m:
            return str(p)
        return "%s://%s:%s" % ("socks5" if m.group(1).startswith("socks") else m.group(1),
                               m.group(2), m.group(3))

    seen, out = set(), []
    for p in raw:
        if not p:
            continue
        k = _key(p)
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out or [None]


# 2026-12-12：读信并发闸门。住宅链是单点，20 个 worker 同时翻页会把出口打死，
# 表现为所有人一起超时。全局只放 4 个读信请求在飞。
_INBOX_SEM = __import__("threading").Semaphore(4)


def _api_inbox_impl_raw(address: str):
    conn = _db()
    row = conn.execute(
        "SELECT username, created_at FROM addresses WHERE address=?", (address,)).fetchone()
    bind = conn.execute(
        "SELECT email FROM accounts WHERE username=?", (row[0],)).fetchone() if row else None
    # conn 由线程本地管理，无需 close
    if not row or not bind:
        raise HTTPException(404, f"地址不存在或未绑定账号: {address}")
    bind_email = bind[0]
    dom = bind_email.split("@")[-1].lower()
    cfg = load_config()
    meta = conn.execute("SELECT source, credential FROM bind_mailboxes WHERE email=?", (bind_email,)).fetchone()
    # 老数据按 accounts/attempts 与域名回退判断；新注册一律有 bind_mailboxes 记录。
    source = (meta[0] if meta else "") or ("cf" if dom in _CF_DOMAINS_HINT else "")
    credential = meta[1] if meta else ""
    if not source:
        ar = conn.execute("SELECT mail_source FROM attempts WHERE username=? ORDER BY updated_at DESC LIMIT 1", (row[0],)).fetchone()
        source = ar[0] if ar else ""
    if source in ("fmail", "tempmail"):
        raise HTTPException(410, f"绑定源 {source} 已下线（2026-09-27），仅存档不可收信")
    if not source:
        raise HTTPException(410, "绑定源未知/已下线，仅存档不可收信")
    mails = []
    if source == "cf":
        import requests
        # 2026-12-11 实测：读 CF Worker 直连完全不通，必须走住宅链；而住宅链会整体抖动
        # （ConnectionError/ReadTimeout/IncompleteRead）。把 cf_proxy 与 proxies 池合并成
        # 候选出口轮换，任一出口成功即返回，避免单点出口抖动导致整批 OTP 读不到。
        _exits = _cf_exits(cfg)
        d = None
        # 2026-12-11：共享母箱里别人的邮件会挤满第一页（limit 30 常常一封本地址的都没有），
        # 改为按 offset 翻页，直到本地址匹配够 15 封或翻到 2 小时以前的旧邮件为止。
        # 每个出口独立建 Session + 翻页；某出口中途抖动就换下一个出口重来，
        # 全部出口都失败时用最后一个异常抛出去（上层判定为"读不到"而非"空箱"）。
        import time as _t
        import datetime as _dt
        _now = _t.time()
        _last_exc = None
        for _exit in _exits:
            s = requests.Session()
            s.headers.update({"User-Agent": duck_pool.UA, "Content-Type": "application/json"})
            if _exit:
                s.proxies = {"http": _exit, "https": _exit}
            pages, _ok = [], False
            try:
                for _page in range(8):           # 最多 8 页 = 400 封
                    r = s.get(f"{cfg.get('cf_api_url')}/admin/mails",
                              params={"limit": 50, "offset": _page * 50, "address": bind_email},
                              headers={"x-admin-auth": str(cfg.get("cf_admin_token") or "")},
                              timeout=10)
                    if r.status_code != 200:
                        _inbox_log.warning("[inbox] cf worker 非 200 %s: %s via %s",
                                           bind_email, r.status_code, _exit)
                        break
                    try:
                        pd = r.json()
                    except Exception as je:
                        _inbox_log.warning("[inbox] cf worker 响应非法 JSON %s: %s", bind_email, je)
                        break
                    _ok = True                        # 至少拿到一页合法响应
                    res = (pd.get("results") or []) if isinstance(pd, dict) else []
                    if not res:
                        break
                    pages.append(res)
                    # 2026-12-12：address= 已在服务端精确过滤，第一页就够用。
                    # 原逻辑还要看 2 小时门槛继续翻页，白白多打 7 次请求 × 20s 超时。
                    _hit = 0
                    for m in res:
                        if str(m.get("address", "")).lower() == bind_email.lower():
                            _hit += 1
                    if _hit >= 15 or len(res) < 50:
                        break
                    _old = False
                    for m in res:
                        ca = str(m.get("created_at") or "")
                        try:
                            ts = _dt.datetime.strptime(ca[:19], "%Y-%m-%d %H:%M:%S").replace(
                                tzinfo=_dt.timezone.utc).timestamp()
                            if _now - ts > 7200:
                                _old = True
                                break
                        except Exception:
                            pass
                    if _old or len(res) < 50:
                        break
                if _ok:
                    d = {"pages": pages}
                    break                              # 该出口成功，不再换
            except Exception as e:
                _last_exc = e
                _inbox_log.warning("[inbox] 出口 %s 读信失败(%s)，换下一个出口",
                                   _exit, type(e).__name__)
            finally:
                s.close()
        if d is None and _last_exc is not None:
            raise _last_exc
        if d:
            _allres = []
            for _pg in (d.get("pages") or []):
                _allres.extend(_pg)
            for m in _allres:
                if str(m.get("address", "")) != bind_email:
                    continue
                try:
                    pm = _parse_cf_mail(m)
                except Exception as e:
                    _inbox_log.warning("解析 cf 邮件失败 %s: %s", m.get("id"), e)
                    continue
                # 2026-12-11 关键修复（多地址串号）：
                # 部分域是共享母箱——一个母箱承载几十上百个 @duck 地址，
                # /admin/mails?address=母箱 会把「发给所有 duck 地址」的邮件全返回。
                # 只按母箱过滤会让 A 地址读到 B 地址的 OTP（同一批码被多号抢）。
                # 这里用邮件头 To: 精确匹配当前欲读的子地址，不匹配就丢掉。
                pm["to"] = _cf_mail_to(pm.get("_raw") or "")
                if pm["to"] and address.lower() not in pm["to"].lower():
                    continue
                mails.append(pm)
            mails = mails[:15]  # 与 outlook top=15 对齐（多模型审查建议）
    elif source in ("outlook", "hotmail"):
        # 【修复 2026-10-10】不再调 outlook_wait_confirm_mail（等新确认信 OTP，18s 超时空）：
        # 改为 Graph 直列收件箱最近 15 封（subject/from/date/body/OTP）。
        orow = conn.execute("SELECT client_id, refresh_token FROM outlook_accounts WHERE email=?", (bind_email,)).fetchone()
        if orow:
            mails, detail = _outlook_graph_list(bind_email, orow[0], orow[1], top=15)
            if not mails and detail:
                _inbox_log.warning("[inbox] outlook 收件箱读取失败 %s: %s", bind_email, detail)
        else:
            raise HTTPException(410, f"Outlook 凭据缺失，无法读取收件箱: {bind_email}")
    elif source == "icloud":
        # iCloud 隐藏邮箱：relay_url 取件（credential 存 relay_url，API 不回显）
        if credential:
            try:
                otp = duck_pool.icloud_wait_confirm_mail(bind_email, credential, timeout=18)
                # 多模型审查 must-fix：补齐 subject/date/body 保持 mails[] 7 字段契约
                mails.append({"id": "", "from": "support@duck.com", "otp": otp, "raw_len": 0,
                              "subject": "(无主题)", "date": "", "body": ""})
            except Exception as e:
                duck_pool.logger.warning(f"[inbox] icloud 收信失败 {bind_email}: {e}")
        else:
            raise HTTPException(410, "iCloud relay 凭据缺失，无法恢复收件箱")
    else:
        raise HTTPException(400, f"未知绑定邮箱来源: {source}")
    return {"ok": True, "address": address, "bind_email": bind_email,
            "mails": mails}


def _api_inbox_impl(address: str):
    """带并发闸门 + 硬超时的读信入口。

    2026-12-12 实测：住宅链是单点，20 个 worker 同时翻页会把出口打死，所有人一起
    超时（Muse 取 OTP 12 次全挂）。这里全局只放 4 个读信在飞，并给整次读信设
    45s 硬上限——宁可这轮判 'unknown'（地址还回池，下轮再试），也不占着线程不放。
    """
    import threading as _th
    if not _INBOX_SEM.acquire(timeout=20):
        raise HTTPException(503, "读信排队超时，稍后重试")
    try:
        box = {}
        err = []

        def _run():
            try:
                box["v"] = _api_inbox_impl_raw(address)
            except BaseException as e:      # noqa: BLE001 —— 要原样带回上层分类
                err.append(e)

        t = _th.Thread(target=_run, daemon=True)
        t.start()
        t.join(45)
        if t.is_alive():
            raise HTTPException(504, "读信超时(45s)，上游中转箱无响应")
        if err:
            raise err[0]
        return box.get("v") or {"ok": True, "address": address, "mails": []}
    finally:
        _INBOX_SEM.release()


# ---------- Outlook 号池 API ----------

class OutlookImportReq(BaseModel):
    text: str = Field(..., description="每行一个 outlook 号：email----password----client_id----refresh_token")


@app.post("/api/outlook/import")
def api_outlook_import(req: OutlookImportReq):
    """导入 outlook 号池（4 段接码格式）。返回插入/更新/跳过数。"""
    lines = (req.text or "").splitlines()
    result = duck_pool.outlook_import_accounts(lines)
    return {"ok": True, **result,
            "stats": {"total": duck_pool.outlook_count(),
                      "available": duck_pool.outlook_count("available"),
                      "failed": duck_pool.outlook_count("failed"),
                      "done": duck_pool.outlook_count("done")}}


class BindMailboxDeleteReq(BaseModel):
    emails: list[str] = []


class BindMailboxClearReq(BaseModel):
    source: str = ""   # 2026-09-27 分类清空：cf/outlook/hotmail/icloud；空=全部


@app.post("/api/bind-mailboxes/delete")
def api_bind_mailboxes_delete(req: BindMailboxDeleteReq):
    """硬删除指定绑定邮箱行（含凭据），不可恢复。Outlook 号由独立页面管理。"""
    if not req.emails:
        return {"ok": True, "deleted": 0}
    conn = _db()
    deleted = 0
    try:
        for email in req.emails:
            cur = conn.execute(
                "DELETE FROM bind_mailboxes WHERE lower(email)=lower(?)", (email,))
            deleted += cur.rowcount
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    return {"ok": True, "deleted": deleted}


@app.post("/api/bind-mailboxes/clear")
def api_bind_mailboxes_clear(req: BindMailboxClearReq):
    """硬删除绑定邮箱（按来源或全部）；真删行与凭据，不可恢复。

    用户要求（2026-10-03）：清空 = 真删除，不是软禁用。
    source 为空=全部；可选 cf/outlook/hotmail/icloud（2026-09-27 分类清空）。
    """
    conn = _db()
    src = (req.source or "").strip().lower()
    # source 白名单校验（cf/outlook/hotmail/icloud/空），非法值 400
    if src and src not in SOURCE_KEYS:
        raise HTTPException(400, f"未知来源: {src}（仅 {'/'.join(SOURCE_KEYS)}/空）")
    try:
        deleted = 0
        if src:
            # 按来源硬删除：bind_mailboxes 按 source 过滤
            cur = conn.execute(
                "DELETE FROM bind_mailboxes WHERE lower(source)=lower(?)", (src,))
            deleted += cur.rowcount
            # Outlook/Hotmail 额外删 outlook_accounts 台账（按域区分：outlook 池=全集- hotmail 域）
            if src == "outlook":
                outlook_doms = sorted(set(duck_pool.OUTLOOK_ALL_DOMAINS) - set(duck_pool.HOTMAIL_DOMAINS))
                ph = ",".join("?" * len(outlook_doms))
                cur2 = conn.execute(
                    "DELETE FROM outlook_accounts WHERE substr(email, instr(email,'@')+1) IN (%s)"
                    % ph,
                    [*outlook_doms])
                deleted += cur2.rowcount
            elif src == "hotmail":
                ph = ",".join("?" * len(duck_pool.HOTMAIL_DOMAINS))
                cur2 = conn.execute(
                    "DELETE FROM outlook_accounts WHERE substr(email, instr(email,'@')+1) IN (%s)"
                    % ph,
                    [*sorted(duck_pool.HOTMAIL_DOMAINS)])
                deleted += cur2.rowcount
            elif src == "icloud":
                cur2 = conn.execute("DELETE FROM icloud_accounts")
                deleted += cur2.rowcount
        else:
            cur = conn.execute("DELETE FROM bind_mailboxes")
            deleted += cur.rowcount
            cur2 = conn.execute("DELETE FROM outlook_accounts")
            deleted += cur2.rowcount
            cur3 = conn.execute("DELETE FROM icloud_accounts")
            deleted += cur3.rowcount
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, str(e))
    return {"ok": True, "deleted": deleted}


@app.get("/api/bind-mailboxes")
def api_bind_mailboxes(limit: int = 50, offset: int = 0):
    """全部绑定主邮箱台账：Outlook/Hotmail/CF/iCloud，凭据绝不返回前端。"""
    limit = min(max(1, limit), 200); offset = max(0, offset)
    conn = _db()
    rows = conn.execute("""
        SELECT email, source, health_status, health_checked_at, health_reason,
               (SELECT count(*) FROM accounts a WHERE a.email=b.email) AS mothers
        FROM bind_mailboxes b
        UNION ALL
        SELECT o.email, 'outlook', COALESCE(o.health_status,''), o.health_checked_at,
               COALESCE(o.health_reason,''),
               (SELECT count(*) FROM accounts a WHERE a.email=o.email)
        FROM outlook_accounts o
        WHERE NOT EXISTS (SELECT 1 FROM bind_mailboxes b WHERE b.email=o.email)
        ORDER BY email ASC LIMIT ? OFFSET ?
    """, (limit, offset)).fetchall()
    total = conn.execute("SELECT count(*) FROM (SELECT email FROM bind_mailboxes UNION SELECT email FROM outlook_accounts)").fetchone()[0]
    return {"ok": True, "total": total, "items": [
        {"email": r[0], "source": r[1], "health_status": r[2] or "", "health_checked_at": r[3],
         "health_reason": r[4] or "", "mothers": r[5]} for r in rows]}


@app.get("/api/outlook/accounts")
def api_outlook_accounts(limit: int = 50, offset: int = 0):
    """outlook 号池列表 + 统计。"""
    items = duck_pool.outlook_list(limit=limit, offset=offset)
    return {"ok": True, "items": items, "total": duck_pool.outlook_count(),
            "stats": {"available": duck_pool.outlook_count("available"),
                      "in_use": duck_pool.outlook_count("in_use"),
                      "failed": duck_pool.outlook_count("failed"),
                      "done": duck_pool.outlook_count("done")}}


@app.delete("/api/outlook/accounts/{email}")
def api_outlook_delete(email: str):
    ok = duck_pool.outlook_delete(email)
    if not ok:
        raise HTTPException(404, "not found")
    return {"ok": True}


@app.post("/api/outlook/reset_failed")
def api_outlook_reset_failed():
    n = duck_pool.outlook_reset_failed()
    return {"ok": True, "reset": n}


class OutlookCheckReq(BaseModel):
    emails: list[str] = []


@app.post("/api/outlook/check")
def api_outlook_check(req: OutlookCheckReq):
    """主号邮箱测活：只校验 refresh_token 能否换取 Graph access token。"""
    return {"ok": True, "results": duck_pool.outlook_check_tokens(req.emails)}


class OutlookCascadeDeleteReq(BaseModel):
    emails: list[str] = []


@app.post("/api/outlook/delete_cascade")
def api_outlook_delete_cascade(req: OutlookCascadeDeleteReq):
    """清理已明确 Token 失效的主号及关联母号、子号、注册残留。"""
    try:
        return {"ok": True, **duck_pool.outlook_delete_cascade(req.emails)}
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------- Hotmail 号池 API（2026-09-27 新增，替代 fmail/Temp-Mail） ----------

class HotmailImportReq(BaseModel):
    text: str = Field(..., description="每行一个 hotmail 号：email----password----client_id----refresh_token")


@app.post("/api/hotmail/import")
def api_hotmail_import(req: HotmailImportReq):
    r = duck_pool.hotmail_import_accounts(req.text.splitlines())
    return {"ok": True, **r}


@app.get("/api/hotmail/accounts")
def api_hotmail_accounts(limit: int = 50, offset: int = 0):
    items = duck_pool.hotmail_list(limit=limit, offset=offset)
    return {"ok": True, "items": items, "total": duck_pool.hotmail_count(),
            "stats": {"available": duck_pool.hotmail_count("available"),
                      "in_use": duck_pool.hotmail_count("in_use"),
                      "failed": duck_pool.hotmail_count("failed"),
                      "done": duck_pool.hotmail_count("done")}}


@app.delete("/api/hotmail/accounts/{email}")
def api_hotmail_delete(email: str):
    ok = duck_pool.hotmail_delete(email)
    if not ok:
        raise HTTPException(404, "not found")
    return {"ok": True}


@app.post("/api/hotmail/reset_failed")
def api_hotmail_reset_failed():
    n = duck_pool.hotmail_reset_failed()
    return {"ok": True, "reset": n}


@app.post("/api/hotmail/check")
def api_hotmail_check(req: OutlookCheckReq):
    """hotmail 主号测活：验证 refresh_token 能否换取 Graph access token。"""
    return {"ok": True, "results": duck_pool.hotmail_check_tokens(req.emails)}


# ---------- iCloud 隐藏邮箱 API（2026-09-27 新增，替代 fmail/Temp-Mail） ----------

class IcloudImportReq(BaseModel):
    text: str = Field(..., description="每行一个 iCloud 隐藏邮箱：alias@icloud.com----relay_url（relay_url 敏感不回显）")


@app.post("/api/icloud/import")
def api_icloud_import(req: IcloudImportReq):
    r = duck_pool.icloud_import_accounts(req.text.splitlines())
    return {"ok": True, **r}


@app.get("/api/icloud/accounts")
def api_icloud_accounts(limit: int = 50, offset: int = 0):
    items = duck_pool.icloud_list(limit=limit, offset=offset)
    return {"ok": True, "items": items, "total": duck_pool.icloud_count(),
            "stats": {"available": duck_pool.icloud_count("available"),
                      "in_use": duck_pool.icloud_count("in_use"),
                      "failed": duck_pool.icloud_count("failed"),
                      "done": duck_pool.icloud_count("done")}}


@app.delete("/api/icloud/accounts/{email}")
def api_icloud_delete(email: str):
    ok = duck_pool.icloud_delete(email)
    if not ok:
        raise HTTPException(404, "not found")
    return {"ok": True}


@app.post("/api/icloud/reset_failed")
def api_icloud_reset_failed():
    # iCloud 失败多是 relay 失效，重置回 available 由预检把关
    conn = _db()
    cur = conn.execute(
        "UPDATE icloud_accounts SET status='available', fail_reason=NULL "
        "WHERE status='failed'")
    conn.commit()
    return {"ok": True, "reset": cur.rowcount}


@app.post("/api/icloud/check")
def api_icloud_check(req: OutlookCheckReq):
    """iCloud 预检：逐个 relay 可访问性（不泄露 relay_url）。"""
    return {"ok": True, "results": duck_pool.icloud_check_tokens(req.emails)}


# ---------- Outlook +别名分裂母号 ----------

class PlusSplitReq(BaseModel):
    count: int = Field(0, ge=0, description="分裂多少个 done 基底号（0=全部未分裂的）")
    workers: int = Field(5, ge=1, le=10, description="并发线程数（1-10）")
    proxy: str = Field("socks5h://127.0.0.1:1081", description="动态出口代理")


def _plus_split_worker(task: Task, count: int, workers: int, proxy: str):
    """对 done 基底号批量 +tag 分裂母号（复用 plus_register_batch 逻辑）。"""
    import random as _random
    import string as _string
    from concurrent.futures import ThreadPoolExecutor, as_completed

    # 出口代理每连接换 IP；前端可选 1-10，默认 5。
    plus_concurrency = min(max(int(workers), 1), 10)
    conn = _db()
    # Each base is atomically leased below to prevent cross-process reuse.
    done_bases = [r[0] for r in conn.execute(
        "SELECT email FROM outlook_accounts WHERE status='done' AND email NOT LIKE '%+%'").fetchall()]
    # 今天已裂过的基底（DDG 每基底每日限 1 个注册，明天自动恢复可裂）
    # 2026-09-16 改：由「从未分裂过」改为「今天未裂过」，已分裂基底次日可再裂
    used = {r[0].split('+')[0] + '@' + r[0].split('@')[1] for r in conn.execute(
        "SELECT email FROM accounts WHERE email LIKE '%+%' AND email LIKE '%@outlook.com' "
        "AND date(created_at) = date('now','localtime')").fetchall()}
    bases = [e for e in done_bases if e not in used]
    _random.shuffle(bases)
    if count and count > 0:
        bases = bases[:count]
    leases = [(base, duck_pool.acquire_lease("plus_split", base, f"webui:{task.id}", ttl=1800))
              for base in bases]
    leases = [(base, lease_id) for base, lease_id in leases if lease_id]
    conn.commit()
    bases = [base for base, _ in leases]
    task.total = len(bases)
    task.add_log(f"开始 +tag 分裂 {len(bases)} 个 done 基底号（{plus_concurrency} 线程，proxy={proxy}）")
    if not bases:
        task.add_log("[!] 没有可分裂的 done 基底号（都已分裂过或池空）")
        if task.status != "cancelled":
            task.status = "done"
            _task_db_write(task, time.time())
        return

    def _do_one(base: str, idx: int) -> None:
        """单基底 +tag 分裂（并发 worker）。"""
        tag = "".join(_random.choices(_string.ascii_lowercase + _string.digits, k=6))
        t0 = time.time()
        try:
            ok, detail = _plus_split_one(base, tag, proxy)
            dt = time.time() - t0
            if ok:
                task.add_log(f"✅ [{idx}/{len(bases)}] {base} +{tag} 成功 ({dt:.0f}s): {detail}")
                task.bump(ok=1, done=1)
            else:
                task.add_log(f"[!] [{idx}/{len(bases)}] {base} +{tag} 失败 ({dt:.0f}s): {detail}")
                task.bump(fail=1, done=1)
        except Exception as e:
            task.add_log(f"[!] [{idx}/{len(bases)}] {base} 异常: {type(e).__name__}: {str(e)[:120]}")
            task.bump(fail=1, done=1)

    _idx = 0
    _idx_lock = threading.Lock()

    def _next_idx() -> int:
        nonlocal _idx
        with _idx_lock:
            _idx += 1
            return _idx

    def _worker(base: str) -> None:
        if task.stop_event.is_set():
            return
        _do_one(base, _next_idx())

    with ThreadPoolExecutor(max_workers=plus_concurrency) as pool:
        futs = [pool.submit(_worker, base) for base in bases]
        for fut in as_completed(futs):
            if task.stop_event.is_set():
                # 停止后剩余任务不再启动新注册，但已提交的跑完为止
                break
            try:
                fut.result()
            except Exception:
                pass
        if task.stop_event.is_set():
            task.add_log("[停止] 已停止，剩余任务跳过")
    if task.status != "cancelled":
        task.status = "done"
    task.add_log(f"完成: 成功 {task.ok} / 失败 {task.fail} / 总数 {len(bases)}")


def _plus_split_one(base: str, tag: str, proxy: str):
    """单个基底号 +tag 分裂（内联，复用 duck_pool 注册链路 + plus_register_batch 收信）。"""
    import sys as _sys
    _sys.path.insert(0, ROOT)
    import plus_register_batch as prb
    return prb.register_one_plus(base, tag, proxy)


@app.get("/api/outlook/plus_stats")
def api_outlook_plus_stats():
    """+tag 分裂实时计数：今天可分裂 = done 基底 - 今天已裂过的（DDG 每基底每日限 1 个注册）。"""
    conn = _db()
    done_bases = [r[0] for r in conn.execute(
        "SELECT email FROM outlook_accounts WHERE status='done' AND email NOT LIKE '%+%'").fetchall()]
    # 今天已裂过的基底（accounts 表 + 别名，created_at 为本地时间；DDG 每日限 1 个/基底）
    used_today = {r[0].split('+')[0] + '@' + r[0].split('@')[1] for r in conn.execute(
        "SELECT email FROM accounts WHERE email LIKE '%+%' AND email LIKE '%@outlook.com' "
        "AND date(created_at) = date('now','localtime')").fetchall()}
    avail = [e for e in done_bases if e not in used_today]
    return {"ok": True, "done_total": len(done_bases),
            "split_done": len(used_today), "split_available": len(avail)}


@app.post("/api/outlook/plus_split")
def api_outlook_plus_split(req: PlusSplitReq):
    """一键 +tag 分裂母号：对 done 基底号批量生成 +别名 母号。"""
    # single-flight 拒重：多个分裂任务会并发消耗同一批 done 基底的每日配额
    with TASKS_LOCK:
        running = [t for t in TASKS.values() if t.kind == "plus_split" and t.status == "running"]
    if running:
        raise HTTPException(409, f"已有 +tag 分裂任务在跑（task={running[0].id}），请等它完成或先停止")
    task = Task("plus_split", "Outlook +tag 分裂母号", 0)
    _start_task(task, _plus_split_worker, req.count, req.workers, req.proxy or "socks5h://127.0.0.1:1081")
    return {"ok": True, "task_id": task.id, "total": task.total}


class AliasGenReq(BaseModel):
    count: int = Field(10, ge=1, le=100, description="生成的别名个数（1-100）")
    workers: int = Field(2, ge=1, le=3)   # 并发（微软创建别名有风控，建议 1-3）
    proxy: str = "socks5h://127.0.0.1:1081"
    base_email: str = ""   # 指定基底（留空 = 自动选 done + 有密码 + 未满别名上限的）


def _alias_gen_worker(task: Task, count: int, workers: int, proxy: str, base_email: str):
    """批量生成微软正式别名（存 outlook_aliases 表，供注册 DDG 使用，绕过 +tag 溯源限流）。"""
    import random as _random
    from concurrent.futures import ThreadPoolExecutor, as_completed

    workers = min(max(int(workers), 1), 3)
    conn = _db()
    if base_email:
        bases = [r[0] for r in conn.execute(
            "SELECT email FROM outlook_accounts WHERE email=?", (base_email,)).fetchall()]
    else:
        # done 基底 + 有真实密码 + 未满 10 个别名上限；排除已用完的
        # 排除已绑定「旧恢复邮箱(已风控)」或已知密码失效的账号，避免卡验证码
        bases = [r[0] for r in conn.execute(f"""
            SELECT o.email FROM outlook_accounts o
            WHERE o.status='done' AND o.email NOT LIKE '%+%'
              AND length(COALESCE(o.password,'')) > 1 AND o.password != 'x'
              -- 只选无成功别名的账号（用户规则：生成过的标注跳过；
              -- 实测已 used 账号再建第2个别名 AddAssocId 提交被微软拒绝）
              AND (SELECT COUNT(*) FROM outlook_aliases a WHERE a.base_email=o.email
                   AND a.status IN ('used','ready','pending','in_use')) = 0
              AND o.email NOT IN ({_excl_ph})
            ORDER BY (SELECT COUNT(*) FROM outlook_aliases a WHERE a.base_email=o.email) ASC
        """).fetchall()]
    conn.close()
    if count and count > 0:
        bases = bases[:count]
    _random.shuffle(bases)
    task.total = len(bases)
    task.add_log(f"开始生成微软别名 {len(bases)} 个（{workers} 线程，proxy={proxy}）")
    if not bases:
        task.add_log("[!] 没有可用的 done 基底号（需要 done + 有真实密码 + 别名未满10）")
        if task.status != "cancelled":
            task.status = "done"
            _task_db_write(task, time.time())
        return

    # 单飞锁：微软同一账号不能并发创建别名；不同账号可并行（但共用恢复邮箱读码，加全局锁更稳）
    # create_alias 统一走模块级 _ALIAS_CREATE_LOCK（见 _do_one 内），进程内全局串行；
    # 旧实现在此函数体内 new Lock()，是任务级局部锁，两个任务互不互斥，已废弃。

    def _do_one(base: str, idx: int) -> None:
        t0 = time.time()
        try:
            import sys as _sys
            _sys.path.insert(0, os.path.abspath(os.path.join(ROOT, "..", "ms_alias_manager")))
            from ms_autobot import create_alias, gen_alias_prefix
            conn = _db()
            row = conn.execute("SELECT password FROM outlook_accounts WHERE email=?", (base,)).fetchone()
            conn.close()
            if not row or not row[0] or row[0] == "x":
                task.add_log(f"[!] [{idx}/{len(bases)}] {base} 无密码，跳过")
                task.bump(fail=1, done=1)
                return
            lease_id = duck_pool.acquire_lease("alias_create", base, f"webui:{task.id}:{idx}", ttl=900)
            if not lease_id:
                task.add_log(f"[!] [{idx}/{len(bases)}] {base} 创建租约被其他进程占用，跳过")
                task.bump(fail=1, done=1)
                return
            reserved_alias = ""
            try:
                prefix = gen_alias_prefix(base)
                reserved, detail = _reserve_alias_pending(base, prefix)
                if not reserved:
                    task.add_log(f"[!] [{idx}/{len(bases)}] {base} 跳过: {detail}")
                    task.bump(fail=1, done=1)
                    return
                reserved_alias = detail
                ok, alias, msg = create_alias(base, row[0], prefix=prefix)
                dt = time.time() - t0
                if ok and alias == reserved_alias:
                    _set_alias_creation_state(base, reserved_alias, "ready")
                    task.add_log(f"✅ [{idx}/{len(bases)}] {base} -> {alias} ({dt:.0f}s)")
                    task.bump(ok=1, done=1)
                else:
                    _set_alias_creation_state(base, reserved_alias, "failed")
                    task.add_log(f"[!] [{idx}/{len(bases)}] {base} 失败 ({dt:.0f}s): {msg[:100]}")
                    task.bump(fail=1, done=1)
            finally:
                duck_pool.release_lease(lease_id)
        except Exception as e:
            task.add_log(f"[!] [{idx}/{len(bases)}] {base} 异常: {type(e).__name__}: {str(e)[:100]}")
            task.bump(fail=1, done=1)

    _idx = 0
    _idx_lock = threading.Lock()

    def _next_idx() -> int:
        nonlocal _idx
        with _idx_lock:
            _idx += 1
            return _idx

    def _worker(base: str) -> None:
        if task.stop_event.is_set():
            return
        _do_one(base, _next_idx())

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_worker, base) for base in bases]
        for fut in as_completed(futs):
            if task.stop_event.is_set():
                task.add_log("[!] 任务已停止")
                break
            fut.result()
    if task.status != "cancelled":
        task.status = "done"
    task.add_log("== 别名生成完成 ==")


@app.post("/api/outlook/alias_gen")
def api_outlook_alias_gen(req: AliasGenReq):
    """生成微软正式别名（存 outlook_aliases，供 DDG 注册绕过 +tag 溯源限流）。"""
    # single-flight 拒重（检查+创建+登记同一临界区，防 TOCTOU）
    with TASKS_LOCK:
        running = [t for t in TASKS.values()
                   if t.kind == "alias_gen" and t.status == "running"]
        if running:
            raise HTTPException(409, f"已有别名生成任务在跑（task={running[0].id}），请等它完成或先停止")
        task = Task("alias_gen", "Outlook 生成正式别名", 0)
    _start_task(task, _alias_gen_worker, req.count, req.workers, req.proxy or "socks5h://127.0.0.1:1081", req.base_email or "")
    return {"ok": True, "task_id": task.id, "total": task.total}


class AliasRegisterReq(BaseModel):
    count: int = Field(1, ge=1, le=50, description="本次认领并注册的 ready 别名个数")
    workers: int = Field(1, ge=1, le=3, description="并发线程数（1-3，建议 1）")
    proxy: str = Field("socks5h://127.0.0.1:1081", description="动态出口代理")


def _get_plus_register_batch():
    """惰性加载 plus_register_batch（不能在模块顶层 import：它 import 时会初始化
    日志文件；且作为消费端仅任务运行时需要，避免 webui 启动期无谓依赖）。"""
    global _PRB_MOD
    try:
        return _PRB_MOD
    except NameError:
        pass
    import importlib
    _PRB_MOD = importlib.import_module("plus_register_batch")
    return _PRB_MOD


def _alias_register_one(alias_id: int, base_email: str, alias_email: str, proxy: str) -> tuple:
    """原子认领单个别名 → register_one_alias 注册 DDG → 成功置 used / 失败回滚 ready。

    认领用 BEGIN IMMEDIATE 事务内 UPDATE ... WHERE status='ready'（受影响行数=1 才算抢到），
    防止两个 worker 认领同一条 ready 别名。返回 (alias_email, ok, detail)。
    """
    # 原子认领：仅当仍是 ready 才置 in_use（第一个 UPDATE 抢到，第二个影响 0 行）
    conn = sqlite3.connect(duck_pool.DB_PATH, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE outlook_aliases SET status='in_use' WHERE id=? AND status='ready'",
            (alias_id,))
        if cur.rowcount != 1:
            conn.rollback()
            return alias_email, False, "认领失败（已被其他任务认领）"
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return alias_email, False, f"认领异常: {type(e).__name__}: {str(e)[:100]}"
    finally:
        conn.close()

    try:
        ok, detail = _get_plus_register_batch().register_one_alias(
            base_email, proxy, alias_email=alias_email, wait_s=300)
    except Exception as e:
        ok, detail = False, f"register_one_alias 异常: {type(e).__name__}: {str(e)[:150]}"

    # 收尾置状态：成功 → used（register_one_alias 内部也会标记一次，此处兜底）；
    # 失败 → 回滚 ready 供下次重试。UPDATE ... WHERE status='in_use' 保持认领者语义。
    # account_saved_alias_mark_pending：账号已入库但别名 used 标记失败的中间态 → 视为成功，
    # 别名必须保持 used（若回滚 ready，同一别名会被再次认领注册，造成重复绑定冲突）。
    conn = sqlite3.connect(duck_pool.DB_PATH, timeout=30)
    try:
        is_pending = (not ok) and str(detail).startswith("account_saved_alias_mark_pending")
        new_status = "used" if (ok or is_pending) else "ready"
        conn.execute("UPDATE outlook_aliases SET status=? WHERE id=? AND status='in_use'",
                     (new_status, alias_id))
        conn.commit()
        if is_pending:
            ok = True
            detail = f"注册成功但别名 used 标记失败（已幂等保留 used，勿重复注册）: {str(detail)[:80]}"
    except Exception:
        pass
    finally:
        conn.close()
    return alias_email, ok, detail


def _alias_register_worker(task: Task, count: int, workers: int, proxy: str):
    """消费 ready 别名：批量注册 DDG 母号（别名注册消费端，补 ready→used 闭环）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    workers = min(max(int(workers), 1), 3)
    conn = _db()
    rows = conn.execute(
        "SELECT id, base_email, alias_email FROM outlook_aliases "
        "WHERE status='ready' ORDER BY id LIMIT ?", (count,)).fetchall()
    conn.close()
    if not rows:
        task.add_log("[!] 没有可用的 ready 别名（先跑「生成正式别名」或同步 8897 别名）")
        if task.status != "cancelled":
            task.status = "done"
            _task_db_write(task, time.time())
        return
    task.total = len(rows)
    task.add_log(f"开始用 {len(rows)} 个 ready 别名注册 DDG 母号（{workers} 线程，proxy={proxy}）")

    def _do_one(row):
        alias_id, base_email, alias_email = row
        t0 = time.time()
        if task.stop_event.is_set():
            return
        a_email, ok, detail = _alias_register_one(alias_id, base_email, alias_email, proxy)
        dt = time.time() - t0
        if ok:
            task.add_log(f"✅ [{a_email}] {base_email} 成功 ({dt:.0f}s): {detail}")
            task.bump(ok=1, done=1)
        else:
            task.add_log(f"[!] [{a_email}] {base_email} 失败 ({dt:.0f}s): {detail}")
            task.bump(fail=1, done=1)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_do_one, r) for r in rows]
        for fut in as_completed(futs):
            # 2026-10-09（组2 qd-5）：单线程异常不中断 as_completed，保证剩余状态更新
            try:
                fut.result()
            except Exception as e:
                task.add_log(f"[!] 别名注册线程异常: {type(e).__name__}: {str(e)[:150]}")
    if task.status != "cancelled":
        task.status = "done"
    ok_n, fail_n, _ = task.snapshot()
    task.add_log(f"📊 完成: 成功 {ok_n} / 失败 {fail_n} / 总数 {task.total}")


@app.post("/api/outlook/alias_register")
def api_outlook_alias_register(req: AliasRegisterReq):
    """消费 ready 别名注册 DDG 母号：原子认领 → register_one_alias → 成功 used / 失败回滚。"""
    # single-flight 拒重：注册流程含 create_alias 兜底（同进程串行锁）+ 收信读码，并发任务必互抢
    with TASKS_LOCK:
        running = [t for t in TASKS.values()
                   if t.kind == "alias_register" and t.status == "running"]
        if running:
            raise HTTPException(409, f"已有别名注册任务在跑（task={running[0].id}），请等它完成或先停止")
        task = Task("alias_register", "Outlook 别名注册 DDG 母号", 0)
        TASKS[task.id] = task
    _start_task(task, _alias_register_worker, req.count, req.workers, req.proxy or "socks5h://127.0.0.1:1081")
    return {"ok": True, "task_id": task.id, "total": task.total}


@app.get("/api/outlook/alias_stats")
def api_outlook_alias_stats():
    """可生成正式别名的基底统计：done + 有真实密码 + 未满10别名上限（排除已知卡号）。"""
    import datetime as _dt
    conn = _db()
    # 「所有合格基底」= done + 有密码 + 排除已知卡号（含累计满10，供 full_limit/week_remain 统计）
    all_bases = [r[0] for r in conn.execute(f"""
        SELECT o.email FROM outlook_accounts o
        WHERE o.status='done' AND o.email NOT LIKE '%+%'
          AND length(COALESCE(o.password,'')) > 1 AND o.password != 'x'
          AND o.email NOT IN ({_excl_ph})
    """).fetchall()]
    # 「当前可创建」= 未满10（与 _alias_gen_worker 自动筛选一致，用于 gen_available）
    create_bases = [b for b in all_bases if conn.execute(
        "SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? AND status IN ('used','ready')",
        (b,)).fetchone()[0] < 10]
    # 已有别名总数（只算成功 used/ready；failed/pending 不占额度）
    total_aliases = conn.execute(
        "SELECT COUNT(*) FROM outlook_aliases WHERE status IN ('used','ready')").fetchone()[0]
    ready_aliases = conn.execute("SELECT COUNT(*) FROM outlook_aliases WHERE status='ready'").fetchone()[0]
    used_aliases = conn.execute("SELECT COUNT(*) FROM outlook_aliases WHERE status='used'").fetchone()[0]
    # 每基底已建别名分布（前5）
    dist = conn.execute("""
        SELECT COALESCE((SELECT COUNT(*) FROM outlook_aliases a WHERE a.base_email=o.email AND a.status IN ('used','ready')),0) cnt, COUNT(*)
        FROM outlook_accounts o
        WHERE o.status='done' AND o.email NOT LIKE '%+%'
          AND length(COALESCE(o.password,'')) > 1 AND o.password != 'x'
        GROUP BY cnt ORDER BY cnt
    """).fetchall()
    # ── 周期维度：每周每账号 2 个（7 天滚动），累计 10 个封顶 ──
    week_ago = (_dt.datetime.now() - _dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    week_built = 0          # 本周已建（含满10账号）
    week_frozen = 0         # 本周已建满 2 的基底数（冻结，7 天后重置）
    full_limit = 0          # 累计满 10 不可建
    week_remain = 0         # 本周还可建（= 未满10基底 × 2 − 本周已建，截断到 0）
    for b in all_bases:
        n_all = conn.execute(
            "SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? AND status IN ('used','ready')",
            (b,)).fetchone()[0]
        n_week = conn.execute(
            "SELECT COUNT(*) FROM outlook_aliases WHERE base_email=? AND status IN ('used','ready') AND created_at >= ?",
            (b, week_ago)).fetchone()[0]
        week_built += n_week
        if n_week >= 2:
            week_frozen += 1
        if n_all >= 10:
            full_limit += 1
            continue          # 满10不可再建，不占 week_remain
        week_remain += max(0, 2 - min(n_week, 2))
    conn.close()
    return {"ok": True,
            "gen_available": len(create_bases),   # 当前还能生成别名的基底数（基数）
            "alias_total": total_aliases,
            "alias_ready": ready_aliases,
            "alias_used": used_aliases,
            "max_per_account": 10,                # 每账号累计上限
            "weekly_per_account": 2,              # 每账号每周(7天滚动)上限
            "week_built": week_built,             # 本周已建
            "week_remain": week_remain,           # 本周还可建
            "week_frozen": week_frozen,           # 本周已冻结(满2)的基底数
            "full_limit": full_limit,             # 累计满10不可建的基底数
            "cap_total": len(all_bases) * 10,     # 共计可建（全部合格基数×上限）
            "dist": [{"aliases": r[0], "accounts": r[1]} for r in dist]}


@app.get("/api/outlook/aliases")
def api_outlook_aliases(limit: int = 100, base: str = ""):
    """已生成的正式别名列表。"""
    limit = max(1, min(200, limit))   # 2026-10-09（组2 qd-5）：负数/超大 limit 钳制
    conn = _db()
    if base:
        rows = conn.execute("SELECT id, base_email, alias_email, status, created_at FROM outlook_aliases WHERE base_email=? ORDER BY id DESC LIMIT ?",
                            (base, limit)).fetchall()
    else:
        rows = conn.execute("SELECT id, base_email, alias_email, status, created_at FROM outlook_aliases ORDER BY id DESC LIMIT ?",
                            (limit,)).fetchall()
    items = [{"id": r[0], "base_email": r[1], "alias_email": r[2],
              "status": r[3], "created_at": r[4]} for r in rows]
    return {"ok": True, "items": items}


class AliasDeleteReq(BaseModel):
    ids: list[int] = Field(default_factory=list, description="别名 id 列表")
    emails: list[str] = Field(default_factory=list, description="别名邮箱列表（与 ids 二选一）")


@app.post("/api/outlook/aliases/delete")
def api_outlook_aliases_delete(req: AliasDeleteReq):
    """硬删除已生成的正式别名行（不可恢复）；仅删本地台账，微软账号中的别名不受影响。"""
    if not req.ids and not req.emails:
        return {"ok": True, "deleted": 0}
    conn = _db()
    deleted = 0
    try:
        if req.ids:
            # 2026-10-09（组2 qd-5）：分块删除，防 ids 超 SQLite 变量上限
            for i in range(0, len(req.ids), 500):
                chunk = req.ids[i:i + 500]
                ph = ",".join("?" * len(chunk))
                cur = conn.execute(f"DELETE FROM outlook_aliases WHERE id IN ({ph})", chunk)
                deleted += cur.rowcount
        if req.emails:
            for em in req.emails:
                cur = conn.execute(
                    "DELETE FROM outlook_aliases WHERE lower(alias_email)=lower(?)", (em,))
                deleted += cur.rowcount
        conn.commit()
    except Exception as e:
        conn.rollback()
        duck_pool.logger.warning(f"[alias_delete] 失败: {type(e).__name__}: {str(e)[:150]}")
        raise HTTPException(500, "删除失败，请稍后重试")
    return {"ok": True, "deleted": deleted}


# 2026-10-06（3 模型交叉）：补查全局 single-flight + 5s 冷却——448 并发补查收敛为 ≤1 轮，
# 防 SQLite 锁风暴 + uvicorn 线程池饱和（今日 14:08 事故：448×3=1344 并发 DDG GET + WAL 写拥塞）
_RECHECK_LOCK = threading.Lock()
_RECHECK_LAST_AT = 0.0
_RECHECK_COOLDOWN = 5.0


@app.get("/api/extract")
def api_extract(count: int = Query(1, ge=1, le=200), token: str = ""):
    # 2026-10-08（v3 复审修复）：_RECHECK_LAST_AT 在函数内赋值需 global，
    # 否则首次执行 UnboundLocalError → 补查路径必崩 500
    global _RECHECK_LAST_AT
    global _RECHECK_COOLDOWN
    """提号 API：返回 count 个未提取的 @duck.com 地址，并标记为已提取。

    给 GPT Outlook Register 面板或第三方用。已提取的地址不会重复返回。
    token 校验防别人乱提。
    底层使用事务 + 条件更新保证不超卖（并发安全）。
    2026-10-05（逆向报告 9.1）：优先提 DDG 侧确认 active 且检查未过期的地址
    （fail-closed）；缓存不足时在锁外低并发补一轮健康检查再提，避免实时全量 GET
    造成 DDG 风控流量。
    2026-10-06（3 模型交叉）：raw 池空立即快速失败（不补查）；补查全局去抖 5s。
    """
    cfg = load_config()
    # 2026-10-09（组2 qd-5）：常数时间比较 + 未配置 token 时 fail-closed（防空串直放行）
    exp = cfg.get("extract_token") or ""
    if not exp or not secrets.compare_digest(token, exp):
        raise HTTPException(401, "token 无效")
    if _unused_count() == 0:
        # 池空快速失败：不发起补查，防 448 并发各自补查拖垮 5911
        return {"ok": True, "extracted": [], "count": 0, "batch": time.strftime("%Y%m%d%H%M%S"),
                "remaining": 0, "reason": "pool_empty"}
    with EXTRACT_LOCK:   # 限流：避免瞬时大量并发压垮 DB
        extracted = db_extract_addresses(count, used_for_prefix="extracted",
                                         require_healthy=True)
    missing = count - len(extracted)
    if missing > 0:
        # 锁外补健康检查（single-flight：全局 5s 内只放行一轮，其余跳过补查直接二次提取）
        _recheck_ok = False
        with _RECHECK_LOCK:
            _now = time.time()
            if _now - _RECHECK_LAST_AT >= _RECHECK_COOLDOWN:
                _RECHECK_LAST_AT = _now
                _recheck_ok = True
        if _recheck_ok:
            try:
                duck_pool.db_health_check_once(
                    limit=min(missing + 2, 6), max_workers=3, ttl=43200,
                    proxy=str(cfg.get("cf_proxy") or ""), timeout=8)
            except Exception as e:
                # 2026-10-09（组2 qd-5）：补查失败不再静默吞，留日志便于排障
                duck_pool.logger.warning(f"[extract] 补查健康检查失败: {type(e).__name__}: {str(e)[:120]}")
        with EXTRACT_LOCK:
            more = db_extract_addresses(count - len(extracted),
                                        used_for_prefix="extracted",
                                        require_healthy=True)
            extracted += more
    items = [{"address": r[0], "username": r[1]} for r in extracted]
    batch = time.strftime("%Y%m%d%H%M%S")
    rem = _unused_count()
    return {"ok": True, "extracted": items, "count": len(items), "batch": batch,
            "remaining": rem}


@app.post("/api/muse/release")
def api_muse_release(payload: dict):
    """把校验后"没用上"的地址还回池子（读不到/环境抖动时用，绝不能当坏地址烧掉）。

    body: {"addresses": [...], "permanent": false}
    permanent=false → used_for 清空，重新参与提取（extracted:* 才可释放）；
    permanent=true  → 标记 extract_bad:*，永久不再提取（确认坏母箱/收件箱脏）。
    背景：extract 会先把地址标成 extracted 再交付，若下游因"读不到信"放弃，
    地址就永久丢了 —— 地址池 2026-11-03 被烧空的正是这条路径。
    """
    cfg = load_config()
    exp = cfg.get("extract_token") or ""
    if not exp or not secrets.compare_digest(str(payload.get("token") or ""), exp):
        raise HTTPException(401, "token 无效")
    addrs = [a.strip() for a in (payload.get("addresses") or []) if a and a.strip()][:500]
    permanent = bool(payload.get("permanent"))
    released = excluded = 0
    for a in addrs:
        try:
            if permanent:
                ok = duck_pool.db_mark_used_ex(a, "extract_bad:%s" % time.strftime("%Y%m%d"))
                excluded += 1 if ok == "ok" else 0
            else:
                released += 1 if duck_pool.db_release_address(a) else 0
        except Exception as e:
            duck_pool.logger.warning(f"[muse/release] {a}: {type(e).__name__}: {e}")
    return {"ok": True, "released": released, "excluded": excluded,
            "total": len(addrs), "permanent": permanent}


@app.get("/api/extract/link")
def api_extract_link(count: int = Query(1, ge=1, le=200)):
    """生成提号链接（后端拼真实 extract_token，前端不接触密钥——修复掩码后复制链接 401 回归）。"""
    cfg = load_config()
    token = cfg.get("extract_token", "")
    link = f"/api/extract?count={count}&token={quote(token)}"
    return {"ok": True, "link": link}


@app.post("/api/muse/fail")
def api_muse_fail(payload: dict):
    """上报地址失败（wait-otp 超时/已存在 Muse 账号），让提取环节不再反复抢它。

    body: {"addresses": [...], "reason": "...", "hard": false, "cooldown": 3600}
    2026-12-12 主人指令（ddg 设计有问题就改）：原来失败只是释放回池，下一轮又被
    ORDER BY created_at 抢到 —— 多 worker 反复撞同一个收不到信的别名。现在：
      - hard=false：记一次失败 + 冷却（默认 1h），失败 3 次后提取 SQL 永久跳过；
      - hard=true：终态（该邮箱已有 Muse 账号），直接锁死 muse_exists，终身不再提取。
    """
    cfg = load_config()
    exp = cfg.get("extract_token") or ""
    if not exp or not secrets.compare_digest(str(payload.get("token") or ""), exp):
        raise HTTPException(401, "token 无效")
    addrs = payload.get("addresses") or []
    if isinstance(addrs, str):
        addrs = [addrs]
    addrs = [a.strip() for a in addrs if a and str(a).strip()][:500]
    reason = str(payload.get("reason") or "")[:200]
    hard = bool(payload.get("hard"))
    cd = float(payload.get("cooldown") or 3600)
    n = 0
    for a in addrs:
        try:
            if duck_pool.db_fail_address(a, reason=reason, cooldown=cd, hard=hard):
                n += 1
        except Exception as e:
            duck_pool.logger.warning(f"[muse/fail] {a}: {type(e).__name__}: {e}")
    return {"ok": True, "failed": n, "total": len(addrs), "hard": hard}


@app.post("/api/muse/mark")
def api_muse_mark(payload: dict):
    """把地址标记为 Muse 已注册，终身不再提取。

    body: {"addresses": ["a@duck.com", ...], "account_id": 可选}
    返回 {ok, marked, skipped, not_found, total}
    用途：注册成品后回写，避免重置地址池后旧地址被重复提取注册。
    """
    cfg = load_config()
    token = payload.get("token", "") or ""
    exp = cfg.get("extract_token") or ""
    if not exp or not secrets.compare_digest(token, exp):
        raise HTTPException(401, "token 无效")
    addrs = payload.get("addresses") or []
    if isinstance(addrs, str):
        addrs = [addrs]
    acct = str(payload.get("account_id") or "").strip()
    marked = skipped = nf = 0
    for a in addrs:
        a = (a or "").strip()
        if not a:
            continue
        st = duck_pool.db_mark_muse_registered(a, extra=acct)
        if st == "ok":
            marked += 1
        elif st == "already":
            skipped += 1
        else:
            nf += 1
    return {"ok": True, "marked": marked, "skipped": skipped,
            "not_found": nf, "total": len(addrs)}


@app.get("/api/muse/registered")
def api_muse_registered_count():
    """Muse 已注册地址统计（防重复提取的自检口）。"""
    conn = _db()
    row = conn.execute(
        "SELECT COUNT(*) FROM addresses WHERE used_for LIKE 'muse_registered%'").fetchone()
    unused = conn.execute(
        "SELECT COUNT(*) FROM addresses a JOIN accounts ac ON ac.username=a.username "
        "WHERE (a.used_for IS NULL OR a.used_for='') "
        "AND COALESCE(ac.status,'') NOT IN ('deleted','bind_lost') "
        "AND COALESCE(ac.forwarding_enabled,0)=1").fetchone()
    return {"ok": True, "muse_registered": row[0] if row else 0,
            "unused": unused[0] if unused else 0}


@app.get("/api/addresses/{address}/usable")
def api_address_usable(address: str):
    """判断地址此刻能否当注册账号用：母箱活着 + 该地址收件箱为空 + 未被注册过。

    2026-12-11 实测：共享母箱会被上游停转发（最新邮件停在几天前），挂在其下的
    所有 duck 地址收件箱永远为空 —— 单看"空箱"会误判成可用，注册时必然 wait-otp
    超时。所以可用性必须同时校验母箱最近有活信。读信失败时 usable=None（未知），
    调用方应保留地址而不是判死。
    """
    conn = _db()
    row = conn.execute(
        "SELECT a.used_for, ac.email, COALESCE(ac.forwarding_enabled,0), COALESCE(ac.status,'') "
        "FROM addresses a LEFT JOIN accounts ac ON ac.username=a.username "
        "WHERE a.address=?", (address,)).fetchone()
    if not row:
        raise HTTPException(404, f"地址不存在: {address}")
    used_for, bind_email, fwd, acct_status = row[0] or "", row[1] or "", row[2], row[3] or ""
    out = {"ok": True, "address": address, "bind_email": bind_email,
           "used_for": used_for, "forwarding_enabled": bool(fwd), "acct_status": acct_status}
    if used_for.startswith("muse_registered"):
        out.update(usable=False, reason="already_registered")
        return out
    if not bind_email or not fwd or acct_status in ("deleted", "bind_lost"):
        out.update(usable=False, reason="mailbox_dead")
        return out
    # 2026-12-12 主人指令（ddg 设计有问题就改）：别名自身也有寿命。
    # 实测 4107 个真实收到过信的别名，创建→最后一封的中位寿命约 11 天，
    # p99 13 天、max 18.6 天；11 月批次在 11-19 之后全线静默（DDG 仍报 active:true）。
    # 母箱活着不代表这个别名的转发还活着——晚了就必 wait-otp 超时。
    _created = conn.execute(
        "SELECT created_at FROM addresses WHERE address=?", (address,)).fetchone()
    if _created and _created[0]:
        try:
            import datetime as _dtc
            _ca = _dtc.datetime.strptime(str(_created[0])[:19], "%Y-%m-%d %H:%M:%S")
            _age_d = (_dtc.datetime.utcnow() - _ca).total_seconds() / 86400.0
            out["address_age_d"] = round(_age_d, 1)
            if _age_d > 11.0:
                out.update(usable=False, reason="address_expired")
                return out
        except Exception:
            pass
    # 失败冷却：反复 wait-otp 超时的别名先歇一会，别让 worker 抢同一个
    try:
        _fc = conn.execute(
            "SELECT COALESCE(fail_count,0), COALESCE(cooldown_until,0) "
            "FROM addresses WHERE address=?", (address,)).fetchone()
        if _fc:
            out["fail_count"] = _fc[0]
            if _fc[0] >= 3:
                out.update(usable=False, reason="too_many_fails")
                return out
            if _fc[1] and _fc[1] > time.time():
                out.update(usable=False, reason="cooling_down",
                           cooldown_left_s=round(_fc[1] - time.time()))
                return out
    except Exception:
        pass
    # 母箱近期活信（按母箱缓存，避免同一箱下几十个地址各自翻页探测）
    global _BOX_HEALTH, _BOX_HEALTH_LOCK
    try:
        with _BOX_HEALTH_LOCK:
            cached = _BOX_HEALTH.get(bind_email)
        if cached and time.time() - cached[0] < 1800:      # 30 分钟内复用
            got, latest_ts, cached_hit = True, cached[1], True
        else:
            got, latest_ts = _probe_box_latest(bind_email)
            cached_hit = False
            if got:
                with _BOX_HEALTH_LOCK:
                    _BOX_HEALTH[bind_email] = (time.time(), latest_ts)
        out["box_cache"] = cached_hit
        if not got:
            out.update(usable=None, reason="mailbox_unreadable")
            return out
        if latest_ts is None:
            out.update(usable=False, reason="mailbox_stale")
            return out
        age = time.time() - latest_ts
        out["mailbox_last_mail_age_h"] = round(age / 3600.0, 1)
        if age > 24 * 3600:      # 24h 内没有新信 → 判定该母箱停止转发
            out.update(usable=False, reason="mailbox_stale")
            return out
        ib = _api_inbox_impl(address)
        n = len((ib or {}).get("mails") or [])
        out["inbox_mails"] = n
        if n:
            out.update(usable=False, reason="inbox_not_clean")
            return out
        out.update(usable=True, reason="ok")
        return out
    except HTTPException:
        raise
    except Exception as e:
        out.update(usable=None, reason="probe_error:%s" % type(e).__name__)
        return out


_BOX_HEALTH = {}
_BOX_HEALTH_LOCK = __import__("threading").Lock()


def _probe_box_latest(bind_email):
    """查母箱最新一封邮件的时间戳，返回 (got, latest_ts)。

    got=False 表示所有出口都失败（读不到，不能判死）；
    got=True 且 latest_ts=None 表示母箱确实一封邮件都没有。
    """
    import requests as _rq
    cfg2 = load_config()
    url2 = str(cfg2.get("cf_api_url") or "").rstrip("/")
    tok2 = str(cfg2.get("cf_admin_token") or "")
    exits = _cf_exits(cfg2)
    for ex in exits:
        s2 = _rq.Session()
        if ex:
            s2.proxies = {"http": ex, "https": ex}
        try:
            rr = s2.get(url2 + "/admin/mails",
                        params={"limit": 5, "offset": 0, "address": bind_email},
                        headers={"x-admin-auth": tok2}, timeout=20)
            if rr.status_code != 200:
                continue
            res2 = (rr.json() or {}).get("results") or []
            if not res2:
                return True, None
            best = None
            for m2 in res2:
                ca = str(m2.get("created_at") or "")[:19]
                try:
                    import datetime as _d2
                    ts2 = _d2.datetime.strptime(ca, "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=_d2.timezone.utc).timestamp()
                    best = ts2 if best is None else max(best, ts2)
                except Exception:
                    pass
            return True, best
        except Exception:
            continue
        finally:
            s2.close()
    return False, None


@app.get("/api/extracted")
def api_extracted(limit: int = 50):
    """已提取记录（含提取时长）。"""
    limit = max(1, min(200, limit))
    conn = _db()
    rows = conn.execute(
        "SELECT address, username, used_for, created_at FROM addresses "
        "WHERE used_for LIKE 'extracted:%' "
        "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    # conn 由线程本地管理，无需 close
    now = time.time()
    items = []
    for r in rows:
        used_for = r[2] or ""
        extracted_at = ""
        ago = ""
        if used_for.startswith("extracted:"):
            extracted_at = used_for[len("extracted:"):]
            try:
                ts = time.mktime(time.strptime(extracted_at, "%Y-%m-%d %H:%M:%S"))
                d = now - ts
                if d < 0:
                    ago = "刚刚"
                elif d < 3600:
                    ago = f"{int(d // 60)} 分钟前"
                elif d < 86400:
                    ago = f"{int(d // 3600)} 小时前"
                else:
                    ago = f"{int(d // 86400)} 天前"
            except Exception:
                ago = ""
        items.append({"address": r[0], "username": r[1], "used_for": used_for,
                      "created_at": r[3], "extracted_at": extracted_at, "ago": ago})
    return {"ok": True, "items": items}


@app.get("/api/export")
def api_export(unused: bool = True):
    conn = _db()
    sql = "SELECT address FROM addresses"
    if unused:
        sql += " WHERE used_for IS NULL OR used_for=''"
    rows = conn.execute(sql).fetchall()
    # conn 由线程本地管理，无需 close
    return PlainTextResponse("\n".join(r[0] for r in rows) + "\n",
                             media_type="text/plain")


@app.post("/api/supply/run")
def api_supply_run():
    """立即执行一次补货（手动触发）。"""
    with SUPPLY_LOCK:
        if SUPPLY_STATE["running"]:
            return {"ok": False, "msg": "补货正在进行中"}
        SUPPLY_STATE["running"] = True
    SUPPLY_WAKE.set()   # 唤醒守护线程立即按新状态处理
    try:
        res = _do_supply()
        with SUPPLY_LOCK:
            SUPPLY_STATE["last_at"] = time.time()
            SUPPLY_STATE["last_result"] = f"补货完成，未用 {_unused_count()}"
            SUPPLY_STATE["last_log"] = res["log"][-12:]
        return {"ok": True, "log": res["log"]}
    finally:
        with SUPPLY_LOCK:
            SUPPLY_STATE["running"] = False


@app.get("/api/prod")
def api_prod():
    cfg = load_config()
    return {"ok": True,
            "prod_enabled": cfg.get("prod_enabled", False),
            "prod_interval": cfg.get("prod_interval", 1),
            "prod_count": cfg.get("prod_count", 30),
            "prod_next_at": cfg.get("prod_next_at", 0),
            "state": PROD_STATE,
            "unused": _unused_count()}


class ProdReq(BaseModel):
    prod_enabled: Optional[bool] = None
    prod_interval: Optional[float] = None
    prod_count: Optional[int] = None


@app.post("/api/prod")
def api_prod_set(req: ProdReq):
    # 2026-10-09（组2 qd-5）：读-改-写整体加 CONFIG_LOCK，防并发请求丢更新
    with CONFIG_LOCK:
        cfg = load_config()
        if req.prod_enabled is not None:
            cfg["prod_enabled"] = req.prod_enabled
        if req.prod_interval is not None:
            cfg["prod_interval"] = max(0.1, min(float(req.prod_interval), 168))   # 小时，上限 7 天
        if req.prod_count is not None:
            cfg["prod_count"] = max(1, min(int(req.prod_count), 1000))
        # 开启时：1 分钟后产出第一批，之后按间隔周期产
        if cfg.get("prod_enabled") and (not cfg.get("prod_next_at") or req.prod_enabled):
            cfg["prod_next_at"] = time.time() + 60
        save_config(cfg)
    return {"ok": True, "config": _redact_config(cfg)}


@app.post("/api/prod/run")
def api_prod_run():
    """立即产号一批（手动触发）。"""
    cfg = load_config()
    with PROD_LOCK:
        if PROD_STATE["running"]:
            return {"ok": False, "msg": "产号进行中"}
        PROD_STATE["running"] = True
    cnt = max(1, min(int(cfg.get("prod_count", 30) or 30), 1000))
    try:
        res = _do_produce(cnt)
        # 2026-10-09（组2 qd-5）：状态位写统一进 PROD_LOCK
        with PROD_LOCK:
            PROD_STATE["last_at"] = time.time()
            PROD_STATE["last_result"] = f"产号 {res['ok']} 个，未用 {_unused_count()}"
        return {"ok": True, "log": res["log"]}
    finally:
        with PROD_LOCK:
            PROD_STATE["running"] = False


@app.get("/api/supply")
def api_supply():
    cfg = load_config()
    return {"ok": True,
            "auto_supply": cfg.get("auto_supply", False),
            "supply_min": cfg.get("supply_min", 20),
            "supply_target": cfg.get("supply_target", 50),
            "supply_interval": cfg.get("supply_interval", 120),
            "state": SUPPLY_STATE,
            "unused": _unused_count()}


class SupplyReq(BaseModel):
    auto_supply: Optional[bool] = None
    supply_min: Optional[int] = None
    supply_target: Optional[int] = None
    supply_interval: Optional[int] = None


@app.post("/api/supply")
def api_supply_set(req: SupplyReq):
    # 2026-10-09（组2 qd-5）：读-改-写整体加 CONFIG_LOCK，防并发丢更新
    with CONFIG_LOCK:
        cfg = load_config()
        for k in ("auto_supply", "supply_min", "supply_target", "supply_interval"):
            v = getattr(req, k, None)
            if v is not None:
                if k == "supply_interval":
                    v = max(0.1, float(v))   # 防 0/负值导致 _supply_loop 忙转
                elif k == "supply_min":
                    v = max(0, int(v))
                elif k == "supply_target":
                    v = max(0, int(v))
                cfg[k] = v
        # 2026-10-09（组2 qd-5）：min<=target 一致性兜底（防负值/倒挂导致无限补货）
        if int(cfg.get("supply_min", 0) or 0) > int(cfg.get("supply_target", 0) or 0):
            cfg["supply_target"] = cfg["supply_min"]
        save_config(cfg)
    return {"ok": True, "config": _redact_config(cfg)}


@app.get("/api/proxies")
def api_proxies():
    now = time.time()
    items = []
    for p in proxy_pool():
        until = p.get("disabled_until", 0) or 0
        items.append({
            "url": p.get("url", ""), "name": p.get("name", ""),
            "enabled": p.get("enabled", True),
            "disabled": until > now,
            "until": until, "fail_reason": p.get("fail_reason", ""),
            "last_check": p.get("last_check", 0),
            "last_result": p.get("last_result", ""),
        })
    return {"ok": True, "items": items,
            "available": available_proxies(),
            "unused": _unused_count()}


class ProxiesAddReq(BaseModel):
    urls: list[str]


@app.post("/api/proxies")
def api_proxies_add(req: ProxiesAddReq):
    with CONFIG_LOCK:
        cfg = load_config()
        existing = {p.get("url") for p in proxy_pool()}
        added = []
        for u in req.urls:
            u = u.strip()
            if not u or u in existing:
                continue
            cfg.setdefault("proxies", []).append({
                "url": u, "enabled": True, "name": "", "disabled_until": 0,
                "fail_reason": "", "last_check": 0, "last_result": "待检测"})
            existing.add(u)
            added.append(u)
        if added:
            save_config(cfg)
    return {"ok": True, "added": added}


@app.delete("/api/proxies")
def api_proxies_delete(url: str):
    # 2026-09-27: 不存在返回 404（避免前端假成功）
    with CONFIG_LOCK:   # 2026-10-09（组2 qd-5）：读-改-写整体加锁，防并发丢更新
        cfg = load_config()
        before = len([p for p in cfg.get("proxies") or []
                      if isinstance(p, dict) and p.get("url") == url])
        if before == 0:
            raise HTTPException(404, f"代理不存在: {url}")
        cfg["proxies"] = [p for p in cfg.get("proxies") or []
                          if isinstance(p, str) or p.get("url") != url]
        save_config(cfg)
    return {"ok": True, "deleted": before}


@app.post("/api/proxies/check")
def api_proxies_check():
    """立即检测所有启用代理（含白名单；never_disable 只报状态不禁用）。

    返回每行结果 {url, ok, latency_ms, ip, error, skipped} 供前端逐行展示。
    """
    with CONFIG_LOCK:
        cfg = load_config()
        now = time.time()
        targets = [p.get("url") for p in cfg.get("proxies") or []
                   if isinstance(p, dict) and p.get("enabled", True)
                   and not (p.get("disabled_until", 0) or 0) > now]
    # 锁外并行检测（每代理不串行阻塞；白名单也测，只是禁用策略不同）
    import concurrent.futures as _cf
    def _one(url: str) -> dict:
        nd = False
        with CONFIG_LOCK:
            for p in proxy_pool():
                if p.get("url") == url:
                    nd = bool(p.get("never_disable"))
                    break
        t0 = time.time()
        try:
            ip = _proxy_exit_ip(url)
            ok = check_proxy_ok(url)
            return {"url": url, "ok": ok, "latency_ms": int((time.time() - t0) * 1000),
                    "ip": ip, "never_disable": nd, "error": ""}
        except Exception as e:
            return {"url": url, "ok": False, "latency_ms": int((time.time() - t0) * 1000),
                    "ip": "", "never_disable": nd, "error": str(e)[:150]}
    results = []
    with _cf.ThreadPoolExecutor(max_workers=min(10, max(1, len(targets)))) as ex:
        for r in ex.map(_one, targets):
            results.append(r)
    with CONFIG_LOCK:
        cfg = load_config()
        now = time.time()
        changed = False
        lines = []
        for item in results:
            url, ok = item["url"], item["ok"]
            for p in cfg.get("proxies") or []:
                if isinstance(p, dict) and p.get("url") == url:
                    # 快照到回写期间被并发禁用 → 保留禁用，只刷检测时间
                    if (p.get("disabled_until", 0) or 0) > now:
                        p["last_check"] = now
                        changed = True
                        continue
                    p["last_check"] = now
                    if ok or p.get("never_disable"):
                        # 白名单：检测失败也不禁用（长驻出口失败不代表出口死）
                        p["disabled_until"] = 0
                        p["last_result"] = f"{item['ip'] or '?'} {item['latency_ms']}ms 正常" if ok else f"{item['ip'] or '?'} 检测失败(白名单不禁用)"
                        lines.append(f"{url} ✅ {item['ip'] or '?'} {item['latency_ms']}ms" if ok
                                     else f"{url} ⚠️ 白名单检测失败")
                    else:
                        p["disabled_until"] = now + 3600
                        p["fail_reason"] = "连通失败"
                        p["last_result"] = "禁用: 连通失败"
                        lines.append(f"{url} ❌ 禁用1h")
                    changed = True
        if changed:
            save_config(cfg)
    return {"ok": True, "results": results, "lines": lines}


def _proxy_exit_ip(url: str) -> str:
    """查代理出口 IP（失败返回空串，不阻塞检测）。"""
    import requests
    norm = url.replace("socks5://", "socks5h://")
    try:
        r = requests.get("http://ip-api.com/json/?fields=query,country",
                         proxies={"http": norm, "https": norm}, timeout=8)
        d = r.json()
        return f"{d.get('query', '')}" + (f" {d.get('country','')}" if d.get("country") else "")
    except Exception:
        return ""


class ProxyDisableReq(BaseModel):
    url: str
    hours: float = 1.0


@app.post("/api/proxies/disable")
def api_proxies_disable(req: ProxyDisableReq):
    # 2026-09-27: 不存在返回 404（避免前端假成功）
    cfg = load_config()
    found = any(isinstance(p, dict) and p.get("url") == req.url
                for p in cfg.get("proxies") or [])
    if not found:
        raise HTTPException(404, f"代理不存在: {req.url}")
    disable_proxy(req.url, "手动禁用", req.hours)
    return {"ok": True}


@app.get("/api/health")
def api_health():
    return {"ok": True, "ts": time.time()}


def main():
    import argparse
    import socket
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="::", help="监听地址（:: = 双栈 IPv4+IPv6）")
    ap.add_argument("--port", type=int, default=5911)
    ap.add_argument("--no-browser", action="store_true",
                    help="不自动打开浏览器（服务器部署用，默认即不打开）")
    args = ap.parse_args()
    print(f"DDG 邮箱池 WebUI: http://127.0.0.1:{args.port}/  (双栈 {'::' if args.host == '::' else args.host})")
    if args.host == "::":
        # 双栈 socket：IPv4 + IPv6 同端口
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # 快速重启不 Address in use
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(("::", args.port))
        sock.listen()
        uvicorn.run(app, fd=sock.fileno(), log_level="warning")
    else:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
