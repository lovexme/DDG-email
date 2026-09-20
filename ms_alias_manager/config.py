#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ms_alias_manager 全局配置（单一配置源）。

所有需要恢复邮箱的模块（ms_autobot / read_ms_code / inbox_latest_ts / ms_webmail）
一律从本文件 import RECOVERY_EMAIL，勿再各自硬编码。
"""

# 恢复邮箱：必须用「未被微软风控 + Graph 能收信」的好 cid 账号
# [REDACTED_OLD_RECOVERY_1] 已触发 abuse mode（反复读码+发信被限）→ 弃用
# [REDACTED_OLD_RECOVERY_2] 也被高频读码风控（09-20 6.7h 无新码）→ 弃用
# 现用 [REDACTED_RECOVERY_EMAIL]（09-20 实测 Graph OK + 最新邮件实时到达）
# 注意：被风控的恢复邮箱账号（[REDACTED_OLD_RECOVERY_1]/[REDACTED_OLD_RECOVERY_2]）数小时后通常自动恢复，
# 下次换号前先实测「Graph OK + 最新邮件时间接近当前」，避免又换到风控号
RECOVERY_EMAIL = "[REDACTED_RECOVERY_EMAIL]"
