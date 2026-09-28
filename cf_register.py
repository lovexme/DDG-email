#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cf_register.py — DDG 母号批量注册（最终定案方案）
CF 自建域每注册新建唯一邮箱（1081读信） + curl_cffi chrome110 + 1099 住宅
全链路：CF新邮箱 → dry_run → signup(+验证码) → 确认信(1s) → verify → dashboard(取user.access_token) → 存库 → 可产子号
带网络重试（1099 住宅间歇抖动）。用法: python3 cf_register.py --count 10
"""
import sys, time, json, base64, subprocess, os, sqlite3, urllib.parse
sys.path.insert(0, '/root/duck_pool')
import duck_pool
from curl_cffi import requests as cr

PROXY = "socks5h://127.0.0.1:1099"
PROXY_CF = "socks5h://127.0.0.1:1081"
BASE = "https://quack.duckduckgo.com"
FP = os.environ.get("DUCK_FP", "chrome110")
IP_MAX = 8
CONFIRM_WAIT = 90
NET_RETRY = 3

def get_ip():
    for _ in range(2):
        try:
            r = subprocess.run(['curl','-s','--max-time','12','-x',PROXY,
                'http://ip-api.com/json/?fields=query,country'], capture_output=True, text=True, timeout=18)
            return json.loads(r.stdout).get('query','?')
        except Exception:
            time.sleep(3)
    return "?"

def restart_chain():
    try:
        subprocess.run(['pkill','-f','chain_proxy.py --listen-port 1099'], timeout=8)
    except Exception:
        pass
    time.sleep(3)
    subprocess.Popen([sys.executable,'chain_proxy.py','--listen-port','1099','--hop1','127.0.0.1:1092'],
        cwd='/root/duck_pool', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(6)

def _register_once(idx, email, user, ip):
    print(f"[{idx}] 邮箱={email} user={user} IP={ip} 指纹={FP}")
    s = cr.Session(impersonate=FP)
    s.proxies = {"http": PROXY, "https": PROXY}
    H = {"Content-Type": "application/x-www-form-urlencoded",
         "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
         "Accept": "application/json"}
    def signup(dry=False, ca="", cp=""):
        data = {"user": user, "email": email, "disable_secure_reply": "1"}
        if dry: data["dry_run"] = "1"
        if ca and cp: data["ca"], data["cp"] = ca, cp
        r = s.post(f"{BASE}/api/auth/signup", data=data, headers=H)
        try: return r.status_code, r.json()
        except Exception: return r.status_code, {"raw": r.text[:60]}
    # dry_run（带本层重试）
    code, d = 0, {}
    for a in range(IP_RETRY):
        try:
            code, d = signup(dry=True)
            break
        except Exception as e:
            if a == IP_RETRY-1: raise
            # 网络重试：重建 Session
            try: s.close()
            except Exception: pass
            s = cr.Session(impersonate=FP); s.proxies = {"http": PROXY, "https": PROXY}
            time.sleep(6)
    if code != 200:
        raise RuntimeError(f"dry_run {code} {str(d)[:50]}")
    time.sleep(3)
    code, d = signup()
    if code == 401 and isinstance(d, dict) and d.get("error", "").startswith("rc"):
        cp = d["c"]["cp"]; tiles = cp.split("-")
        imgs = [s.get(f"{BASE}/assets/anomaly/images/challenge/{t}.jpg").content for t in tiles]
        vision = duck_pool._HTTP("")
        labels = {}
        for tid, img in zip(tiles, imgs):
            kb = duck_pool._tid_kb_vote(tid)
            if kb is not None: labels[tid] = kb; continue
            votes = []
            for _ in range(2):
                ans = duck_pool._vision_ask(vision, base64.b64encode(img).decode(),
                          duck_pool.DUCK_QUESTION, model=duck_pool._vision_model()).strip()
                vv = duck_pool._parse_duck_ans(ans)
                if vv >= 0: votes.append(vv)
            final = 1 if sum(votes) >= 2 else 0
            duck_pool._tid_kb_record(tid, final); labels[tid] = final
        vision.close()
        ca = "-".join(t for t in tiles if labels.get(t) == 1)
        code, d = signup(ca=ca, cp=cp)
    if code != 200 or d.get("status") != "created":
        raise RuntimeError(f"signup {code} {str(d)[:60]}")
    print(f"    ✅ signup created，等确认信（{CONFIRM_WAIT}s）...")
    otp = duck_pool.cf_wait_confirm_mail(email, PROXY_CF, timeout=CONFIRM_WAIT)
    s.close()
    if not otp:
        raise RuntimeError(f"确认信 {CONFIRM_WAIT}s 未到")
    print(f"    🎉 确认信到达 otp={otp[:25]}")
    vy = cr.Session(impersonate=FP); vy.proxies = {"http": PROXY, "https": PROXY}
    try:
        r = vy.get(f"{BASE}/api/email/verify?otp={urllib.parse.quote(otp)}&user={user}", headers=H)
        dv = r.json()
        jwt = dv.get("token")  # verify 返回 JWT
        r2 = vy.get(f"{BASE}/api/email/dashboard", headers={**H, "Authorization": f"Bearer {jwt}"})
        dd = r2.json()
        u = dd.get("user") or {}
        access_token = u.get("access_token") or jwt
        bind_email = u.get("email") or email
        uname = u.get("username") or user
        personal_duck = dd.get("personal_duck", "") or u.get("personal_duck", "")
        conn = sqlite3.connect(duck_pool.DB_PATH)
        conn.execute("INSERT OR REPLACE INTO accounts (username,email,access_token,personal_duck,created_at,status,fingerprint,forwarding_enabled) VALUES (?,?,?,?,?,?,?,1)",
            (uname, bind_email, access_token, personal_duck, time.strftime("%Y-%m-%d %H:%M:%S"), "done", FP))
        conn.commit(); conn.close()
        print(f"    ✅ token 存库成功 ({bind_email} token={access_token[:12]}...)")
        return True
    except Exception as e:
        print(f"    ⚠️ verify/存库异常 {str(e)[:70]}（确认信已到，otp={otp[:20]} user={user} 可手动收尾）")
        return False
    finally:
        vy.close()

IP_RETRY = int(os.environ.get("IP_RETRY", "3"))

def register_one(idx):
    email = duck_pool.cf_create_email(PROXY_CF)
    user = duck_pool.gen_username()
    ip = get_ip()
    for attempt in range(IP_RETRY):
        try:
            return _register_once(idx, email, user, ip)
        except Exception as e:
            print(f"    ⚠️ {str(e)[:50]} (尝试 {attempt+2}/{IP_RETRY})")
            time.sleep(6)
    print(f"    ❌ 号 {email} 注册失败（重试耗尽）")
    return False

def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--count', type=int, default=5)
    args = ap.parse_args()
    global IP_RETRY
    ok = 0; per_ip = 0
    print(f"=== DDG CF 注册 --count {args.count} ===")
    for i in range(1, args.count+1):
        if per_ip >= IP_MAX:
            print("    —— 换新 IP...")
            restart_chain(); per_ip = 0
        if register_one(i):
            ok += 1; per_ip += 1
        else:
            print("    换 IP 后重试...#")
            restart_chain(); per_ip = 0
        time.sleep(2)
    print(f"\n🎉 完成: 成功 {ok}/{args.count}")
    if ok > 0:
        print(f"可用母号总数: 见 /root/duck_pool/duck_pool.db accounts 表 (forwarding_enabled=1)")
        print("产子号: python3 duck_pool.py 相关命令 or 手动调 POST /api/email/addresses")

if __name__ == '__main__':
    main()