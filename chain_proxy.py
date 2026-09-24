#!/usr/bin/env python3
"""本地 SOCKS5 链式转发器: 127.0.0.1:1099 → 一跳代理 → 住宅代理 → 目标

用法: python3 chain_proxy.py [--listen-port 1099] [--hop1 127.0.0.1:1080]
依赖: --hop1 是本地可用的 SOCKS5 出口；住宅代理凭据从环境变量读取（见 .env.example）。
"""
import socket
import struct
import threading
import argparse
import selectors
import os
import re
import logging


def _session_type(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise argparse.ArgumentTypeError("--session 仅允许 1-64 位字母、数字、下划线或连字符")
    return value

# ── 链式配置 ──
HOP1 = ("127.0.0.1", int(os.getenv("DDG_CHAIN_HOP1_PORT", "1080")))   # 第一跳: 本地 SOCKS5 出口
HOP1_USER = os.environ.get("DDG_CHAIN_HOP1_USER", "")
HOP1_PASS = os.environ.get("DDG_CHAIN_HOP1_PASS", "")
logger = logging.getLogger("chain_proxy")
_UP_HOST = os.getenv("DDG_CHAIN_UP_HOST", "YOUR_UPSTREAM_PROXY_HOST")
_UP_PORT = int(os.getenv("DDG_CHAIN_UP_PORT", "6666"))
UP = (_UP_HOST, _UP_PORT)                    # 第二跳: 住宅代理
UP_USER = os.getenv("DDG_CHAIN_UP_USER", "")
UP_PASS = os.getenv("DDG_CHAIN_UP_PASS", "")
CLIENT_TIMEOUT = 30
MAX_CONNECTIONS = 64
_CONNECTIONS = threading.BoundedSemaphore(MAX_CONNECTIONS)

def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise ConnectionError("连接中断")
        b += c
    return b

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

def _pump(src, dst):
    """单向搬运: src → dst。对端 EOF 或错误时 shutdown 写端。"""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
            dst.sendall(data)
    except OSError:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def pipe(a, b):
    """双向转发（双线程泵，避免 selectors 单线程 sendall 死锁）。"""
    t1 = threading.Thread(target=_pump, args=(a, b), daemon=True)
    t2 = threading.Thread(target=_pump, args=(b, a), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

def handle(client):
    up = None
    try:
        client.settimeout(CLIENT_TIMEOUT)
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
            host = socket.inet_ntoa(recv_exact(client, 4))
            port = struct.unpack(">H", recv_exact(client, 2))[0]
        elif atyp == 0x03:
            length = recv_exact(client, 1)[0]
            host = recv_exact(client, length).decode()
            port = struct.unpack(">H", recv_exact(client, 2))[0]
        elif atyp == 0x04:
            host = socket.inet_ntop(socket.AF_INET6, recv_exact(client, 16))
            port = struct.unpack(">H", recv_exact(client, 2))[0]
        else:
            return
        up = socket.create_connection(HOP1, timeout=CLIENT_TIMEOUT)
        up.settimeout(CLIENT_TIMEOUT)
        socks5_handshake(up, UP[0], UP[1], HOP1_USER or None, HOP1_PASS or None)
        socks5_handshake(up, host, port, UP_USER, UP_PASS)
        client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        client.settimeout(None)
        up.settimeout(None)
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
    try:
        handle(client)
    finally:
        _CONNECTIONS.release()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-port", type=int, default=1099)
    ap.add_argument("--hop1", default="127.0.0.1:1080")
    ap.add_argument("--session", type=_session_type, default=None,
                    help="上游代理 sticky session 名：同名 session 保持固定出口 IP")
    args = ap.parse_args()
    global HOP1, HOP1_USER, HOP1_PASS, UP_USER
    if args.session:
        UP_USER = f"{UP_USER.rstrip('.')}.session-{args.session}"
    h, p = args.hop1.split(":")
    HOP1 = (h, int(p))
    HOP1_USER = os.environ.get("DDG_CHAIN_HOP1_USER", "")
    HOP1_PASS = os.environ.get("DDG_CHAIN_HOP1_PASS", "")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.listen_port))
    srv.listen(64)
    print(f"链式 SOCKS5 监听 127.0.0.1:{args.listen_port}  (跳板 {HOP1[0]}:{HOP1[1]} → 住宅代理)", flush=True)
    while True:
        c, _ = srv.accept()
        if not _CONNECTIONS.acquire(blocking=False):
            c.close()
            continue
        threading.Thread(target=_handle_limited, args=(c,), daemon=True).start()

if __name__ == "__main__":
    main()