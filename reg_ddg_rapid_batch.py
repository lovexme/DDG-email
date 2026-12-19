#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量注册 DDG 账号（RapidAPI 域名池 + 1099 + 每账号产地址）。

用法: python3 reg_ddg_rapid_batch.py <目标数量> <并发>
"""
import sys, time, os, random, string, hashlib, re, quopri, threading
sys.path.insert(0, "/root/duck_pool")
import duck_pool

PROXY = "socks5h://127.0.0.1:1099"
API = "https://privatix-temp-mail-v1.p.rapidapi.com"
RAPID_DOMAINS = ["cevipsa.com", "cpav3.com", "nuclene.com", "steveix.com", "mocvn.com",
                 "tenvil.com", "tgvis.com", "amozix.com", "anypsd.com", "maxric.com"]
# 2026-09-24 审查修复：key 优先取 env（提交 GitHub 时默认值脱敏为占位）
_RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "2fcde3641emshb2943d2bce5bd57p156bcbjsnce26cd4b4712")
HEADERS = {
    "x-rapidapi-host": "privatix-temp-mail-v1.p.rapidapi.com",
    "x-rapidapi-key": _RAPIDAPI_KEY,
}
ADDR_PER_ACCOUNT = 20  # 每账号产 20 个地址（对齐 DAILY_ADDR_LIMIT 实测日限 20，2026-09-27c 从 10 上调）

lock = threading.Lock()
PATCH_LOCK = threading.Lock()  # 2026-09-24 审查修复：串行化全局 monkey-patch + 注册，防并发域名串台
STATS = {"ok": 0, "fail": 0, "addr": 0}
errors = {}

def make_rapid_gen(host):
    def g():
        user = "u" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        return f"{user}@{host}", user, host
    return g

def rapidapi_check(http, user, host, want_subject, timeout=300):
    email = f"{user}@{host}"
    md5 = hashlib.md5(email.encode()).hexdigest()
    deadline = time.time() + timeout
    seen = set()
    mail_http = duck_pool._HTTP("socks5h://127.0.0.1:1084")
    while time.time() < deadline:
        code, d = mail_http.req(f"{API}/request/mail/id/{md5}/", headers=HEADERS, timeout=20)
        if code == 200:
            if isinstance(d, list):
                for mail in d:
                    mid = mail.get("mail_id")
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    code2, src = mail_http.req(f"{API}/request/source/id/{mid}/", headers=HEADERS, timeout=20)
                    if code2 == 200:
                        if isinstance(src, list):
                            raw_text = "\n".join(str(x) for x in src)
                            raw_text = quopri.decodestring(raw_text).decode("utf-8", "ignore")
                            subj = re.search(r"^Subject:\s*(.+)$", raw_text, re.M | re.I)
                            subj = subj.group(1).strip() if subj else ""
                            if want_subject and want_subject in subj:
                                return {"body_text": "", "body_html": raw_text, "raw": raw_text, "subject": subj}
        time.sleep(5)
    return None

def gen_addresses(token, username, n=ADDR_PER_ACCOUNT):
    ok = 0
    try:
        h = duck_pool._HTTP("socks5h://127.0.0.1:1084")
        for _ in range(n):
            code, d = duck_pool.api_generate_address(h, token)
            if code == 201 and d.get("address"):
                duck_pool.db_add_address(f"{d['address']}@duck.com", username, "")
                ok += 1
            else:
                break
            time.sleep(1)
    except Exception:
        pass
    return ok

def reg_one(host):
    # 2026-09-24 审查修复：串行化（全局 monkey-patch 并发会串域名）
    with PATCH_LOCK:
        return _reg_one_locked(host)

def _reg_one_locked(host):
    duck_pool.gen_fmail_email = make_rapid_gen(host)
    duck_pool.fmail_check = rapidapi_check
    t0 = time.time()
    try:
        res = duck_pool.register_one(PROXY, verbose=False, mail_source="fmail", recover=False)
        user = res.get("user") or ""
        token = res.get("access_token") or ""
        email = res.get("email") or ""
        n_addr = 0
        if token:
            n_addr = gen_addresses(token, user)
        with lock:
            STATS["ok"] += 1
            STATS["addr"] += n_addr
        print(f"[OK] {host} {user} {email} 耗时{time.time()-t0:.0f}s 地址{n_addr}", flush=True)
        return True
    except Exception as e:
        es = str(e)
        with lock:
            STATS["fail"] += 1
        tag = "IP418" if "418" in es or "ERR_BN_LIMIT" in es else ("DOMAIN" if ("超时" in es or "verify 失败" in es) else "OTHER")
        print(f"[FAIL-{tag}] {host}: {es[:90]}", flush=True)
        return False

def main():
    target = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    max_rounds = int(sys.argv[3]) if len(sys.argv) > 3 else 60  # 2026-09-24 审查修复：熔断轮数上限
    print(f"目标 {target} 个 DDG 账号，并发 {workers}，1099+rapidapi域名池", flush=True)
    import concurrent.futures as cf
    host_idx = 0
    done = 0
    t0 = time.time()
    consecutive_fail = 0
    rounds = 0
    while STATS["ok"] < target and rounds < max_rounds:
        rounds += 1
        batch = min(workers, target - STATS["ok"])
        hosts = [RAPID_DOMAINS[(host_idx + i) % len(RAPID_DOMAINS)] for i in range(batch)]
        host_idx += batch
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(reg_one, h) for h in hosts]
            for f in cf.as_completed(futs):
                try:
                    ok = f.result()
                except Exception as e:
                    ok = False
                if ok:
                    consecutive_fail = 0
                else:
                    consecutive_fail += 1
        done += batch
        # 连续失败熔断：整池/域名/代理全挂时停止，避免无限空转
        if consecutive_fail >= 20:
            print(f"--- 连续失败 {consecutive_fail} 次，熔断退出（可稍后重跑续产）---", flush=True)
            break
        if done % 10 == 0 or STATS["ok"] >= target:
            print(f"--- 进度 {STATS['ok']}/{target} 成功 失败{STATS['fail']} 地址{STATS['addr']} ({time.time()-t0:.0f}s) ---", flush=True)
    print(f"DONE ok={STATS['ok']} fail={STATS['fail']} addr={STATS['addr']} rounds={rounds}", flush=True)

if __name__ == "__main__":
    main()