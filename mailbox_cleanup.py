"""Local, reversible mailbox cleanup. No provider access or mailbox credentials."""
from collections import Counter, defaultdict
import hashlib
import hmac
import json
import os
import re
import secrets
import time

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import admin_storage as storage

router = APIRouter(prefix="/api/cleanup")
_KEY = secrets.token_bytes(32)
_CHANNELS = {"cf", "outlook", "hotmail", "icloud", "fmail", "tempmail"}


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _domain(email):
    if email.count("@") != 1 or not email.split("@")[0] or any(c.isspace() for c in email):
        return ""
    value = email.split("@")[1].lower().removesuffix(".")
    if not 0 < len(value) <= 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in value.split(".")
    ):
        return ""
    return value


def _sources(db, cf_domains, subset):
    """Use only matching binding evidence. Never guess from a child's suffix."""
    bindings = defaultdict(set)
    attempts = defaultdict(set)
    # Only materialize bindings for visible owners when paging through children.
    mail_sql = "SELECT email,source FROM bind_mailboxes"
    attempt_sql = "SELECT username,email,mail_source FROM attempts"
    addresses, usernames = [], []
    if subset:
        addresses = [(r[1] or "").strip().lower() for r in subset]
        usernames = [r[0] for r in subset]
        if all(addr.isascii() for addr in addresses):
            mail_sql += " WHERE lower(trim(email)) IN (" + ",".join("?" for _ in addresses) + ")"
        else:
            addresses = []
        attempt_sql += " WHERE username IN (" + ",".join("?" for _ in usernames) + ")"
    if {"email", "source"} <= _columns(db, "bind_mailboxes"):
        for email, source in db.execute(mail_sql, addresses):
            if email and source:
                bindings[email.strip().casefold()].add(source.strip().lower())
    if {"username", "email", "mail_source"} <= _columns(db, "attempts"):
        for user, email, source in db.execute(attempt_sql, usernames):
            if email and source:
                attempts[user, email.strip().casefold()].add(source.strip().lower())

    def resolve(user, email):
        domain = _domain(email)
        evidence = bindings.get(email.casefold(), set()) | attempts.get((user, email.casefold()), set())
        if not evidence and domain and domain in cf_domains:
            return "cf"
        return next(iter(evidence)) if len(evidence) == 1 and evidence <= _CHANNELS else "unknown"
    return resolve


def _cf_domains(settings):
    # The configuration reader already validates the local settings file.
    domains = set()
    for key in ("cf_domain", "cf_domains"):
        raw = os.environ.get(key.upper()) or settings.get(key) or ""
        for entry in raw if isinstance(raw, list) else str(raw).split(","):
            if isinstance(entry, str):
                domain = _domain("local@" + entry.strip().removeprefix("@"))
                if domain:
                    domains.add(domain)
    return domains


def parents(db, settings, names=None, *, include_hidden=False):
    sql = "SELECT username,email,created_at,status FROM accounts WHERE username IS NOT NULL AND username<>''"
    params = []
    if names is not None:
        if not names:
            return {}
        params = list(names)
        sql += " AND username IN (" + ",".join("?" for _ in params) + ")"
    if not include_hidden:
        sql += " AND " + storage.visible(db, "parent")
    rows = db.execute(sql + " ORDER BY created_at DESC,username", params).fetchall()
    if not rows:
        return {}
    resolve = _sources(db, _cf_domains(settings), rows if names is not None else None)
    result = {}
    for username, email, created, status in rows:
        email = (email or "").strip()
        result[username] = dict(username=username, bind_email=email, created_at=created,
                                status=status or "", domain=_domain(email), channel=resolve(username, email))
    return result


@router.get("/options")
def options(request: Request):
    with storage.session(storage.DB_PATH) as db:
        rows = parents(db, request.app.state.settings(), include_hidden=True)
        counts = Counter((r["channel"], r["domain"]) for r in rows.values() if r["domain"])
        return {"ok": True, "items": [{"channel": key[0], "domain": key[1], "parents": count}
                                     for key, count in sorted(counts.items())]}


class Scope(BaseModel, extra="forbid"):
    channel: str
    domain: str
    username: str = ""
    target: Literal["children", "parents", "both"]


class Commit(Scope):
    token: str
    confirm: str


def _plan(db, scope, expires, settings):
    domain = scope.domain.strip().lower().removesuffix(".")
    if (not domain or _domain("local@" + domain) != domain
            or scope.channel not in _CHANNELS | {"unknown"}
            or (scope.username and not scope.username.strip())):
        raise HTTPException(422, "请选择明确的渠道和完整绑定域名")
    rows = parents(db, settings, [scope.username] if scope.username else None, include_hidden=True)
    matched = {name: row for name, row in rows.items()
               if row["channel"] == scope.channel and row["domain"] == domain
               and (not scope.username or name == scope.username)}
    if not matched:
        raise HTTPException(409, "没有匹配的母邮箱，或渠道和绑定已更改")
    items = []
    if scope.target != "children":
        active = storage.visible(db, "parent")
        for (name,) in db.execute(f"SELECT username FROM accounts WHERE {active} ORDER BY username"):
            if name in matched and matched[name]["status"] != "deleted":
                items.append(("parent", name, name))
    used = 0
    if scope.target != "parents":
        active = storage.visible(db, "child")
        sql = f"""SELECT address,username,used_for FROM addresses
                  WHERE {active} AND address IS NOT NULL AND address<>''
                  AND COALESCE(used_for,'') NOT GLOB 'deleted:*' ORDER BY address"""
        for address, name, usage in db.execute(sql):
            if name in matched:
                items.append(("child", address, name))
                used += bool(usage)
    n = sum(item[0] == "parent" for item in items)
    confirm = matched[scope.username]["bind_email"] if scope.username else domain
    # Sign identities and bindings, not just counts. Recompute under the write lock.
    revision = 0
    if storage.has_cleared(db):
        revision = db.execute("SELECT revision FROM admin_cleanup_state WHERE id=1").fetchone()[0]
    data = [revision, expires, scope.channel, domain, scope.username, scope.target, matched, items, used]
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.new(_KEY, payload, hashlib.sha256).hexdigest()
    summary = dict(parents=n, children=len(items)-n, used=used, confirm=confirm,
                   token=f"{expires}.{signature}", domain=domain, channel=scope.channel,
                   username=scope.username, target=scope.target)
    return summary, items


@router.post("/preview")
def preview(scope: Scope, request: Request):
    with storage.session(storage.DB_PATH) as db:
        summary, _ = _plan(db, scope, int(time.time()) + 300, request.app.state.settings())
        return {"ok": True, **summary}


@router.post("/apply")
def apply(req: Commit, request: Request):
    stamp, _, _sig = req.token.partition(".")
    if not re.fullmatch(r"[0-9]{1,12}", stamp) or not req.token.isascii():
        raise HTTPException(422, "无效预览")
    with storage.session(storage.DB_PATH, write=True) as db:
        summary, items = _plan(db, req, int(stamp), request.app.state.settings())
        if (int(stamp) <= time.time() or not items
                or not hmac.compare_digest(req.token, summary["token"])):
            raise HTTPException(409, "范围有变化或预览已过期，请重新预览")
        if req.confirm != summary["confirm"]:
            raise HTTPException(422, "确认内容不一致")
        # First explicit cleanup only. Keep source rows and their usage metadata intact.
        db.execute("""CREATE TABLE IF NOT EXISTS admin_cleared(
            kind TEXT NOT NULL, item TEXT NOT NULL, owner TEXT NOT NULL, batch TEXT NOT NULL,
            created INTEGER NOT NULL, channel TEXT NOT NULL, domain TEXT NOT NULL,
            PRIMARY KEY(kind,item))""")
        db.execute("CREATE INDEX IF NOT EXISTS cleared_batch ON admin_cleared(batch)")
        db.execute("""CREATE TABLE IF NOT EXISTS admin_cleanup_state(
            id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO admin_cleanup_state VALUES(1,0)")
        db.execute("UPDATE admin_cleanup_state SET revision=revision+1 WHERE id=1")
        batch = secrets.token_hex(16)
        now = time.time_ns()
        db.executemany("INSERT INTO admin_cleared VALUES (?,?,?,?,?,?,?)",
                       ((kind, key, owner, batch, now, req.channel, summary["domain"])
                        for kind, key, owner in items))
        return {"ok": True, "batch": batch, "parents": summary["parents"],
                "children": summary["children"]}


@router.get("/history")
def history():
    with storage.session(storage.DB_PATH) as db:
        if not storage.has_cleared(db):
            return {"ok": True, "items": []}
        rows = db.execute("""SELECT batch,created,channel,domain,
                             sum(kind='parent'),sum(kind='child'),
                             CASE WHEN min(owner)=max(owner) THEN min(owner) END
                             FROM admin_cleared GROUP BY batch ORDER BY created DESC""")
        return {"ok": True, "items": [
            dict(batch=b, created=t//1000000, channel=c, domain=d, parents=p, children=a, owner=o)
            for b, t, c, d, p, a, o in rows]}


class Restore(BaseModel):
    batch: str


@router.post("/restore")
def restore(req: Restore):
    with storage.session(storage.DB_PATH, write=True) as db:
        if not storage.has_cleared(db):
            raise HTTPException(404, "批次不存在")
        count = db.execute("DELETE FROM admin_cleared WHERE batch=?", (req.batch,)).rowcount
        if not count:
            raise HTTPException(404, "批次已恢复或不存在")
        db.execute("UPDATE admin_cleanup_state SET revision=revision+1 WHERE id=1")
        return {"ok": True, "restored": count}
