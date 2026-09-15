#!/usr/bin/env python3
"""从 GPT Outlook Register 面板 webui.db 同步已注册 GPT 的 duck 子号标记。

面板 registered 表里 email LIKE '%@duck.com' = 已成功注册 GPT 的子号；
本脚本把这些地址在 duck_pool.addresses 里标记 used_for='gpt_registered:<时间>'，
前端显示"GPT已用"，与"已提取"(extracted) 区分。
"""
import os
import sqlite3
import time

PANEL_DB = os.getenv("GPT_PANEL_DB", "REPLACE_WITH_PATH_TO_GPT_WEBUI_DB")
DUCK_DB = os.getenv("DUCK_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "duck_pool.db"))

def main():
    g = sqlite3.connect(PANEL_DB)
    try:
        duck_emails = [r[0].lower() for r in g.execute(
            "SELECT email FROM registered WHERE email LIKE '%@duck.com'").fetchall()]
    finally:
        g.close()
    if not duck_emails:
        print("面板无 duck 邮箱记录")
        return

    d = sqlite3.connect(DUCK_DB)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    mark = f"gpt_registered:{now}"
    n = 0
    for em in duck_emails:
        cur = d.execute(
            "UPDATE addresses SET used_for=? WHERE address=? "
            "AND (used_for IS NULL OR used_for='' OR used_for NOT LIKE 'gpt_registered%')",
            (mark, em))
        n += cur.rowcount
    d.commit()
    # 统计
    total = d.execute(
        "SELECT count(*) FROM addresses WHERE used_for LIKE 'gpt_registered%'").fetchone()[0]
    d.close()
    print(f"面板 duck 邮箱 {len(duck_emails)} 个，本次新标记 {n} 个，累计 gpt_registered {total}")

if __name__ == "__main__":
    main()