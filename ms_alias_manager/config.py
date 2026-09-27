#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ms_alias_manager 全局配置（单一配置源）。

所有需要恢复邮箱的模块（ms_autobot / read_ms_code / inbox_latest_ts / ms_webmail）
一律从本文件 import RECOVERY_EMAIL / RECOVERY_EMAIL_POOL，勿再各自硬编码。
"""

# 恢复邮箱：必须用「未被微软风控 + Graph 能收信」的好 cid 账号
# deborahbrown668th@outlook.com 已触发 abuse mode（反复读码+发信被限）→ 弃用
# kristenwolfe5223j@outlook.com 也被高频读码风控（09-20 6.7h 无新码）→ 弃用
# jamiefisher54223@outlook.com 也因被大量账号绑定 + 高频读码导致微软拒绑（09-21 credentialaction Something went wrong）→ 弃用为批量主源
# 注意：被风控的恢复邮箱账号数小时后通常自动恢复；换号前先实测「Graph OK + 最新邮件时间接近当前」
# 2026-09-27：旧池（adrianmartinez/adriennebaldwin 等 12 个）9-24 清池时被删，已从备份恢复；
# 目标基底号在微软侧绑定的是这些旧池邮箱（掩码匹配必须命中），故旧池放最前。
# 新 300 张卡（9e5f94bc + M.C token）补充进池尾部，供新目标号掩码匹配。
RECOVERY_EMAIL = "adriennebaldwin51571@outlook.com"

# 恢复邮箱轮换池（2026-09-21 启用）：好 cid(9e5f94bc)+refresh_token 非空+Graph 收信验证通过。
# 全部为 outlook_accounts 池内账号（读码走 Graph refresh_token，password='x' 不影响收信）。
# 每邮箱首批只绑 1 个目标账号，验证后再扩容；单个候选出现 Something went wrong/连续 2 次验证码超时
# 立即移出池并冷却至少 7 天。禁止把已被风控/被绑过多次的 deb_o/kristenwolfe/jamiefisher 放回。
RECOVERY_EMAIL_POOL = (
    # --- 旧池（目标基底号已绑定的恢复邮箱，必须保留） ---
    "adrianmartinez50395@outlook.com",
    "adriennebaldwin51571@outlook.com",
    "alexabecker28474dd4@outlook.com",
    "alexandergibson4835@outlook.com",
    "alexandergomez35990p5@outlook.com",
    "alexandermason63979i@outlook.com",
    "aliciacraig68943ww6@outlook.com",
    "allensutton42589jk@outlook.com",
    "allisonandrade3439607v@outlook.com",
    "allisonvargas87113lra@outlook.com",
    "alyssajones14566n@outlook.com",
    "alyssawalker30508i@outlook.com",
    # --- 新卡（2026-09-27 导入 300 张，9e5f94bc 好 cid） ---
    "AaronGomezXI21489Q@outlook.com",
    "AaronTaylor6E98879@outlook.com",
    "AdamStout175412nXI@outlook.com",
    "AlbertBoyd891432ae@outlook.com",
    "AlbertCarterH27468@outlook.com",
    "AlecGonzalesKv49072KS@outlook.com",
    "AlexandriaStephensb87694@outlook.com",
    "AlexandriaTorres662862I@outlook.com",
    "AliciaEstesJc54589@outlook.com",
    "AlyssaRobinsonD27156v@outlook.com",
    "AmberHernandezW223936@outlook.com",
    "AmyRoselq1187HrO@outlook.com",
)


def recovery_email_for(account_email: str) -> str:
    """按目标账号稳定分配一个恢复邮箱（同一账号重试/换代理/多步骤全程一致）。

    用 sha256(account_email) 对池长度取模，池为空时抛 RuntimeError，
    绝不悄悄退回已被风控的 jamiefisher54223。
    """
    import hashlib

    if not RECOVERY_EMAIL_POOL:
        raise RuntimeError("RECOVERY_EMAIL_POOL 为空：请先配置健康的恢复邮箱候选池")
    h = int(hashlib.sha256((account_email or "").lower().encode()).hexdigest()[:8], 16)
    return RECOVERY_EMAIL_POOL[h % len(RECOVERY_EMAIL_POOL)]
