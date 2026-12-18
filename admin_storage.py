"""Local archive only. HTTP requests never create, repair or migrate a database."""
import os
import time
from typing import Optional
from pathlib import Path
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager

DB_PATH = os.environ.get("DDG_DB_PATH") or str(Path(__file__).resolve().with_name("duck_pool.db"))

COLUMNS = {
    "accounts": ("username", "email", "created_at", "status"),
    "addresses": ("address", "username", "created_at", "used_for", "remark", "tags"),
}
UNUSED = "(used_for IS NULL OR used_for='')"


class ArchiveUnavailable(RuntimeError):
    pass


def _check_schema(conn, *, legacy=False):
    for table, fields in COLUMNS.items():
        columns = {row[1]: row[5] for row in conn.execute(f"PRAGMA table_info({table})")}
        required = fields[:-1] if legacy else fields
        if (not set(required).issubset(columns) or columns.get(fields[0]) != 1
                or sum(bool(pk) for pk in columns.values()) != 1):
            raise ArchiveUnavailable(f"不兼容的档案表 {table}")


def _open(path, timeout):
    path = Path(path).absolute()
    try:
        mode = path.lstat().st_mode
        if (not stat.S_ISREG(mode) or not os.access(path, os.R_OK | os.W_OK)
                or not os.access(path.parent, os.W_OK | os.X_OK)):
            raise ArchiveUnavailable("档案路径或权限异常")
        return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout)
    except (OSError, sqlite3.Error) as exc:
        raise ArchiveUnavailable("无法打开已有档案") from exc


@contextmanager
def session(path, *, write=False, timeout=3):
    # Keep the count and rows in one snapshot. No rollback or lock can leak
    # to an unrelated request via the legacy thread-local connection.
    with closing(_open(path, timeout)) as conn, conn:
        try:
            if not write:
                conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            _check_schema(conn)
        except sqlite3.Error as exc:
            raise ArchiveUnavailable("无法读取档案结构") from exc
        yield conn


def _backup(conn, path):
    fd, backup = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".bak")
    os.close(fd)
    try:
        with closing(sqlite3.connect(backup)) as target:
            conn.backup(target)
            if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ArchiveUnavailable("备份校验失败")
    except Exception:
        Path(backup).unlink(missing_ok=True)
        raise
    return backup


def prepare(filename, *, create=False):
    """Offline only. Never replace an existing database during initialization."""
    path = Path(filename).absolute()
    if create:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
    backup = None
    with closing(_open(path, 5)) as conn, conn:
        if not create:
            _check_schema(conn, legacy=True)
            backup = _backup(conn, path)
        conn.execute("BEGIN IMMEDIATE")
        if create:
            conn.execute("""CREATE TABLE accounts(
                username TEXT PRIMARY KEY, email TEXT, created_at TEXT, status TEXT DEFAULT '')""")
            conn.execute("""CREATE TABLE addresses(
                address TEXT PRIMARY KEY, username TEXT, created_at TEXT,
                used_for TEXT, remark TEXT, tags TEXT DEFAULT '')""")
        else:
            for table, fields in COLUMNS.items():
                existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if fields[-1] not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {fields[-1]} TEXT DEFAULT ''")
        _check_schema(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS admin_order ON addresses(created_at DESC,address)")
        conn.execute("CREATE INDEX IF NOT EXISTS admin_unused ON addresses(created_at DESC,address) "
                     f"WHERE {UNUSED}")
        conn.execute("ANALYZE addresses")
    return backup


def has_cleared(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_cleared'"
    ).fetchone())


def visible(conn, kind):
    if not has_cleared(conn):
        return "1"
    key = {"parent": "accounts.username", "child": "addresses.address"}[kind]
    return f"NOT EXISTS (SELECT 1 FROM admin_cleared WHERE kind='{kind}' AND item={key})"


def db_mark_used(address: str, used_for: str) -> bool:
    """Only an unused local record can transition to a manual usage label."""
    with session(DB_PATH, write=True) as conn:
        cur = conn.execute(
            f"UPDATE addresses SET used_for=? WHERE address=? AND {UNUSED} AND {visible(conn, 'child')}",
            (used_for, address))
        if not cur.rowcount and conn.execute(
                "SELECT 1 FROM addresses WHERE address=?", (address,)).fetchone():
            raise AddressConflict
        return cur.rowcount > 0


class AddressConflict(RuntimeError):
    """An address still exists but the operation is stale or not applicable."""


def db_soft_delete_addresses(addresses: list[str]) -> dict:
    """Atomic soft deletion. Never change the note or an already used row."""
    unique = list(dict.fromkeys(addresses))
    deleted = 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with session(DB_PATH, write=True) as conn:
        active = visible(conn, "child")
        for addr in unique:
            cur = conn.execute(
                f"UPDATE addresses SET used_for=? WHERE address=? AND {UNUSED} AND {active}",
                (f"deleted:{now}", addr))
            deleted += cur.rowcount
    return {"deleted": deleted, "skipped": len(unique) - deleted}


def set_address_meta(address: str, tags: Optional[str] = None, note: Optional[str] = None,
                     *, expected_tags=None, expected_note=None) -> bool:
    """Omitted fields are preserved. Check the editor snapshot under a write lock."""
    with session(DB_PATH, write=True) as conn:
        row = conn.execute(
            "SELECT COALESCE(tags,''), COALESCE(remark,''), COALESCE(used_for,'') "
            f"FROM addresses WHERE address=? AND {visible(conn, 'child')}", (address,)).fetchone()
        if row is None:
            return False
        if (row[2].startswith("deleted:")
                or (expected_tags is not None and row[0] != expected_tags)
                or (expected_note is not None and row[1] != expected_note)):
            raise AddressConflict
        conn.execute("UPDATE addresses SET tags=COALESCE(?,tags), remark=COALESCE(?,remark) "
                     "WHERE address=?", (tags, note, address))
        return True
