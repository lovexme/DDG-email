#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ms_alias_manager 全局配置（单一配置源）。

所有需要恢复邮箱的模块（ms_autobot / read_ms_code / inbox_latest_ts / ms_webmail）
一律从本文件 import RECOVERY_EMAIL / RECOVERY_EMAIL_POOL，勿再各自硬编码。
"""

# 恢复邮箱：必须用「未被微软风控 + Graph 能收信」的好 cid 账号
# [REDACTED_OLD_RECOVERY_1] 已触发 abuse mode（反复读码+发信被限）→ 弃用
# [REDACTED_OLD_RECOVERY_2] 也被高频读码风控（09-20 6.7h 无新码）→ 弃用
# [REDACTED_RECOVERY_EMAIL] 也因被大量账号绑定 + 高频读码导致微软拒绑（09-21 credentialaction Something went wrong）→ 弃用为批量主源
# 注意：被风控的恢复邮箱账号数小时后通常自动恢复；换号前先实测「Graph OK + 最新邮件时间接近当前」
RECOVERY_EMAIL = "[REDACTED_RECOVERY_EMAIL]"

# 恢复邮箱轮换池（2026-09-21 启用）：好 cid(9e5f94bc)+refresh_token 非空+Graph 收信验证通过。
# 部署者必须把 [REDACTED_POOL_EMAIL_*] 替换成自己 outlook_accounts 池内经健康验证的好 cid 邮箱
# （读码走 Graph refresh_token，password='x' 不影响收信）。
# 每邮箱首批只绑 1 个目标账号，验证后再扩容；单个候选出现 Something went wrong/连续 2 次验证码超时
# 立即移出池并冷却至少 7 天。禁止把已被风控/被绑过多次的历史恢复邮箱放回。
RECOVERY_EMAIL_POOL = (
    "[REDACTED_POOL_EMAIL_1]",
    "[REDACTED_POOL_EMAIL_2]",
    "[REDACTED_POOL_EMAIL_3]",
    "[REDACTED_POOL_EMAIL_4]",
    "[REDACTED_POOL_EMAIL_5]",
    "[REDACTED_POOL_EMAIL_6]",
    "[REDACTED_POOL_EMAIL_7]",
    "[REDACTED_POOL_EMAIL_8]",
    "[REDACTED_POOL_EMAIL_9]",
    "[REDACTED_POOL_EMAIL_10]",
    "[REDACTED_POOL_EMAIL_11]",
    "[REDACTED_POOL_EMAIL_12]",
)


def recovery_email_for(account_email: str) -> str:
    """按目标账号稳定分配一个恢复邮箱（同一账号重试/换代理/多步骤全程一致）。

    用 sha256(account_email) 对池长度取模，池为空时抛 RuntimeError，
    绝不悄悄退回已被风控的历史恢复邮箱。
    """
    import hashlib

    if not RECOVERY_EMAIL_POOL:
        raise RuntimeError("RECOVERY_EMAIL_POOL 为空：请先配置健康的恢复邮箱候选池")
    h = int(hashlib.sha256((account_email or "").lower().encode()).hexdigest()[:8], 16)
    return RECOVERY_EMAIL_POOL[h % len(RECOVERY_EMAIL_POOL)]
