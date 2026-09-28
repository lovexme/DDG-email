#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gen_children_from_done.py — 从 done 母号批量产子号（@duck.com 地址）

遍历 accounts 中 status='done' AND forwarding_enabled=1 的母号，
每号用其 access_token 生成 count 个子号（串行防重复，复用母号注册指纹），
走 1099 住宅链（产子号出口）。已打满 DAILY_ADDR_LIMIT 的号跳过。
用法: python3 gen_children_from_done.py [--count N] [--limit L]
"""
import sys, time, sqlite3, argparse
sys.path.insert(0, '/root/duck_pool')
import duck_pool
from curl_cffi import requests as cr

PROXY = "socks5h://127.0.0.1:1099"
BASE = "https://quack.duckduckgo.com"


def gen_for_account(user: str, at: str, fp: str, count: int) -> tuple[int, int, str]:
    """返回 (ok, dup, fail_reason)"""
    ok = dup = 0
    fail = ""
    try:
        s = cr.Session(impersonate=fp or "chrome110")
        s.proxies = {"http": PROXY, "https": PROXY}
        for i in range(count):
            r = s.post(f"{BASE}/api/email/addresses", data=b"{}", timeout=30,
                       headers={"Authorization": f"Bearer {at}"})
            try:
                d = r.json()
            except Exception:
                fail = f"HTTP {r.status_code} 非JSON"
                break
            if r.status_code in (200, 201) and d.get("address"):
                addr = f"{d['address']}@duck.com"
                conn = sqlite3.connect(duck_pool.DB_PATH, timeout=15)
                ins = conn.execute(
                    "INSERT OR IGNORE INTO addresses(address,username,created_at,used_for) VALUES(?,?,?,?)",
                    (addr, user, time.strftime("%Y-%m-%d %H:%M:%S"), "")).rowcount
                conn.commit(); conn.close()
                if ins:
                    ok += 1
                else:
                    dup += 1
                    if dup >= 8:
                        fail = "额度满(重复地址)"
                        break
                time.sleep(1)
            else:
                fail = f"HTTP {r.status_code} {str(d)[:60]}"
                # 400/403/额度 → 该号今日满额，跳出
                if r.status_code in (400, 403) or "quota" in str(d).lower() or "max_number" in str(d).lower():
                    fail = "额度满"
                break
        s.close()
    except Exception as e:
        fail = str(e)[:80]
    return ok, dup, fail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=10, help="每号产子号数")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几个母号(0=全部)")
    args = ap.parse_args()

    db = sqlite3.connect(duck_pool.DB_PATH, timeout=15)
    rows = db.execute(
        "SELECT username, access_token, COALESCE(fingerprint,'') FROM accounts "
        "WHERE status='done' AND forwarding_enabled=1 AND access_token!='' "
        "ORDER BY created_at DESC").fetchall()
    db.close()
    print(f"可用 done 母号: {len(rows)} 个，每号产 {args.count} 个子号")
    if args.limit:
        rows = rows[:args.limit]
        print(f"（本次仅处理前 {args.limit} 个）")

    total_ok = total_dup = 0
    today = time.strftime("%Y-%m-%d")
    for i, (u, at, fp) in enumerate(rows, 1):
        # 今日已产数
        db = sqlite3.connect(duck_pool.DB_PATH, timeout=15)
        today_cnt = db.execute(
            "SELECT COUNT(*) FROM addresses WHERE username=? AND created_at LIKE ?",
            (u, today + "%")).fetchone()[0]
        db.close()
        if today_cnt >= duck_pool.DAILY_ADDR_LIMIT:
            print(f"[{i}/{len(rows)}] {u} 今日已产 {today_cnt}，跳过")
            continue
        n = min(args.count, duck_pool.DAILY_ADDR_LIMIT - today_cnt)
        ok, dup, fail = gen_for_account(u, at, fp, n)
        total_ok += ok; total_dup += dup
        print(f"[{i}/{len(rows)}] {u}: 新增 {ok} 个, 重复 {dup} {('失败:'+fail) if fail else ''}")
        time.sleep(2)
    print(f"\n🎉 完成: 新增 {total_ok} 个子号（重复 {total_dup}）")


if __name__ == "__main__":
    main()
