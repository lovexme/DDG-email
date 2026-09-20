#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步 8897 别名管理器的已生成别名 → duck_pool.outlook_aliases 表。

用法: python3 sync_aliases_to_pool.py
幂等：已存在的 (base_email, alias_email) 跳过。
"""
import sqlite3
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
ALIAS_DB = os.path.join(HERE, "alias_manager.db")
POOL_DB = os.path.join(REPO_ROOT, "duck_pool.db")

def main():
    conn_alias = sqlite3.connect(ALIAS_DB, timeout=30)
    conn_alias.row_factory = sqlite3.Row
    rows = conn_alias.execute("SELECT email, alias_email, created_at FROM aliases ORDER BY id").fetchall()
    conn_alias.close()

    conn_pool = sqlite3.connect(POOL_DB, timeout=30)
    # 迁移状态：只复制 ready 的（duck_pool 的 outlook_aliases 没有 used 概念来源，全部标 ready）
    added = 0
    skipped = 0
    for r in rows:
        base = (r["email"] or "").lower()
        alias = (r["alias_email"] or "").lower()
        if not base or not alias or "@" not in alias:
            skipped += 1
            continue
        # 幂等
        exists = conn_pool.execute(
            "SELECT 1 FROM outlook_aliases WHERE base_email=? AND alias_email=?",
            (base, alias)).fetchone()
        if exists:
            skipped += 1
            continue
        created = r["created_at"] or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            conn_pool.execute(
                "INSERT INTO outlook_aliases(base_email,alias_email,status,created_at) VALUES(?,?,?,?)",
                (base, alias, "ready", created))
            added += 1
        except Exception as e:
            print(f"  err {base} -> {alias}: {e}")
            skipped += 1
    conn_pool.commit()
    conn_pool.close()
    print(f"同步完成: 新增 {added}, 跳过 {skipped}（共 {len(rows)} 条源别名）")

if __name__ == "__main__":
    main()