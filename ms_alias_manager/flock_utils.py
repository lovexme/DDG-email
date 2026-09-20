#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨进程文件锁（fcntl flock）—— 用于并发取码/收信互斥。

两个关键场景（多平台 8897/5910/CLI 可能同时跑）：
1. 恢复邮箱「发码→读码→填码」必须全局串行：
   否则两个 Playwright 同时向同一恢复邮箱发码 → 收件箱多封码 → 串码 → 微软风控。
   锁文件: /tmp/ms_recovery_code.lock
2. 同一 base 邮箱的 DDG 确认信收信（wait_plus_otp）只能一个线程：
   否则两个线程同时轮询同一收件箱 → 抢同一封 OTP → 一个 verify 失败。
   锁文件: /tmp/ms_wait_otp_<base>.lock

用法:
    fd = acquire_flock("/tmp/ms_recovery_code.lock", timeout=300)
    if not fd: 超时
    try:
        ... 临界区 ...
    finally:
        release_flock(fd)
"""
import fcntl
import os
import time


def acquire_flock(lock_path: str, timeout: float = 300.0):
    """阻塞获取跨进程文件锁（带超时）。成功返回 fd，超时返回 None。"""
    fd = open(lock_path, "a+")
    deadline = time.time() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.time() > deadline:
                try:
                    fd.close()
                except Exception:
                    pass
                return None
            time.sleep(0.3)


def release_flock(fd):
    """释放文件锁并关闭 fd。"""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fd.close()
    except Exception:
        pass
