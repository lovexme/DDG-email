#!/usr/bin/env python3
"""本地 SOCKS5 链式转发器: 127.0.0.1:1099 → hy2(1080 独角鲸) → udealproxy(住宅) → 目标

用法: python3 chain_proxy.py [--listen-port 1099] [--hop1 127.0.0.1:1080]
依赖: 127.0.0.1:1080 是活着的 hy2 出口（独角鲸 VM），udealproxy 凭据写死在本文件顶部。
"""
import socket
import struct
import threading
import argparse
import re as _re
import time

def _session_type(v: str) -> str:
    # 2026-09-24 审查修复：session 名限制为安全字符集，防注入/超长
    if not v or not _re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
        raise argparse.ArgumentTypeError("session 名仅允许字母/数字/_-，长度 1-64")
    return v
import selectors
import logging
import os

CLIENT_TIMEOUT = 30
# 2026-10-09（claude-opus-5-5 方案 + 3 模型验证）：转发阶段双向空闲超时（秒）。
# 半开连接（对端不发数据也不关）会让 _pump 的 recv 永久阻塞、pipe 的 join 卡死 → 线程泄漏
# （实测跑 7 天积压 127 线程、成功率跌到 0-10%）。600s 兜底回收；正常静默长连接（SSH/
# keep-alive）不易被误杀，可用 CHAIN_IDLE_TIMEOUT 覆盖。
# 注意：settimeout 同时作用于 recv（空闲读超时）与 sendall（写阻塞超时），
# 慢速接收方可能因此被断开——对住宅链转发场景可接受。
IDLE_TIMEOUT = int(os.environ.get("CHAIN_IDLE_TIMEOUT", "600"))
MAX_CONNECTIONS = 64
_CONNECTIONS = threading.BoundedSemaphore(MAX_CONNECTIONS)

# ── 链式配置 ──
HOP1 = ("127.0.0.1", 1081)                    # 第一跳: hy2 出口（1084 于 2026-11-28 连不上，改用 1081）
HOP1_USER = os.environ.get("HOP1_USER", "")
HOP1_PASS = os.environ.get("HOP1_PASS", "")
logger = logging.getLogger("chain_proxy")
UP = ("us.udealproxy.com", 6666)              # 第二跳: udealproxy 住宅代理
UP_USER = "userId-5362-custom-13849-region-any"
UP_PASS = "mWwPMI"

def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise ConnectionError("连接中断")
        b += c
    return b

def http_connect_handshake(s, host, port, user, pwd):
    """对 CCProxy 型 HTTP 代理做 CONNECT + Basic Auth（udealproxy 实测需要：
    本机中国 IP 直连被 CCProxy 602 拒，须先经 hop1 出口再连；协议是 HTTP
    CONNECT + Basic，不是 SOCKS5——2026-10-20 实测修复）。"""
    import base64
    hostb = host.encode() if isinstance(host, str) else host
    target = "%s:%d" % (hostb.decode(), port)
    auth = base64.b64encode(("%s:%s" % (user, pwd)).encode()).decode()
    req = ("CONNECT %s HTTP/1.1\r\n"
           "Host: %s\r\n"
           "Proxy-Authorization: Basic %s\r\n"
           "Proxy-Connection: Keep-Alive\r\n"
           "\r\n") % (target, target, auth)
    s.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        c = s.recv(4096)
        if not c:
            raise ConnectionError("HTTP CONNECT 连接中断")
        buf += c
        if len(buf) > 65536:
            raise ConnectionError("HTTP CONNECT 响应头过大")
    line = buf.split(b"\r\n", 1)[0]
    if b" 200 " not in line and not line.endswith(b" 200"):
        raise ConnectionError("HTTP CONNECT 失败: %s" % line.decode(errors="replace"))
    return buf.split(b"\r\n\r\n", 1)[1]   # 200 后残留数据（TLS ServerHello 等）

def socks5_handshake(s, host, port, user=None, pwd=None):
    """完成 SOCKS5 协商+CONNECT。"""
    if user:
        s.sendall(b"\x05\x01\x02")
    else:
        s.sendall(b"\x05\x01\x00")
    resp = recv_exact(s, 2)
    if resp[1] == 0x02:
        u, p = user.encode(), pwd.encode()
        s.sendall(bytes([0x01, len(u)]) + u + bytes([len(p)]) + p)
        ar = recv_exact(s, 2)
        if ar[1] != 0x00:
            raise ConnectionError(f"认证失败 {ar.hex()}")
    elif resp[1] != 0x00:
        raise ConnectionError(f"方法被拒 {resp.hex()}")
    if isinstance(host, str):
        host = host.encode()
    req = b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack(">H", port)
    s.sendall(req)
    rep = recv_exact(s, 4)
    if rep[1] != 0x00:
        raise ConnectionError(f"CONNECT失败 状态={rep[1]}")
    atyp = rep[3]
    if atyp == 0x01:
        recv_exact(s, 6)
    elif atyp == 0x03:
        ln = recv_exact(s, 1)[0]
        recv_exact(s, ln + 2)
    elif atyp == 0x04:
        recv_exact(s, 18)

def _kill(*socks):
    """双向 shutdown(SHUT_RDWR)：唤醒另一线程阻塞的 recv/sendall 使其退出。
    不能用 close()——跨线程 close 不能可靠打断阻塞的 recv，且 fd 可能被复用。"""
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _pump(src, dst, last):
    """单向搬运: src → dst。
    EOF → shutdown(dst, WR)（保留 TCP 半关闭语义）；
    双向空闲超时 / 任意错误 → 两端 SHUT_RDWR，迫使另一个 _pump 线程退出。"""
    try:
        while True:
            try:
                data = src.recv(65536)
            except socket.timeout:
                # 超时仅表示本方向空闲；另一方向仍有数据则继续等（单向长传不误杀）
                if time.monotonic() - last[0] < IDLE_TIMEOUT:
                    continue
                logger.info("idle timeout, closing pipe")
                _kill(src, dst)
                return
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            last[0] = time.monotonic()
            dst.sendall(data)   # sendall 超时 → socket.timeout(OSError) → _kill
    except OSError:
        # 原代码只关 dst 写端，另一线程可能永久卡住；现在两端都关
        _kill(src, dst)


def pipe(a, b):
    """双向转发（双线程泵，避免 selectors 单线程 sendall 死锁）。"""
    last = [time.monotonic()]   # 共享最后活跃时间（GIL 下单元素列表读写原子）
    t1 = threading.Thread(target=_pump, args=(a, b, last), daemon=True)
    t2 = threading.Thread(target=_pump, args=(b, a, last), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

def handle(client):
    up = None
    try:
        client.settimeout(CLIENT_TIMEOUT)
        # 客户端→第一跳协商（仅接受 SOCKS5、无认证、CONNECT）
        ver, nmethods = recv_exact(client, 2)
        if ver != 0x05:
            return
        methods = recv_exact(client, nmethods)
        if 0x00 not in methods:
            client.sendall(b"\x05\xff")
            return
        client.sendall(b"\x05\x00")
        ver, cmd, rsv, atyp = recv_exact(client, 4)
        if ver != 0x05 or cmd != 0x01 or rsv != 0x00:
            return
        if atyp == 0x01:
            addrb = recv_exact(client, 4); host = socket.inet_ntoa(addrb)
            port = struct.unpack(">H", recv_exact(client, 2))[0]
        elif atyp == 0x03:
            ln = recv_exact(client, 1)[0]
            host = recv_exact(client, ln).decode()
            port = struct.unpack(">H", recv_exact(client, 2))[0]
        elif atyp == 0x04:
            addrb = recv_exact(client, 16); host = socket.inet_ntop(socket.AF_INET6, addrb)
            port = struct.unpack(">H", recv_exact(client, 2))[0]
        else:
            return

        # 第一跳: hy2 隧道 → udealproxy 服务器
        up = socket.create_connection(HOP1, timeout=CLIENT_TIMEOUT)
        up.settimeout(CLIENT_TIMEOUT)
        socks5_handshake(up, UP[0], UP[1], HOP1_USER or None, HOP1_PASS or None)
        # 第二跳: udealproxy 认证 → 目标（CCProxy HTTP CONNECT + Basic，非 SOCKS5）
        initial = http_connect_handshake(up, host, port, UP_USER, UP_PASS)
        client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        # 2026-10-09：转发阶段用 IDLE_TIMEOUT 替代 None——无超时会线程泄漏
        client.settimeout(IDLE_TIMEOUT)
        up.settimeout(IDLE_TIMEOUT)
        if initial:
            client.sendall(initial)
        pipe(client, up)
    except Exception as exc:
        logger.warning("proxy connection failed: %s", exc)
        try:
            client.sendall(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
        except OSError:
            pass
    finally:
        for sock in (up, client):
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass

def _handle_limited(client):
    """仅由 accept 循环调用；确保已成功占用的连接名额被归还。"""
    try:
        handle(client)
    finally:
        _CONNECTIONS.release()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-port", type=int, default=1099)
    ap.add_argument("--hop1", default="127.0.0.1:1081")
    ap.add_argument("--session", type=_session_type, default=None,
                    help="udealproxy sticky session 名：同名 session 出口 IP 固定（warmup+注册同 IP 防 409）")
    args = ap.parse_args()
    global HOP1, HOP1_USER, HOP1_PASS, UP_USER
    if args.session:
        # 2026-11-26 实测修复：udealproxy sticky session 用连字符 "-session-<name>"，
        # 写成 ".session-<name>" 会被 CCProxy 判 606 Authentication Required
        UP_USER = f"{UP_USER}-session-{args.session}"
    h, p = args.hop1.split(":")
    HOP1 = (h, int(p))
    HOP1_USER = os.environ.get("HOP1_USER", "")
    HOP1_PASS = os.environ.get("HOP1_PASS", "")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.listen_port))
    srv.listen(64)
    print(f"链式 SOCKS5 监听 127.0.0.1:{args.listen_port}  (跳板 {HOP1[0]}:{HOP1[1]} → udealproxy)", flush=True)
    while True:
        c, _ = srv.accept()
        if not _CONNECTIONS.acquire(blocking=False):
            c.close()
            continue
        threading.Thread(target=_handle_limited, args=(c,), daemon=True).start()

if __name__ == "__main__":
    main()