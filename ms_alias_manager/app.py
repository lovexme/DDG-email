#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微软邮箱别名管理 Web 服务（FastAPI）。

功能：
- POST /api/accounts/import  批量导入 account|password（每行一个）
- GET  /api/accounts         账号列表（含已创建别名数）
- POST /api/accounts/{email}/alias  对单个账号创建 1 个别名
- POST /api/accounts/alias_all     批量（队列，串行）
- GET  /api/aliases?email=xxx      别名列表
- GET  /api/tasks                  任务状态
- POST /api/tasks/{id}/stop        停止任务

界面：GET / 返回内置 HTML。
"""
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from ms_autobot import create_alias, gen_alias_prefix
from ms_webmail import fetch_otp_web

DB = Path(__file__).parent / "alias_manager.db"
TEMPLATES = Path(__file__).parent / "templates"

app = FastAPI(title="MS Alias Manager")

# ── DB ──
def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_db():
    conn = _db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS accounts(
        email TEXT PRIMARY KEY,
        password TEXT NOT NULL,
        status TEXT DEFAULT 'pending',   -- pending/running/done/failed
        last_error TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS aliases(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL,
        alias_email TEXT NOT NULL,
        created_at TEXT,
        UNIQUE(email, alias_email)
    );
    CREATE TABLE IF NOT EXISTS tasks(
        id TEXT PRIMARY KEY,
        kind TEXT,
        status TEXT DEFAULT 'running',   -- running/done/stopped
        total INTEGER DEFAULT 0,
        done INTEGER DEFAULT 0,
        ok INTEGER DEFAULT 0,
        fail INTEGER DEFAULT 0,
        log TEXT DEFAULT '',
        created_at TEXT
    );
    """)
    conn.commit()
    conn.close()


_init_db()


# ── 中断恢复：启动时清理上次异常退出留下的 running 状态 ──
def _recover_stale_running():
    """服务启动时，把上次进程中断遗留的 running 状态复位，避免永久卡死。"""
    conn = _db()
    try:
        conn.execute("UPDATE accounts SET status='failed', last_error='服务重启中断恢复' WHERE status='running'")
        conn.execute("UPDATE tasks SET status='stopped' WHERE status='running'")
        conn.commit()
    finally:
        conn.close()


_recover_stale_running()

# ── 任务状态（线程安全） ──
def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _task_add_log(task_id: str, line: str):
    conn = _db()
    try:
        conn.execute("UPDATE tasks SET log = log || ? WHERE id=?", ("\n" + line, task_id))
        conn.commit()
    finally:
        conn.close()


def _task_bump(task_id: str, ok: int = 0, fail: int = 0, done: int = 0, status: str = None):
    conn = _db()
    try:
        if status:
            conn.execute("UPDATE tasks SET ok=ok+?, fail=fail+?, done=done+?, status=? WHERE id=?",
                         (ok, fail, done, status, task_id))
        else:
            conn.execute("UPDATE tasks SET ok=ok+?, fail=fail+?, done=done+? WHERE id=?",
                         (ok, fail, done, task_id))
        conn.commit()
    finally:
        conn.close()


def _update_account(email: str, **fields):
    conn = _db()
    try:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE accounts SET {sets}, updated_at=? WHERE email=?",
                     (*fields.values(), _now(), email))
        conn.commit()
    finally:
        conn.close()


# ── API 模型 ──
class ImportReq(BaseModel):
    text: str


class AliasReq(BaseModel):
    email: str = ""
    password: str = ""
    prefix: str = ""


class BatchReq(BaseModel):
    emails: list[str] | None = None  # None=全部 pending
    exclude: list[str] | None = None  # 排除指定邮箱


# ── 服务 ──
@app.post("/api/accounts/import")
def import_accounts(req: ImportReq):
    """导入 account|password 每行一个。"""
    conn = _db()
    imported = 0
    skipped = 0
    for line in req.text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.replace("|", " ").split()
        if len(parts) < 2:
            skipped += 1
            continue
        email, pwd = parts[0].lower(), parts[1]
        if "@" not in email:
            skipped += 1
            continue
        try:
            conn.execute(
                "INSERT OR IGNORE INTO accounts(email,password,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?)",
                (email, pwd, "pending", _now(), _now()))
            imported += 1
        except Exception:
            skipped += 1
    conn.commit()
    conn.close()
    return {"ok": True, "imported": imported, "skipped": skipped}


@app.get("/api/accounts")
def list_accounts():
    """账号列表。安全：绝不返回 password 字段。"""
    conn = _db()
    rows = conn.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
    out = []
    for r in rows:
        n = conn.execute("SELECT COUNT(*) FROM aliases WHERE email=?", (r["email"],)).fetchone()[0]
        d = dict(r)
        d.pop("password", None)  # 明文密码不出 API
        out.append({
            "email": d.get("email"),
            "status": d.get("status"),
            "aliases_count": n,
            "last_error": d.get("last_error", ""),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
        })
    conn.close()
    return {"ok": True, "items": out}


@app.delete("/api/accounts/{email}")
def delete_account(email: str):
    conn = _db()
    conn.execute("DELETE FROM aliases WHERE email=?", (email,))
    conn.execute("DELETE FROM accounts WHERE email=?", (email,))
    conn.commit()
    conn.close()
    return {"ok": True}


# ── 单账号创建别名 ──
_worker_lock = threading.Lock()


@app.post("/api/accounts/{email}/alias")
def create_one_alias(email: str, req: AliasReq | None = None):
    conn = _db()
    row = conn.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "账号不存在")
    password = (req.password if req and req.password else row["password"])
    prefix = (req.prefix if req and req.prefix else gen_alias_prefix(email))

    if not _worker_lock.acquire(blocking=False):
        raise HTTPException(429, "已有任务在跑，请稍候")
    try:
        _update_account(email, status="running", last_error="")
        ok, alias, msg = create_alias(email, password, prefix)
        if ok:
            conn = _db()
            try:
                conn.execute("INSERT OR IGNORE INTO aliases(email,alias_email,created_at) VALUES(?,?,?)",
                             (email, alias, _now()))
                conn.commit()
            finally:
                conn.close()
            _update_account(email, status="done", last_error="")
            return {"ok": True, "alias": alias}
        _update_account(email, status="failed", last_error=msg)
        return {"ok": False, "error": msg}
    finally:
        _worker_lock.release()


# ── 批量队列 ──
_tasks: dict[str, threading.Event] = {}
_batch_running = threading.Lock()  # 防止同时启动多个 alias_all 批量


@app.post("/api/accounts/alias_all")
def alias_all(req: BatchReq | None = None):
    # 防重入：已有 alias_all 在跑就拒绝新批量（acquire 后不得立即 release，
    # 必须持锁到批量结束，否则并发请求都能通过检查——2026-09-22 修复）
    if not _batch_running.acquire(blocking=False):
        raise HTTPException(429, "已有批量任务在跑，请勿重复启动；可用 /api/tasks 查看")
    task_id = uuid.uuid4().hex[:10]
    conn = _db()
    if req and req.emails:
        targets = req.emails
    else:
        # 默认只选 pending（跳过 failed/running/done，避免卡号重复试）
        targets = [r[0] for r in conn.execute(
            "SELECT email FROM accounts WHERE status='pending' ORDER BY created_at").fetchall()]
    if req and req.exclude:
        excl = set(req.exclude)
        targets = [e for e in targets if e not in excl]
    conn.close()
    conn = _db()
    conn.execute("INSERT INTO tasks(id,kind,status,total,done,ok,fail,log,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                 (task_id, "alias_all", "running", len(targets), 0, 0, 0, "", _now()))
    conn.commit()
    conn.close()
    _tasks[task_id] = threading.Event()

    def _worker():
        # 批量 worker 与单账号/读 OTP 共用同一把 _worker_lock，防止并发操作账号
        if not _worker_lock.acquire(blocking=False):
            _task_add_log(task_id, "[!] _worker_lock 被占用，任务取消")
            _task_bump(task_id, status="stopped")
            _tasks.pop(task_id, None)
            _batch_running.release()
            return
        try:
            for i, email in enumerate(targets, 1):
                if _tasks[task_id].is_set():
                    _task_add_log(task_id, f"[{i}/{len(targets)}] 任务已停止")
                    _task_bump(task_id, status="stopped")
                    return
                conn = _db()
                row = conn.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
                conn.close()
                if not row:
                    _task_add_log(task_id, f"[!] [{i}/{len(targets)}] {email} 不存在")
                    _task_bump(task_id, fail=1, done=1)
                    continue
                password = row["password"]
                prefix = gen_alias_prefix(email)
                _update_account(email, status="running", last_error="")
                _task_add_log(task_id, f"[{i}/{len(targets)}] {email} 创建别名 {prefix}@outlook.com ...")
                try:
                    ok, alias, msg = create_alias(email, password, prefix)
                except Exception as e:
                    ok, alias, msg = False, "", f"异常 {e}"
                if ok:
                    conn = _db()
                    try:
                        conn.execute("INSERT OR IGNORE INTO aliases(email,alias_email,created_at) VALUES(?,?,?)",
                                     (email, alias, _now()))
                        conn.commit()
                    finally:
                        conn.close()
                    _update_account(email, status="done", last_error="")
                    _task_add_log(task_id, f"✅ [{i}/{len(targets)}] {email} -> {alias}")
                    _task_bump(task_id, ok=1, done=1)
                else:
                    _update_account(email, status="failed", last_error=msg)
                    _task_add_log(task_id, f"❌ [{i}/{len(targets)}] {email} 失败: {msg[:100]}")
                    _task_bump(task_id, fail=1, done=1)
            _task_add_log(task_id, "== 批量完成 ==")
            _task_bump(task_id, status="done")
        finally:
            _worker_lock.release()
            _batch_running.release()
            _tasks.pop(task_id, None)

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "task_id": task_id, "total": len(targets)}


@app.post("/api/tasks/{task_id}/stop")
def stop_task(task_id: str):
    ev = _tasks.get(task_id)
    if ev:
        ev.set()
        return {"ok": True}
    raise HTTPException(404, "任务不存在")


@app.get("/api/tasks")
def list_tasks():
    conn = _db()
    rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 10").fetchall()
    conn.close()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.get("/api/aliases")
def list_aliases(email: str = ""):
    conn = _db()
    if email:
        total = conn.execute("SELECT COUNT(*) FROM aliases WHERE email=?", (email,)).fetchone()[0]
        rows = conn.execute("SELECT * FROM aliases WHERE email=? ORDER BY id DESC LIMIT 200", (email,)).fetchall()
    else:
        total = conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]
        rows = conn.execute("SELECT * FROM aliases ORDER BY id DESC LIMIT 200").fetchall()
    conn.close()
    return {"ok": True, "total": total, "items": [dict(r) for r in rows]}


# ── 网页收信读 OTP（坏 cid 也能用，密码登录 outlook.live.com）──
class FetchOtpReq(BaseModel):
    email: str = ""
    password: str = ""
    sender_domain: str = ""
    wait_s: int = 60


@app.post("/api/accounts/{email}/fetch_otp")
def fetch_otp(email: str, req: FetchOtpReq | None = None):
    """网页登录读 OTP。用于坏 cid 账号（Graph 401）收信。"""
    conn = _db()
    row = conn.execute("SELECT * FROM accounts WHERE email=?", (email,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "账号不存在")
    password = (req.password if req and req.password else row["password"]) if hasattr(req, 'password') else row["password"]
    sender_domain = (req.sender_domain if req else "") or "duckduckgo.com"
    wait_s = min((req.wait_s if req else 60), 180)

    if not _worker_lock.acquire(blocking=False):
        raise HTTPException(429, "已有任务在跑，请稍候")
    try:
        started_at = time.time()  # 读码基线：只认进入本函数之后收到的邮件
        ok, otp, detail = fetch_otp_web(email, password, sender_domain, wait_s, started_at=started_at)
        return {"ok": ok, "otp": otp, "detail": detail}
    finally:
        _worker_lock.release()


# ── 页面 ──
@app.get("/", response_class=HTMLResponse)
def index():
    html_path = TEMPLATES / "index.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>MS Alias Manager</h1><p>templates/index.html missing</p>")


if __name__ == "__main__":
    import uvicorn

    # 安全：默认只绑本机回环；确需外部访问时用环境变量 MS_ALIAS_HOST 覆盖
    host = os.environ.get("MS_ALIAS_HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=8897)