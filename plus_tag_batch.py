#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全量 +tag 实测（高轮次重试版）：
对全部未分裂 done 基底，每基底外层重试 rounds 轮（每轮内部 register_one_plus 含 4 次 IP 重建），
换到干净 IP 即成功。并发 3。跑完输出结果 JSON 供汇报。"""
import sys, os, time, json, sqlite3, random, string, logging, argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import duck_pool
import plus_register_batch as prb

duck_pool.setup_logging(logging.WARNING)
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_pool.db")

ap = argparse.ArgumentParser()
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--rounds", type=int, default=5)
ap.add_argument("--concurrency", type=int, default=3)
ap.add_argument("--proxy", default="socks5h://127.0.0.1:1099")
ap.add_argument("--output", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "plus_tag_result.json"))
args = ap.parse_args()

conn = sqlite3.connect(DB, timeout=30)
rows = conn.execute(
    "SELECT email FROM outlook_accounts WHERE status='done' AND email NOT LIKE '%+%'").fetchall()
used = {r[0].split('+')[0] + '@' + r[0].split('@')[1] for r in conn.execute(
    "SELECT email FROM accounts WHERE email LIKE '%+%' AND email LIKE '%@outlook.com'").fetchall()}
conn.close()
bases = [e[0] for e in rows if e[0] not in used]
random.shuffle(bases)
if args.limit and args.limit > 0:
    bases = bases[:args.limit]

print(f"[plus_tag] 待处理基底: {len(bases)}, 每基底 {args.rounds} 轮, 并发 {args.concurrency}", flush=True)
if not bases:
    print("[plus_tag] 无候选", flush=True)
    sys.exit(0)

def work(base):
    for r in range(args.rounds):
        tag = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        t0 = time.time()
        try:
            ok, detail = prb.register_one_plus(base, tag, args.proxy)
            if ok:
                return (base, True, f"轮{r+1} {detail[:80]} ({time.time()-t0:.0f}s)")
        except Exception as e:
            return (base, False, f"轮{r+1} 异常 {type(e).__name__}: {str(e)[:80]}")
        time.sleep(3)
    return (base, False, f"{args.rounds} 轮均失败")

results = {}
done_n = 0
with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
    futs = {ex.submit(work, b): b for b in bases}
    for f in as_completed(futs):
        base, ok, detail = f.result()
        results[base] = (ok, detail)
        done_n += 1
        print(f"[{done_n}/{len(bases)}] {'✅' if ok else '❌'} {base}: {detail}", flush=True)

ok_n = sum(1 for ok, _ in results.values() if ok)
fail_n = len(results) - ok_n
print(f"\n[plus_tag] 完成: 成功 {ok_n} / 失败 {fail_n} / 总数 {len(results)}", flush=True)
with open(args.output, "w") as f:
    json.dump({"ok": ok_n, "fail": fail_n, "total": len(results),
               "results": {k: v[0] for k, v in results.items()}}, f, ensure_ascii=False, indent=2)
