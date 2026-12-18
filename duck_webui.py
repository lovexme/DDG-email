#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DDG 本地地址管理面板。仅开放管理白名单中的接口，详见 ADMIN-ONLY.zh-CN.md。"""

from __future__ import annotations

import base64
import binascii
import copy
import hmac
import json
import tempfile
import re
import os
import sqlite3
import threading
from functools import lru_cache
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

import admin_storage
import mailbox_cleanup

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "duck_webui.json")


app = FastAPI(title="DDG 地址管理", docs_url=None, redoc_url=None, openapi_url=None)

# Expand this allowlist only after reviewing the underlying action. Background,
# mailbox/verification, export links, and service automation are not UI actions.
_ADMIN_ROUTES = {
    ("GET", "/"),
    ("GET", "/api/config"),
    ("GET", "/api/accounts"),
    ("GET", "/api/cleanup/options"),
    ("GET", "/api/cleanup/history"),
    ("POST", "/api/cleanup/preview"),
    ("POST", "/api/cleanup/apply"),
    ("POST", "/api/cleanup/restore"),
    ("GET", "/api/addresses"),
    ("POST", "/api/accounts/delete"),
    ("POST", "/api/addresses/delete"),
}
_ADMIN_ADDR_WRITE = re.compile(r"/api/addresses/[^/]+/(?:mark|meta)")
_ADMIN_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}

def _admin_authorized(header: str, password: str) -> bool:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded or len(encoded) > 8192:
        return False
    try:
        name, sep, supplied = base64.b64decode(encoded, validate=True).partition(b":")
    except (ValueError, binascii.Error):
        return False
    valid_name = hmac.compare_digest(name, b"admin")
    valid_password = hmac.compare_digest(supplied, password.encode("utf-8"))
    return bool(sep) and valid_name and valid_password


def _guard_response(code: int, detail: str, *, challenge: bool = False):
    headers = dict(_ADMIN_HEADERS)
    if challenge:
        headers["WWW-Authenticate"] = 'Basic realm="DDG admin", charset="UTF-8"'
    return JSONResponse({"ok": False, "detail": detail}, status_code=code, headers=headers)


@app.exception_handler(admin_storage.ArchiveUnavailable)
async def _archive_error(_request, _error):
    return _guard_response(503, "档案未就绪，请检查数据库路径、权限和表结构。")


@app.exception_handler(admin_storage.AddressConflict)
async def _address_conflict(_request, _error):
    return _guard_response(409, "记录已更新或当前状态不允许此操作，请刷新后核对。")


@app.exception_handler(RequestValidationError)
async def _invalid_request(_request: Request, _error: RequestValidationError):
    # Validation inputs may contain private configuration fields.
    return _guard_response(422, "Invalid request")


@app.middleware("http")
async def _admin_boundary(request: Request, call_next):
    method, path = request.method, request.scope["path"]
    if (method, path) != ("GET", "/api/health"):
        password = os.environ.get("DDG_ADMIN_PASSWORD", "")
        if len(password.strip()) < 24:
            return _guard_response(503, "Admin access is not configured")
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return _guard_response(403, "Cross-origin access denied")
        if not _admin_authorized(request.headers.get("authorization", ""), password):
            return _guard_response(401, "Admin authentication required", challenge=True)
        if method not in ("GET", "HEAD"):
            if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
                return _guard_response(403, "Same-origin request required")
        if (method, path) not in _ADMIN_ROUTES and not (
            method == "POST" and _ADMIN_ADDR_WRITE.fullmatch(path)
        ):
            return _guard_response(410, "This action is disabled")
    try:
        response = await call_next(request)
    except Exception:
        return _guard_response(500, "Internal service error")
    response.headers.update(_ADMIN_HEADERS)
    return response


# Validate the format of an existing settings file without activating providers.
DEFAULT_CONFIG = {
    "cf_api_url": "", "cf_admin_token": "", "cf_domain": "", "cf_proxy": "",
    "proxies": [], "concurrency": 0, "mail_source": "", "mail_sources_enabled": {},
    "extract_token": "", "auto_supply": False, "supply_min": 0, "supply_target": 0,
    "supply_interval": 0, "prod_enabled": False, "prod_interval": 0,
    "prod_count": 0, "prod_next_at": 0, "vision": {},
}
CONFIG_LOCK = threading.RLock()


class ConfigUnreadable(RuntimeError):
    pass


@app.exception_handler(ConfigUnreadable)
async def config_unreadable(_request, _exception):
    return JSONResponse(status_code=503, content={
        "ok": False, "detail": "配置文件无法读取或格式错误，原文件未修改",
    })


class ConfigSnapshot(dict):
    def __init__(self, values):
        super().__init__(values)
        self.original = copy.deepcopy(values)


def _reject_nonfinite(_value):
    raise ValueError("invalid JSON number")


def load_config() -> dict:
    with CONFIG_LOCK:
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f, parse_constant=_reject_nonfinite)
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            raise ConfigUnreadable() from None
        if not isinstance(data, dict):
            raise ConfigUnreadable()
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg.update(data)
        validate_config(cfg)
        return ConfigSnapshot(cfg)


def validate_config(cfg):
    for key, default in DEFAULT_CONFIG.items():
        value = cfg.get(key)
        valid = (type(value) in (float, int) if key == "prod_next_at"
                 else type(value) is type(default))
        if not valid:
            raise ConfigUnreadable()
    if any(not isinstance(item, str) and
           (not isinstance(item, dict) or not isinstance(item.get("url"), str))
           for item in cfg["proxies"]):
        raise ConfigUnreadable()
    if any(type(enabled) is not bool for enabled in cfg["mail_sources_enabled"].values()):
        raise ConfigUnreadable()


def save_config(cfg: dict) -> None:
    with CONFIG_LOCK:
        current = load_config()  # An unreadable file must never be silently overwritten.
        if isinstance(cfg, ConfigSnapshot):
            for key in cfg.original.keys() - cfg.keys():
                current.pop(key, None)
            for key, value in cfg.items():
                if key not in cfg.original or value != cfg.original[key]:
                    current[key] = value
        else:
            current.update(cfg)
        validate_config(current)
        directory = os.path.dirname(os.path.abspath(CONFIG_PATH))
        fd, tmp = tempfile.mkstemp(prefix=".duck-config-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(current, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG_PATH)
            if os.name == "posix":
                dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            if isinstance(cfg, ConfigSnapshot):
                cfg.update(current)
                cfg.original = copy.deepcopy(dict(current))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(ROOT, "duck_webui.html"), encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
        })


@app.get("/api/config")
def api_config():
    # The local address console does not need server secrets or provider details.
    try:
        load_config()
    except (OSError, ValueError, RuntimeError):
        return _guard_response(503, "Local configuration is invalid")
    return {"ok": True, "mode": "local_admin", "config_writable": False}


def _unique_selection(values):
    if len(values) > 500 or any(not v.strip() for v in values):
        raise HTTPException(422, "请选择至多 500 条有效记录")
    return list(dict.fromkeys(values))


app.state.settings = load_config
app.include_router(mailbox_cleanup.router)


@app.get("/api/accounts")
def api_accounts(page: int = 1, page_size: int = 25, search: str = ""):
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    needle = search.strip().casefold()
    with admin_storage.session(admin_storage.DB_PATH) as conn:
        parents = mailbox_cleanup.parents(conn, load_config())
        rows = [row for row in parents.values() if row["status"] != "deleted" and (
            not needle or any(needle in row[key].casefold()
                              for key in ("username", "bind_email", "channel")))]
        total = len(rows)
        start = (page - 1) * page_size
        items = rows[start:start+page_size]
        if items:
            names = [row["username"] for row in items]
            params = ",".join("?" for _ in names)
            counts = dict(conn.execute(
                f"SELECT username,count(*) FROM addresses WHERE username IN ({params}) "
                f"AND {admin_storage.visible(conn, 'child')} "
                "AND COALESCE(used_for,'') NOT GLOB 'deleted:*' GROUP BY username", names))
            for row in items:
                row["children"] = counts.get(row["username"], 0)
    return {"ok": True, "total": total, "page": page,
            "page_size": page_size, "items": items}


class AcctDeleteReq(BaseModel):
    usernames: list[str] = Field(default_factory=list)


@app.post("/api/accounts/delete")
def api_accounts_delete(req: AcctDeleteReq):
    names = _unique_selection(req.usernames)
    with admin_storage.session(admin_storage.DB_PATH, write=True) as conn:
        active = admin_storage.visible(conn, "parent")
        deleted = sum(conn.execute(
            f"UPDATE accounts SET status='deleted' WHERE username=? AND {active} "
            "AND (status IS NULL OR status='')", (name,)).rowcount for name in names)
    return {"ok": True, "deleted": deleted, "skipped": len(names) - deleted}


_FILTERS = {
    "all": "",
    "unused": admin_storage.UNUSED,
    "extracted": "used_for GLOB 'extracted:*'",
    "gpt": "used_for GLOB 'gpt_registered:*'",
    "deleted": "used_for GLOB 'deleted:*'",
    "used": ("used_for <> '' AND used_for NOT GLOB 'deleted:*' "
             "AND used_for NOT GLOB 'extracted:*' AND used_for NOT GLOB 'gpt_registered:*'"),
}


def _tags(value):
    unique = {}
    for term in (value or "").replace("，", ",").split(","):
        term = term.strip()
        if term:
            unique.setdefault(term.casefold(), term)
    return unique


def _terms(value, *, tags=False):
    parts = _tags(value) if tags else list(dict.fromkeys(
        term.strip() for term in value.split(",") if term.strip()))
    if len(value) > 4096 or len(parts) > 64 or "\x00" in value:
        raise HTTPException(422, "内容过长或含无效字符，最多支持 64 项、4096 个字符")
    return parts


@app.get("/api/addresses")
def api_addresses(limit: int = 50, offset: int = 0, unused: bool = False,
                  search: str = "", filt: str = "all", tag: str = ""):
    limit = min(max(1, limit), 200)
    if filt not in _FILTERS:
        raise HTTPException(422, "未知地址状态")
    if unused and filt == "all":
        filt = "unused"
    where = [_FILTERS[filt]] if _FILTERS[filt] else []
    params = []
    terms = _terms(search)
    if terms:
        match = "(address LIKE ? ESCAPE '!' OR username LIKE ? ESCAPE '!' OR remark LIKE ? ESCAPE '!')"
        where.append("(" + " OR ".join([match] * len(terms)) + ")")
        for term in terms:
            literal = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            params.extend([f"%{literal}%"] * 3)
    wanted = set(_terms(tag, tags=True))
    with admin_storage.session(admin_storage.DB_PATH) as conn:
        where.append(admin_storage.visible(conn, "child"))
        if wanted:
            # Match complete tokens even for old, unnormalized comma lists.
            @lru_cache(maxsize=256)
            def matches(value):
                return not wanted.isdisjoint(_tags(value))

            conn.create_function("has_tag", 1, matches)
            where.append("has_tag(tags)")
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        total = conn.execute(
            f"SELECT count(*) FROM addresses {wsql}", params).fetchone()[0]
        rows = []
        if offset < total and total:
            rows = conn.execute(
                f"SELECT address, username, created_at, used_for, tags, remark FROM addresses {wsql} "
                "ORDER BY created_at DESC, address LIMIT ? OFFSET ?",
                params + [limit, max(0, offset)]).fetchall()
        owners = mailbox_cleanup.parents(conn, load_config(), {r[1] for r in rows if r[1]},
                                         include_hidden=True) if rows else {}
    items = [{"address": r[0], "username": r[1], "created_at": r[2],
              "parent": owners.get(r[1]),
              "used_for": r[3] or "", "tags": r[4] or "", "note": r[5] or ""} for r in rows]
    return {"ok": True, "total": total, "items": items}


class MarkReq(BaseModel):
    used_for: str = ""


@app.post("/api/addresses/{address}/mark")
def api_mark_used(address: str, req: MarkReq):
    label = req.used_for.strip()
    if (not label or len(label) > 200 or "\x00" in label
            or label.casefold().startswith(("deleted:", "extracted:", "gpt_registered:", "claimed:"))):
        raise HTTPException(422, "请填写 1 到 200 字的普通用途，不能使用系统状态前缀")
    if not admin_storage.db_mark_used(address, label):
        raise HTTPException(404, "地址不存在")
    return {"ok": True}


class AddrDeleteReq(BaseModel):
    addresses: list[str] = Field(default_factory=list)


@app.post("/api/addresses/delete")
def api_addresses_delete(req: AddrDeleteReq):
    return {"ok": True, **admin_storage.db_soft_delete_addresses(_unique_selection(req.addresses))}


class MetaReq(BaseModel):
    tags: Optional[str] = None
    note: Optional[str] = None
    expected_tags: Optional[str] = None
    expected_note: Optional[str] = None


@app.post("/api/addresses/{address}/meta")
def api_set_meta(address: str, req: MetaReq):
    if req.tags is None and req.note is None:
        raise HTTPException(422, "请提供标签或备注")
    tags = None if req.tags is None else ",".join(_terms(req.tags, tags=True).values())
    if not admin_storage.set_address_meta(address, tags, req.note, expected_tags=req.expected_tags,
                                     expected_note=req.expected_note):
        raise HTTPException(404, "地址不存在")
    return {"ok": True}


@app.get("/api/addresses/{address}/inbox")
def api_inbox(address: str):
    """Keep a privacy-preserving tombstone for old admin UI clients."""
    # Do not look up the address or call a provider. Identical results for
    # all addresses prevent this route from revealing mailbox membership.
    return JSONResponse(
        status_code=410,
        content={
            "ok": False,
            "error_code": "inbox_disabled",
            "detail": "管理面板不再读取邮件。请直接通过您授权的邮箱客户端查看。",
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/health")
def api_health():
    try:
        if len(os.environ.get("DDG_ADMIN_PASSWORD", "").strip()) < 24:
            raise admin_storage.ArchiveUnavailable
        load_config()
        with admin_storage.session(admin_storage.DB_PATH, timeout=0.25):
            pass
    except (OSError, ValueError, ConfigUnreadable, admin_storage.ArchiveUnavailable, sqlite3.Error):
        return JSONResponse({"ok": False}, status_code=503, headers={"Cache-Control": "no-store"})
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", choices=("127.0.0.1", "::1"), default="127.0.0.1",
                    help="仅允许回环监听")
    ap.add_argument("--port", type=int, default=5910)
    ap.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--init-db", action="store_true", help="仅新建本地空档案，绝不覆盖")
    mode.add_argument("--prepare-db", action="store_true", help="离线备份并准备已有地址档案")
    args = ap.parse_args()
    if args.init_db or args.prepare_db:
        if not os.environ.get("DDG_DB_PATH"):
            ap.error("请显式指定 DDG_DB_PATH")
        try:
            backup = admin_storage.prepare(admin_storage.DB_PATH, create=args.init_db)
        except (OSError, sqlite3.Error, admin_storage.ArchiveUnavailable) as exc:
            ap.error(f"档案准备失败 ({type(exc).__name__})，请检查路径、权限与结构")
        print(f"档案准备完成，备份保存在 {backup}" if backup else "空档案已创建")
        return
    # Do not record raw URLs: older integrations may still send query secrets.
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning",
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
