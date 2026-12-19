#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QuackDeck 合体版 v4：A 方案视觉外壳 + 生产全功能
- 生产 body 原样保留（5 页/113 ID/62 onclick/script 原位）
- 侧栏换 A 方案分组导航（保留 .tab data-p + boundDomain 契约）
- pg-pool 顶部注入 KPI 五连 + 快捷工具栏 + 命令回显（A 方案元素）
- script 末尾追加 quackKpi 增强 JS（独立命名空间，不碰生产函数）
产出：quackdeck_webui.html
"""
import os
import re

SRC = 'duck_webui.html'
OUT = 'quackdeck_webui.html'

# 2026-10-09（组2 merge）：with + utf-8 显式编码（防 GBK locale 乱码/句柄泄漏）+
# 结构锚点保护（找不到 <body>/<style> 直接报错退出，不抛晦涩 AttributeError）
with open(SRC, encoding='utf-8') as f:
    src = f.read()
body_m = re.search(r'<body>(.*)</body>', src, re.S)
style_m = re.search(r'<style>(.*?)</style>', src, re.S)
if not body_m or not style_m:
    raise SystemExit('merge: 源 HTML 缺少 <body> 或 <style>，结构异常，中止生成')
body = body_m.group(1)
prod_css = style_m.group(1)

# ── 1. 侧栏替换：A 方案完整分组导航（概览/母号池/子号池/绑定邮箱/提号出口 + TOOLS + SYSTEM）
#    全部用 .tab data-p 映射到生产页面（pool/accounts/mailbox/tasks/config），不破坏生产 JS 切换机制
old_side_start = body.find('<aside class="side"')
old_side_end = body.find('</aside>') + len('</aside>')
if old_side_start < 0 or old_side_end <= old_side_start:
    raise SystemExit('merge: 源 HTML 未找到 <aside class="side">，侧栏替换中止')
new_side = '''<aside class="side" ondblclick="closeSidebar()">
  <div class="sgroup">MAIN</div>
  <ul class="nav">
    <li><button class="tab on" data-p="overview"><span class="ico">▣</span>概览<span class="n" id="nAddr">-</span></button></li>
    <li><button class="tab" data-p="accounts"><span class="ico">◈</span>母号池<span class="n" id="nAcct">-</span></button></li>
    <li><button class="tab" data-p="pool"><span class="ico">▤</span>子号池<span class="n" id="nPool">-</span></button></li>
    <li><button class="tab" data-p="mailbox"><span class="ico">◉</span>绑定邮箱<span class="n" id="nBind">-</span></button></li>
    <li><button class="tab" data-p="pool"><span class="ico">⇪</span>提号入口</button></li>
  </ul>
  <div class="sgroup">TOOLS</div>
  <ul class="nav">
    <li><button class="tab" data-p="tasks"><span class="ico">⚙</span>产号任务</button></li>
    <li><button class="tab" data-p="mailbox"><span class="ico">✉</span>收件探测</button></li>
    <li><button class="tab" data-p="pool"><span class="ico">⇄</span>GPT 对接</button></li>
  </ul>
  <div class="sgroup">SYSTEM</div>
  <ul class="nav">
    <li><button class="tab" data-p="config"><span class="ico">⛁</span>代理配置</button></li>
    <li><button class="tab" data-p="config"><span class="ico">🛡</span>设置</button></li>
  </ul>
  <div class="foot">DUCK MAIL POOL<br>出口代理 · 绑定域<br><span id="boundDomain">加载中…</span></div>
</aside>'''
body = body[:old_side_start] + new_side + body[old_side_end:]

# ── 1b. 顶栏横幅 topnav（A 方案：概览/母号/子号/绑定邮箱/提号/收件箱/任务）──
old_topbar_start = body.find('<header class="topbar">')
old_topbar_end = body.find('</header>') + len('</header>')
if old_topbar_start < 0 or old_topbar_end <= old_topbar_start:
    raise SystemExit('merge: 源 HTML 未找到 <header class="topbar">，顶栏替换中止')
new_topbar = '''<header class="topbar">
  <button class="btn sm menu-btn" onclick="toggleSidebar()" aria-label="菜单">☰</button>
  <div class="brand"><span class="dot"></span>QuackDeck<small>DUCK MAIL OPS</small></div>
  <nav class="topnav">
    <button class="tab on" data-p="overview">概览</button>
    <button class="tab" data-p="accounts">母号</button>
    <button class="tab" data-p="pool">子号</button>
    <button class="tab" data-p="mailbox">绑定邮箱</button>
    <button class="tab" data-p="pool">提号</button>
    <button class="tab" data-p="mailbox">收件箱</button>
    <button class="tab" data-p="tasks">任务</button>
  </nav>
  <div class="tstats" role="status">
    <div class="tstat"><b id="stAcct">-</b><span>账号总数</span></div>
    <div class="tstat"><b id="stAddr">-</b><span>地址总数</span></div>
    <div class="tstat"><b id="stFree" style="color:var(--acc)">-</b><span>未用</span></div>
  </div>
  <div class="dom"><i></i>当前域名 <b id="currentDomain">加载中…</b><em>5s 轮询</em></div>
</header>'''
body = body[:old_topbar_start] + new_topbar + body[old_topbar_end:]

# ── 2. pg-pool 页头后注入 KPI + 工具栏 + 命令回显 ──
#     KPI 五连移至独立 pg-overview 概览页；pool 页保留 qkbar 快捷工具栏
pool_head = '<div class="pagehead"><h1>子号邮箱池</h1><p>提号 → 交付 GPT 面板 · 定时产号 · 子号地址台账</p></div>'
qkbar_block = pool_head + '''
  <div class="qkbar">
    <button class="btn pri" onclick="doExtract()">⇪ 一键提取</button>
    <button class="btn" onclick="copyExtractLink()">⧉ 复制链接</button>
    <button class="btn grn" onclick="genAddresses()">＋ 批量生成</button>
    <button class="btn" onclick="exportCsv()">⤓ 导出 CSV</button>
    <button class="btn" onclick="prodRun()">⚡ 立即产号</button>
    <div class="cmdline" id="qkCmd">$ duck_pool extract --count 10</div>
  </div>'''
assert pool_head in body
body = body.replace(pool_head, qkbar_block, 1)

# ── 2b. 独立概览页 pg-overview：KPI 五连 + 快捷入口网格（生产切页机制支持 pg-overview）──
overview_section = '''<section class="page on" id="pg-overview" data-pg="overview">
  <div class="pagehead"><h1>控制台概览</h1><p>全池状态总览 · 快捷入口直达各功能区</p></div>
  <div class="kpis">
    <div class="kpi k1"><div class="lbl">母号总数</div><div class="val" id="kpiAcct">-</div><div class="sub" id="kpiAcctSub">fwd=1 · 全部健康</div></div>
    <div class="kpi k2"><div class="lbl">地址总数</div><div class="val" id="kpiAddr">-</div><div class="sub">全池台账</div></div>
    <div class="kpi k3"><div class="lbl">未用库存</div><div class="val" id="kpiFree">-</div><div class="sub">可提号</div></div>
    <div class="kpi k4"><div class="lbl">绑定邮箱</div><div class="val" id="kpiBind">-</div><div class="sub">cf / outlook / hotmail / icloud</div></div>
    <div class="kpi k5"><div class="lbl">当前域名</div><div class="val" id="kpiDomain">-</div><div class="sub">CF 自建域</div></div>
  </div>
  <div class="qk-grid">
    <button class="qk-tile" onclick="goTab('pool');qkGo('pool','F-01')"><span class="qt-ico">⇪</span><span class="qt-name">提号</span><span class="qt-tip">提取未用地址</span></button>
    <button class="qk-tile" onclick="goTab('tasks')"><span class="qt-ico">⚙</span><span class="qt-name">产号任务</span><span class="qt-tip">定时产号台账</span></button>
    <button class="qk-tile" onclick="goTab('mailbox');qkGo('mailbox','L-04')"><span class="qt-ico">✉</span><span class="qt-name">收件探测</span><span class="qt-tip">邮箱收件健康</span></button>
    <button class="qk-tile" onclick="goTab('pool');qkGo('pool','F-01')"><span class="qt-ico">⇄</span><span class="qt-name">GPT 对接</span><span class="qt-tip">提链/交付 GPT 面板</span></button>
    <button class="qk-tile" onclick="qkInboxTile()"><span class="qt-ico">▤</span><span class="qt-name">收件箱</span><span class="qt-tip">打开地址邮件抽屉</span></button>
    <button class="qk-tile" onclick="goTab('mailbox');qkGo('mailbox','L-02')"><span class="qt-ico">◉</span><span class="qt-name">绑定邮箱</span><span class="qt-tip">主邮箱台账</span></button>
    <button class="qk-tile" onclick="goTab('pool');qkGo('pool','F-03')"><span class="qt-ico">＋</span><span class="qt-name">生成地址</span><span class="qt-tip">批量生成 duck 地址</span></button>
    <button class="qk-tile" onclick="goTab('accounts')"><span class="qt-ico">◈</span><span class="qt-name">母号池</span><span class="qt-tip">母号/指纹管理</span></button>
  </div>
  <div class="ov-strip">
    <span class="ov-chip lime"><b id="ovTodayExt">-</b> 今日提号</span>
    <span class="ov-chip"><b id="ovRegOk">-</b> 注册成功</span>
    <span class="ov-chip red"><b id="ovRegFail">-</b> 失败(今日发起)</span>
    <span class="ov-chip amber"><b id="ovFailRate">-</b> 失败率</span>
    <span class="ov-src" id="ovSrcDist">绑定来源: -</span>
  </div>
  <div class="ov-cols">
    <div class="sec">
      <div class="hd"><span class="idx">O-01</span><h2>最近地址</h2><span class="tip">最新 6 条 · 只读快览</span><button class="btn ghost sm" style="margin-left:auto" onclick="goTab('pool');qkGo('pool','L-01')">查看全部 →</button></div>
      <div class="bd" style="padding:0">
        <table class="tb">
          <thead><tr><th>地址</th><th>母号</th><th>状态</th><th>生成时间</th><th></th></tr></thead>
          <tbody id="ovRecent"></tbody>
        </table>
      </div>
    </div>
    <div class="sec">
      <div class="hd"><span class="idx">O-02</span><h2>产号任务</h2><span class="tip">运行中任务实时进度</span><button class="btn ghost sm" style="margin-left:auto" onclick="goTab('tasks')">任务台账 →</button></div>
      <div class="bd" id="ovTasks"><div class="note">任务加载中…</div></div>
    </div>
  </div>
  <div class="cmdline" id="ovCmd">$ duck_pool extract --count 10   →   （操作命令回显）</div>
</section>'''
pool_page_marker = '<section class="page on" id="pg-pool"'
assert pool_page_marker in body
body = body.replace(pool_page_marker, overview_section + '\n' + '<section class="page" id="pg-pool"', 1)

# ── 3. 追加 QuackDeck 覆盖 CSS（含 KPI/侧栏徽章/快捷栏）──
quack_theme = '''
/* ============================================================
   QuackDeck 暗色监控台（v4 合体版）
   ============================================================ */
:root{
  --bg:#0c0f14; --bg2:#11161e; --bg3:#182029;
  --line:#232c38; --line2:#2e3a49;
  --ink:#dce4ee; --dim:#7d8a9d; --faint:#4d5a6e;
  --lime:#b6f36a; --lime2:#8fd43f;
  --amber:#f5b544; --red:#f5645a; --sky:#6ec2f5; --vio:#a68ff0;
  --ok:#7bc96f; --warn:#f0b84a; --bad:#e06a5f;
  --paper:var(--bg); --card:var(--bg2); --ink2:var(--dim);
  --mut:var(--faint); --rule:var(--line); --rule2:var(--line2);
  --acc:var(--lime); --grn:var(--lime2); --blu:var(--sky);
  --sans:"Space Grotesk","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
  --mono:"JetBrains Mono","SFMono-Regular",Consolas,monospace;
}
*{scrollbar-width:thin;scrollbar-color:var(--line2) var(--bg)}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-thumb{background:var(--line2);border-radius:4px}
body{background:var(--bg);color:var(--ink)}
a{color:var(--lime2)}
::selection{background:var(--lime);color:#0c0f14}
/* 顶栏 */
.topbar{background:var(--bg2);border-bottom:1px solid var(--line)}
.brand{font-family:var(--mono);font-weight:700;letter-spacing:1px}
.brand .dot{background:var(--lime);box-shadow:0 0 8px var(--lime)}
.brand small{color:var(--faint)}
/* 顶栏横幅导航（A 方案 topnav） */
.topnav{display:flex;gap:4px;flex-wrap:wrap}
.topnav button{background:none;border:0;border-bottom:2px solid transparent;color:var(--dim);font:12.5px var(--mono);padding:6px 12px;cursor:pointer;border-radius:6px 6px 0 0}
.topnav button:hover{color:var(--ink);background:var(--bg3)}
.topnav button.on{color:var(--lime);border-bottom-color:var(--lime);background:var(--bg3)}
.tstats{border:1px solid var(--line2);background:var(--bg);border-radius:8px}
.tstat b{font-family:var(--mono);color:var(--lime)}
.tstat span{color:var(--faint)}
.dom{border:1px dashed var(--line2);color:var(--dim);border-radius:6px}
.dom i{background:var(--lime)}
/* 侧栏：A 方案分组导航 */
.side{background:var(--bg);border-right:1px solid var(--line)}
.side .sgroup{font:10px var(--mono);color:var(--faint);letter-spacing:.24em;padding:16px 18px 6px}
.side h3{color:var(--faint)}
.nav{list-style:none;margin:0;padding:0}
.nav li{margin:0 10px 2px}
.nav button{display:flex;align-items:center;gap:9px;width:100%;text-align:left;background:none;border:0;border-left:3px solid transparent;color:var(--dim);font-family:var(--mono);font-size:12.5px;padding:9px 12px;cursor:pointer;border-radius:0 7px 7px 0}
.nav button:hover{background:var(--bg2);color:var(--ink)}
.nav button.on{background:var(--bg3);color:var(--lime);border-left-color:var(--lime)}
.nav .ico{width:16px;text-align:center}
.nav .no{font:10px var(--mono);color:var(--faint)}
.nav button.on .no{color:var(--lime)}
.nav .n{margin-left:auto;font:10px var(--mono);color:var(--faint);background:var(--bg3);padding:1px 7px;border-radius:10px}
.nav button.on .n{color:var(--lime);background:rgba(182,243,106,.1)}
.side .foot{color:var(--faint);border-top-color:var(--line)}
.side-mask{background:#0008}
/* 主区 */
.main{max-width:1280px}
.pagehead{border-bottom:1px solid var(--line)}
.pagehead h1{font-family:var(--mono);font-weight:700;letter-spacing:1px}
.pagehead p{color:var(--dim)}
/* KPI 五连（A 方案） */
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin:0 0 16px}
.kpi{background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:14px 16px;position:relative;overflow:hidden}
.kpi::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--accent,var(--lime))}
.kpi .lbl{font-size:11px;color:var(--dim);letter-spacing:.5px}
.kpi .val{font-family:var(--mono);font-size:24px;font-weight:700;margin-top:5px;color:var(--ink);max-width:100%;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.kpi .sub{font-size:10.5px;color:var(--faint);margin-top:3px;font-family:var(--mono)}
.kpi.k1{--accent:#b6f36a}.kpi.k2{--accent:#6ec2f5}.kpi.k3{--accent:#f5b544}.kpi.k4{--accent:#a68ff0}.kpi.k5{--accent:#f5645a}
/* 快捷工具栏 */
.qkbar{display:flex;align-items:center;gap:10px;margin:0 0 16px;flex-wrap:wrap}
.qkbar .cmdline{flex:1;font-family:var(--mono);font-size:11px;color:var(--dim);background:#0a0d11;border:1px solid var(--line);padding:9px 14px;border-radius:7px;white-space:pre-wrap;min-width:220px;margin:0}
/* 功能卡：overflow 必须 visible，否则原生 select 下拉被容器裁剪（只显示前几项） */
.sec{background:var(--bg2);border:1px solid var(--line);border-radius:12px;overflow:visible;margin-bottom:18px}
.sec>.hd{background:var(--bg3);border-bottom:1px solid var(--line);border-radius:12px 12px 0 0}
.sec>.hd .idx{color:var(--lime);font-family:var(--mono)}
.sec>.hd h2{font-family:var(--mono);font-weight:700;font-size:14px}
.sec>.hd .tip{color:var(--faint)}
.sec .bd{padding:14px 16px}
/* 表单 */
.field label{color:var(--dim)}
.field label b{color:var(--lime)}
input[type=text],input[type=number],input[type=password],select,textarea{font:12.5px/1.5 var(--mono);color:var(--ink);background:var(--bg);border:1px solid var(--line2);padding:7px 9px;border-radius:6px}
input:focus,select:focus,textarea:focus{border-color:var(--lime);box-shadow:0 0 0 3px rgba(182,243,106,.15)}
input::placeholder,textarea::placeholder{color:var(--faint)}
/* 开关 */
.sw i{background:var(--bg3);border-color:var(--line2);border-radius:9px}
.sw i::after{background:var(--faint)}
.sw input:checked+i{background:rgba(124,201,111,.25);border-color:var(--lime2)}
.sw input:checked+i::after{background:var(--lime)}
/* 按钮 */
.btn{background:var(--bg3);border:1px solid var(--line2);color:var(--ink);border-radius:7px;font-size:12.5px}
.btn:hover{background:var(--lime);border-color:var(--lime);color:#0c0f14}
.btn.pri{background:var(--lime);border-color:var(--lime);color:#0c0f14;font-weight:700}
.btn.grn{background:var(--lime);border-color:var(--lime);color:#0c0f14;font-weight:700}
.btn.ghost{border-color:var(--line2);color:var(--dim)}
/* select 下拉框暗色化（保持原生下拉框不换弹窗；展开面板匹配 QuackDeck） */
select{color-scheme:dark}
select option{background:var(--bg2);color:var(--ink)}
select option:hover{background:var(--bg3)}
select option:checked{background:var(--lime);color:#0c0f14}
select option[value="extracted"]{color:var(--lime)}
/* QuackDeck 自绘下拉（替代原生 select 系统弹窗感；保留 select value/onchange 契约） */
.qk-sel{position:relative;display:inline-block;min-width:150px}
.qk-sel-trigger{display:flex;align-items:center;justify-content:space-between;gap:8px;background:var(--bg2);border:1px solid var(--line2);color:var(--ink);border-radius:7px;padding:7px 10px;font:12.5px var(--mono);cursor:pointer;user-select:none}
.qk-sel-trigger:hover{border-color:var(--lime2)}
.qk-sel-trigger .qk-sel-arr{color:var(--lime);font-size:9px;transition:transform .15s}
.qk-sel.open .qk-sel-trigger{border-color:var(--lime2);box-shadow:0 0 0 2px rgba(182,243,106,.15)}
.qk-sel.open .qk-sel-arr{transform:rotate(180deg)}
.qk-sel-pop{position:absolute;top:calc(100% + 6px);left:0;min-width:100%;background:var(--bg2);border:1px solid var(--line2);border-radius:9px;box-shadow:0 10px 28px rgba(0,0,0,.45);padding:5px;z-index:120;display:none}
.qk-sel.open .qk-sel-pop{display:block}
.qk-sel-opt{display:block;width:100%;text-align:left;background:none;border:0;color:var(--dim);font:12px var(--mono);padding:7px 10px;border-radius:6px;cursor:pointer}
.qk-sel-opt:hover{background:var(--bg3);color:var(--ink)}
.qk-sel-opt.sel{color:var(--lime);background:rgba(182,243,106,.08)}
.qk-sel-opt.sel::after{content:"✓";margin-left:8px;color:var(--lime)}
/* CF 代理输入框加宽（生产 input-s 太窄） */
#cfgCfProxy{width:100%!important;min-width:320px;max-width:520px}
.field:has(#cfgCfProxy){flex:2 1 320px;min-width:320px}
/* 代理池操作按钮：统一为 QuackDeck btn 风格（生产裸 danger/无 class） */
#pxBody button{font:11.5px var(--mono);padding:4px 11px;border-radius:6px;border:1px solid var(--line2);background:var(--bg3);color:var(--ink);cursor:pointer;margin-right:4px;transition:border-color .12s,color .12s,background .12s}
#pxBody button:hover{background:var(--lime);border-color:var(--lime);color:#0c0f14}
#pxBody button.danger{border-color:rgba(245,100,90,.45);color:var(--red)}
#pxBody button.danger:hover{background:rgba(245,100,90,.14);border-color:var(--red);color:var(--red)}
/* 表格 */
table.tb{font-size:12.5px}
.tb th{font-family:var(--mono);color:var(--faint);border-top:1px solid var(--line2);border-bottom:1px solid var(--line);background:var(--bg3)}
.tb td{border-bottom:1px solid var(--line)}
.tb tbody tr:nth-child(even){background:var(--bg)}
.tb tbody tr:hover td{background:rgba(182,243,106,.04)}
.tb tr.used td{color:var(--faint)}
.tb a{color:var(--lime2)}
.chk{accent-color:var(--lime)}
.mut{color:var(--faint)}
/* 任务 */
.task{background:var(--bg2);border-color:var(--line);border-radius:10px;overflow:hidden}
.task .th{border-bottom:1px solid var(--line);background:var(--bg3)}
.task .th b{font-family:var(--mono)}
.task .th .tm{color:var(--faint)}
.pbar{background:var(--bg);border-color:var(--line2);border-radius:4px}
.pbar>i{background:repeating-linear-gradient(45deg,var(--lime),var(--lime) 7px,#8fd43f 7px,#8fd43f 14px)}
.pbar.err>i{background:repeating-linear-gradient(45deg,var(--red),var(--red) 7px,#b34a3f 7px,#b34a3f 14px)}
.pbar b{color:#0c0f14;font-family:var(--mono)}
.log{background:#0a0d11;color:var(--ink);font:11.8px/1.75 var(--mono)}
.log .lt{color:var(--faint)}.log .ok{color:var(--lime2)}.log .er{color:var(--red)}.log .wn{color:var(--amber)}.log .st{color:var(--sky)}
/* 抽屉 */
.mask{background:#0008}
.drawer{background:var(--bg2);border-left:1px solid var(--line2);width:min(640px,96vw)}
.drawer .dh{border-bottom:1px solid var(--line)}
.drawer .dh h3{font-family:var(--mono)}
.drawer .dm{background:var(--bg3);color:var(--dim);font-family:var(--mono)}
.qk-copyrow{display:flex;align-items:center;gap:6px;margin-top:4px;flex-wrap:wrap}
.qk-copy{border:1px solid var(--line2);background:var(--bg2);color:var(--ink);font:11px var(--mono);padding:3px 10px;border-radius:6px;cursor:pointer}
.qk-copy:hover{color:var(--lime);border-color:var(--lime2)}
.qk-copy .qk-copylbl{color:var(--faint);margin-right:6px}
.drawer .dl{padding:16px 18px}
/* 概览页快捷入口网格 */
.qk-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px;margin:4px 0 18px}
.qk-tile{display:flex;flex-direction:column;align-items:flex-start;gap:4px;background:var(--bg2);border:1px solid var(--line);border-radius:12px;padding:14px 16px;cursor:pointer;text-align:left;transition:border-color .15s,transform .1s}
.qk-tile:hover{border-color:var(--lime2);transform:translateY(-1px)}
.qk-tile .qt-ico{font-size:20px;color:var(--lime);line-height:1}
.qk-tile .qt-name{font:700 13px var(--mono);color:var(--ink);margin-top:6px}
.qk-tile .qt-tip{font:10.5px var(--mono);color:var(--faint)}
/* 概览 A 版风格：统计条 / 双栏 / 命令回显 */
.ov-strip{display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:0 0 16px}
.ov-chip{display:inline-flex;align-items:baseline;gap:6px;font:11px var(--mono);color:var(--dim);background:var(--bg3);border:1px solid var(--line2);border-radius:14px;padding:4px 12px}
.ov-chip b{font-family:var(--mono);font-size:14px;color:var(--ink)}
.ov-chip.lime b{color:var(--lime)}
.ov-chip.red b{color:var(--red)}
.ov-chip.amber b{color:var(--amber)}
.ov-src{margin-left:auto;font:11px var(--mono);color:var(--dim)}
.ov-src b{color:var(--sky);font-weight:700}
.ov-cols{display:grid;grid-template-columns:1.4fr 1fr;gap:16px;margin:0 0 16px}
@media (max-width:1100px){.ov-cols{grid-template-columns:1fr}}
.ov-cols .sec{margin-bottom:0}
#ovRecent td{font-family:var(--mono);font-size:11.5px}
#ovRecent .ov-st{font-size:10px;padding:2px 7px;border-radius:9px;background:var(--bg3);color:var(--dim);border:1px solid var(--line2)}
#ovRecent .ov-st.used{color:var(--lime);border-color:rgba(182,243,106,.35)}
#ovRecent .ov-cp{background:none;border:1px solid var(--line2);color:var(--dim);font:10px var(--mono);border-radius:5px;padding:2px 7px;cursor:pointer}
#ovRecent .ov-cp:hover{color:var(--lime);border-color:var(--lime2)}
#ovTasks .ov-task{background:var(--bg3);border:1px solid var(--line2);border-radius:8px;padding:10px 12px;margin-bottom:8px}
#ovTasks .ov-task:last-child{margin-bottom:0}
#ovTasks .ov-t1{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-family:var(--mono);font-size:11.5px}
#ovTasks .ov-t1 b{color:var(--ink)}
#ovTasks .ov-t1 .ov-run{color:var(--lime);font-size:10px;border:1px solid rgba(182,243,106,.35);border-radius:9px;padding:1px 8px;flex-shrink:0}
#ovTasks .ov-bar{height:5px;background:#0a0d11;border-radius:3px;margin:7px 0 4px;overflow:hidden}
#ovTasks .ov-bar i{display:block;height:100%;background:var(--lime);border-radius:3px}
#ovTasks .ov-t2{font:10px var(--mono);color:var(--faint);display:flex;justify-content:space-between}
#ovCmd{max-width:100%;overflow-x:auto}
/* ── 收件箱：专业邮件客户端（列表 + 展开全文）── */
.drawer{width:min(680px,96vw);right:-100%}
.drawer .dh .x{color:var(--ink);font-family:var(--mono);background:var(--bg3);border:1px solid var(--line2);padding:5px 12px;border-radius:7px}
.drawer .dh .x:hover{color:var(--lime);border-color:var(--lime2)}
.drawer .dl{padding:14px 16px}
.qk-list{display:flex;flex-direction:column;gap:2px}
.qk-row{display:flex;gap:12px;padding:12px 14px;border:1px solid transparent;border-radius:10px;cursor:pointer;transition:background .12s,border-color .12s;align-items:flex-start}
.qk-row:hover{background:var(--bg3);border-color:var(--line)}
.qk-row.qk-row-new{border-left:3px solid var(--lime)}
.qk-av{width:36px;height:36px;border-radius:50%;flex-shrink:0;display:grid;place-items:center;font-family:var(--mono);font-weight:700;font-size:12px;color:#0c0f14}
.qk-main{flex:1;min-width:0}
.qk-line1{display:flex;align-items:baseline;gap:10px;justify-content:space-between}
.qk-name{font-family:var(--mono);font-weight:700;font-size:12.5px;color:var(--ink)}
.qk-dom{color:var(--dim);font-size:11px;font-weight:400}
.qk-date{font-family:var(--mono);font-size:10.5px;color:var(--faint);flex-shrink:0}
.qk-subj{font-size:13px;color:var(--ink);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:600}
.qk-otptag{display:inline-block;font-family:var(--mono);font-weight:700;font-size:11px;letter-spacing:.06em;color:var(--lime);background:rgba(182,243,106,.1);border:1px solid rgba(182,243,106,.35);padding:1px 8px;border-radius:10px;margin-right:7px;vertical-align:1px}
.qk-prev{font-size:11.5px;color:var(--dim);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* 详情 */
.qk-detail{display:none}
.qk-back{background:var(--bg3);border:1px solid var(--line2);color:var(--ink);font:12px var(--mono);padding:6px 12px;border-radius:7px;cursor:pointer;margin-bottom:12px}
.qk-back:hover{border-color:var(--lime2);color:var(--lime)}
.qk-detail-head{border-bottom:1px solid var(--line);padding-bottom:12px;margin-bottom:12px}
.qk-dsubj{font-family:var(--mono);font-weight:700;font-size:17px;color:var(--ink);word-break:break-all}
.qk-dmeta{font-family:var(--mono);font-size:11px;color:var(--dim);margin-top:6px}
.qk-dmeta b{color:var(--lime)}
.qk-detail-body{font:12.5px/1.8 var(--sans);color:var(--ink);white-space:pre-wrap;word-break:break-word;max-height:60vh;overflow-y:auto}
/* toast */
.toast{background:var(--lime);color:#0c0f14;font-family:var(--mono);border-radius:8px;font-weight:600}
/* 状态方片/图章 */
.sq.g{background:#3a4352}.sq.o{background:var(--lime)}.sq.v{background:var(--lime2)}.sq.b{background:var(--sky)}.sq.r{background:var(--red)}
.stamp{color:var(--faint)}.stamp.acc{color:var(--lime)}.stamp.grn{color:var(--lime2)}.stamp.red{color:var(--red)}.stamp.blu{color:var(--sky)}
/* JS 动态渲染 class 兼容 */
.taskcard{border:1px solid var(--line);background:var(--bg2);margin-bottom:14px;border-radius:10px;overflow:hidden}
.taskcard.done{border-left:4px solid var(--lime)}
.taskcard.error,.taskcard.cancelled{border-left:4px solid var(--red)}
.taskcard .taskhead{display:flex;align-items:center;gap:10px;padding:11px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.taskcard .taskhead .t{font-weight:700;font-size:14px}
.taskcard .progressbar{height:14px;background:var(--bg3);border:1px solid var(--line2);position:relative;overflow:hidden;border-radius:4px}
.taskcard .progressbar i{display:block;height:100%;background:repeating-linear-gradient(45deg,var(--lime),var(--lime) 7px,#8fd43f 7px,#8fd43f 14px)}
.taskcard .logbox{margin:0;background:#0a0d11;color:var(--ink);font:11.8px/1.75 var(--mono);padding:10px 14px;overflow-x:auto;white-space:pre;max-height:230px;overflow-y:auto}
.logbox .ts{color:var(--faint)}.logbox .ok{color:var(--lime2)}.logbox .err{color:var(--red)}.logbox .warn{color:var(--amber)}.logbox .step{color:var(--sky)}.logbox .line{display:block}
.mail{border:1px solid var(--line);background:var(--bg2);margin-bottom:12px;border-radius:8px;overflow:hidden}
.mail .mh{display:flex;align-items:center;gap:10px;padding:9px 12px;border-bottom:1px solid var(--line);font-size:12px;color:var(--dim);flex-wrap:wrap}
.mail .mh .id{font-family:var(--mono);font-size:11px;color:var(--faint)}
.otp{font-family:var(--mono);font-weight:700;font-size:22px;letter-spacing:.24em;color:var(--lime);background:rgba(182,243,106,.08);border:1px dashed rgba(182,243,106,.4);padding:6px 12px;margin:10px 12px;display:inline-block;border-radius:6px}
.mail .muted{padding:0 12px 10px;font-family:var(--mono);font-size:11.5px;color:var(--faint)}
.muted{color:var(--dim)}.mono{font-family:var(--mono)}
.tag{display:inline-block;font-size:11px;font-family:var(--mono);background:var(--bg3);border:1px solid var(--line2);color:var(--ink);padding:1px 7px;margin:1px 2px;white-space:nowrap;border-radius:4px}
.tag.ok{color:var(--ok);border-color:rgba(124,201,111,.4)}
.tag.err{color:var(--bad);border-color:rgba(224,106,95,.4)}
.tag.warn{color:var(--amber);border-color:rgba(245,181,68,.4)}
.tag.run{color:var(--sky);border-color:rgba(110,194,245,.4)}
.tag.free{color:var(--ok);border-color:rgba(124,201,111,.4)}
.tag.used{color:var(--faint);border-color:var(--line2)}
.used-row td{color:var(--faint)}
.note{margin-top:10px;font:12px/1.6 var(--mono);padding:8px 12px;border-left:3px solid var(--ok);background:rgba(124,201,111,.07);color:var(--ok);display:none;overflow-wrap:anywhere;border-radius:0 6px 6px 0}
.note.err{border-color:var(--red);background:rgba(224,106,95,.07);color:var(--bad)}
.note.on{display:block}
.note.warn{border-color:var(--amber);background:rgba(245,181,68,.06);color:var(--amber)}
.danger{border-color:var(--red);color:var(--bad)}
.danger:hover{background:var(--red);border-color:var(--red);color:#0c0f14}
.kbd{font-family:var(--mono);font-size:11px;border:1px solid var(--line2);padding:0 5px;background:var(--bg3);color:var(--dim);border-radius:4px}
.gap{padding:0 4px;color:var(--faint)}
.pager{display:flex;gap:8px;align-items:center;justify-content:flex-end;padding:10px 4px;font:12px var(--mono);color:var(--faint);flex-wrap:wrap}
.pager button{border:1px solid var(--line2);background:var(--bg3);padding:3px 10px;cursor:pointer;font:12px var(--mono);color:var(--ink);border-radius:5px}
.pager button.cur{background:var(--lime);border-color:var(--lime);color:#0c0f14;font-weight:700}
.pager button:hover{border-color:var(--lime2);color:var(--lime)}
.page{display:none}
.page.on{display:block;animation:in .18s ease}
@keyframes in{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
/* 移动端 */
@media (max-width:900px){
  .side{position:fixed;left:-220px;z-index:80;transition:left .2s;top:0;height:100vh}
  .side.open{left:0;box-shadow:4px 0 18px #000a}
  .side-mask.on{display:block}
  .frow .field{min-width:100%!important;flex-basis:100%}
  .frow input[type=text],.frow input[type=number],.frow input[type=password],.frow select,.frow textarea{max-width:100%}
  .kpis{grid-template-columns:repeat(2,1fr)}
}

/* ═══ QuackDeck v4.1 · gemini 优化（2026-10-08，暗色适配）═══ */
/* 状态标签：复古印戳（等宽大写+边框+墨压感） */
.tag{font:700 11px var(--mono);letter-spacing:.5px;text-transform:uppercase;background:transparent;border:1px solid var(--line2);color:var(--dim);padding:1px 7px;border-radius:2px;box-shadow:1px 1px 0 var(--line2)}
.tag.ok{color:var(--ok);border-color:rgba(124,201,111,.55);box-shadow:1px 1px 0 rgba(124,201,111,.3)}
.tag.err{color:var(--bad);border-color:rgba(224,106,95,.55);box-shadow:1px 1px 0 rgba(224,106,95,.3)}
.tag.warn{color:var(--warn);border-color:rgba(245,181,68,.55);box-shadow:1px 1px 0 rgba(245,181,68,.3)}
.tag.run{color:var(--sky);border-color:rgba(110,194,245,.55);box-shadow:1px 1px 0 rgba(110,194,245,.3)}
.tag.free{color:var(--ok);border-color:rgba(124,201,111,.55)}
.tag.used{color:var(--faint);border-color:var(--line2)}
/* 统计卡：刻度盘数字 */
.tstats{border:1px solid var(--line2)}
.tstat b{font-family:var(--mono);font-size:26px;font-weight:700;letter-spacing:.5px}
.tstat span{font:10px var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--faint)}
/* 表格：账本密度 */
.page table{font-size:12.5px;border-collapse:collapse}
.page table th{font:700 11px var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--dim);border-bottom:1px solid var(--line2);padding:6px 8px;text-align:left}
.page table td{border-bottom:1px dashed var(--line);padding:5px 8px;vertical-align:middle}
.page table tr:hover td{background:var(--bg3)}
/* 终端回显/命令块 */
.qk-term{background:var(--bg3);border:1px solid var(--line2);border-left:3px solid var(--lime);font:12px/1.6 var(--mono);color:var(--dim);padding:8px 12px;max-height:130px;overflow-y:auto}
.qk-term .cmd-prefix{color:var(--lime);font-weight:700;user-select:none}
/* 抽屉：硬边缘切分 */
.drawer{box-shadow:-6px 0 0 rgba(0,0,0,.25)}
/* SYNC 心跳指示 */
.qk-sync{display:inline-flex;align-items:center;gap:6px;font:11px var(--mono);color:var(--faint);margin-left:auto;cursor:default}
.qk-sync-dot{width:7px;height:7px;border-radius:50%;background:var(--lime);opacity:.25;transition:opacity .2s}
.qk-sync-dot.on{opacity:1;box-shadow:0 0 6px var(--lime)}
'''
new_css = prod_css + quack_theme

# ── 4. 组装：title + style 替换 + body（含 script 原位）+ 尾部增强 JS ──
html = src
# 把修改后的 body 写回（body 变量已完成侧栏/KPI 替换）
html = html.replace(re.search(r'<body>(.*)</body>', src, re.S).group(1), body, 1)
html = html.replace('<title>DDG 邮箱池 · 档案工作台</title>', '<title>QuackDeck · DDG 邮箱池控制台</title>', 1)
# 2026-10-09（组2 merge）：用 lambda 做替换，防 CSS 内反斜杠被 re 当转义/组引用改写
html = re.sub(r'<style>.*?</style>', lambda m: f'<style>{new_css}\n</style>', html, count=1, flags=re.S)

# 在 `</script>` 前追加增强 JS（独立命名空间 quack*，不碰生产函数）
enhance = '''
/* ── QuackDeck 增强：KPI/徽章/命令回显/导航滚动定位（独立命名空间，不覆盖生产函数）── */
(function(){
  const $ = s => document.getElementById(s);
  /* ── 危险清空：动态注入按钮，保持生产 body 不变 ── */
  const qkDangerStyle = b => {
    b.className = 'btn';
    b.style.cssText = 'background:#b42318;color:#fff;border-color:#b42318;margin-left:auto';
    b.type = 'button';
  };
  const qkClearAddr = async () => {
    const n = (typeof addrState !== 'undefined' && addrState.total) || document.querySelectorAll('#addrBody tr').length || 0;
    if (!confirm(`危险操作：不可恢复，将删除全部 ${n} 个子号。确认继续？`)) return;
    const resp = await fetch('/api/addresses/clear_all', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirm:true})}).catch(()=>null);
    const d = resp ? await resp.json().catch(()=>({ok:false, detail:'HTTP ' + resp.status})) : {ok:false, detail:'网络错误'};
    if (!d.ok) { toast('清空子号失败: ' + (d.detail || d.text || '')); return; }
    toast(`已清空全部 ${d.cleared || 0} 个子号`);
    if (typeof loadAddr === 'function') loadAddr();
    if (typeof refreshStats === 'function') refreshStats();
  };
  const qkClearAcct = async () => {
    const n = (typeof acctState !== 'undefined' && acctState.total) || document.querySelectorAll('#acctBody tr').length || 0;
    if (!confirm(`将删除全部 ${n} 个母号及其全部子号，不可恢复。确认继续？`)) return;
    const resp2 = await fetch('/api/accounts/clear_all', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirm:true})}).catch(()=>null);
    const d = resp2 ? await resp2.json().catch(()=>({ok:false, detail:'HTTP ' + resp2.status})) : {ok:false, detail:'网络错误'};
    if (!d.ok) { toast('清空母号失败: ' + (d.detail || d.text || '')); return; }
    toast(`已清空 ${d.accounts || 0} 个母号及 ${d.addresses || 0} 个子号`);
    if (typeof loadAccts === 'function') loadAccts();
    if (typeof refreshStats === 'function') refreshStats();
  };
  window.qkClearAddr = qkClearAddr;
  window.qkClearAcct = qkClearAcct;
  const injectClearButtons = () => {
    const pool = findSec('pool', 'F-03');
    if (pool && !pool.querySelector('[data-qk-clear-addr]')) {
      const b = document.createElement('button'); b.textContent = '清空全部子号'; b.dataset.qkClearAddr = '1'; b.onclick = qkClearAddr; qkDangerStyle(b);
      (pool.querySelector('.hd') || pool.querySelector('.bd'))?.appendChild(b);
    }
    const acct = [...document.querySelectorAll('#pg-accounts .sec')].find(s => s.querySelector('.idx')?.textContent.trim() === 'L-03' && s.querySelector('h2')?.textContent.includes('账号池'));
    if (acct && !acct.querySelector('[data-qk-clear-acct]')) {
      const b = document.createElement('button'); b.textContent = '清空全部母号'; b.dataset.qkClearAcct = '1'; b.onclick = qkClearAcct; qkDangerStyle(b);
      (acct.querySelector('.hd') || acct.querySelector('.bd'))?.appendChild(b);
    }
  };
  const bindTotal = () => fetch('/api/bind-mailboxes?limit=1').then(r=>r.json()).then(d => {
    if (d && d.ok && $('kpiBind')) $('kpiBind').textContent = d.total;
    if (d && d.ok && $('nBind')) $('nBind').textContent = d.total;
  }).catch(()=>{});
  const fitKpiFont = () => {
    document.querySelectorAll('.kpi .val').forEach(el => {
      el.style.fontSize = '';
      let fs = 24;
      while (fs > 8 && el.scrollWidth > el.clientWidth + 2) {
        fs -= 1;
        el.style.fontSize = fs + 'px';
      }
    });
  };
  /* ── 概览页 A 版风格数据：统计条 / 最近地址 / 任务进度 / 命令回显 ── */
  const _stBadge = (usedFor) => {
    if (!usedFor) return '<span class="ov-st">未用</span>';
    if (usedFor.startsWith('extracted:')) return '<span class="ov-st used">已提取</span>';
    if (usedFor.startsWith('gpt')) return '<span class="ov-st used">GPT</span>';
    return '<span class="ov-st used">已用</span>';
  };
  /* 2026-10-09（组2 merge）：带超时的 fetch——挂起时 AbortController 兜底，
     防 fetch 永不返回导致 __ovLoading 永久 true、概览停止刷新 */
  const qkFetch = (url, ms) => {
    if (typeof AbortController === 'undefined') return fetch(url);
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), ms || 8000);
    return fetch(url, { signal: ctl.signal }).finally(() => clearTimeout(t));
  };
  const loadOverview = () => {
    if (!$('ovTodayExt')) return;
    if (window.__ovLoading) return;   // inFlight 防重叠请求
    window.__ovLoading = true;
    qkFetch('/api/overview', 8000).then(r => {
      if (!r.ok) throw new Error('overview ' + r.status);
      return r.json();
    }).then(d => {
      if (!d || !d.ok) return;
      const t = d.today || {};
      if ($('ovTodayExt')) $('ovTodayExt').textContent = t.extracted != null ? t.extracted : '-';
      if ($('ovRegOk')) $('ovRegOk').textContent = t.reg_ok != null ? t.reg_ok : '-';
      if ($('ovRegFail')) $('ovRegFail').textContent = t.reg_fail != null ? t.reg_fail : '-';
      if ($('ovFailRate')) $('ovFailRate').textContent = (t.fail_rate != null ? t.fail_rate : 0) + '%';
      if ($('ovSrcDist')) {
        const dist = d.bind_sources || {};
        const html = Object.keys(dist).length
          ? '绑定来源: ' + Object.entries(dist).map(([k, v]) => `<b>${_esc(k)} ${v}</b>`).join(' · ')
          : '绑定来源: -';
        $('ovSrcDist').innerHTML = html;
      }
      if ($('ovRecent')) {
        const rows = (d.recent || []).map(r => `<tr>
          <td>${_esc(r.address)}</td><td>${_esc(r.username)}</td>
          <td>${_stBadge(r.used_for)}</td>
          <td class="muted">${_esc(r.created_at || '').slice(5, 16)}</td>
          <td><button class="ov-cp" data-cp="${_esc(r.address)}">⧉</button></td></tr>`).join('');
        $('ovRecent').innerHTML = rows || '<tr><td colspan="5" class="muted">暂无地址</td></tr>';
        $('ovRecent').querySelectorAll('.ov-cp').forEach(b => b.addEventListener('click', () => {
          navigator.clipboard.writeText(b.dataset.cp).then(() => { b.textContent = '✓'; setTimeout(() => { b.textContent = '⧉'; }, 1000); });
        }));
      }
    }).catch(()=>{}).then(() => { window.__ovLoading = false; }, () => { window.__ovLoading = false; });
    qkFetch('/api/tasks', 8000).then(r => {
      if (!r.ok) throw new Error('tasks ' + r.status);
      return r.json();
    }).then(d => {
      if (!d || !d.ok || !$('ovTasks')) return;
      const items = (d.items || []).filter(t => t.status === 'running' || t.status === 'queued').slice(0, 4);
      if (!items.length) {
        $('ovTasks').innerHTML = '<div class="note">无运行中任务（到任务页查看历史/定时）</div>';
        return;
      }
      $('ovTasks').innerHTML = items.map(t => {
        const pct = t.total > 0 ? Math.min(100, Math.round((t.done || 0) * 100 / t.total)) : 0;
        return `<div class="ov-task">
          <div class="ov-t1"><b>${_esc(t.title || t.kind)}</b><span class="ov-run">${t.status === 'queued' ? '排队' : '运行中'}</span></div>
          <div class="ov-bar"><i style="width:${pct}%"></i></div>
          <div class="ov-t2"><span>${t.done || 0} / ${t.total || 0} (ok ${t.ok || 0})</span><span>${pct}%</span></div>
        </div>`;
      }).join('');
    }).catch(()=>{});
  };
  const sync = () => {
    const a = $('stAcct'), ad = $('stAddr'), f = $('stFree'), d = $('currentDomain');
    if ($('kpiAcct')) $('kpiAcct').textContent = a ? a.textContent : '-';
    if ($('kpiAddr')) $('kpiAddr').textContent = ad ? ad.textContent : '-';
    if ($('kpiFree')) $('kpiFree').textContent = f ? f.textContent : '-';
    if ($('kpiDomain')) { $('kpiDomain').textContent = d ? d.textContent : '-'; $('kpiDomain').title = d ? d.textContent : ''; }
    if ($('nAcct')) $('nAcct').textContent = a ? a.textContent : '-';
    if ($('nAddr')) $('nAddr').textContent = ad ? ad.textContent : '-';
    if ($('nPool')) $('nPool').textContent = ad ? ad.textContent : '-';
    fitKpiFont();
  };
  setInterval(sync, 2000);
  setInterval(bindTotal, 15000);
  setInterval(loadOverview, 5000);
  /* ── 自绘 QuackDeck 下拉：替代原生 select 系统弹窗感（保留 select value/onchange）── */
  const enhanceSelect = (sel) => {
    if (!sel || sel.dataset.qkSel) return;
    sel.dataset.qkSel = '1';
    const wrap = document.createElement('div');
    wrap.className = 'qk-sel';
    sel.parentNode.insertBefore(wrap, sel);
    sel.style.display = 'none';
    const pick = () => sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].text : '';
    const trigger = document.createElement('div');
    trigger.className = 'qk-sel-trigger';
    trigger.innerHTML = `<span class="qk-sel-val"></span><span class="qk-sel-arr">▼</span>`;
    trigger.querySelector('.qk-sel-val').textContent = pick();
    const pop = document.createElement('div');
    pop.className = 'qk-sel-pop';
    [...sel.options].forEach(opt => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'qk-sel-opt' + (opt.selected ? ' sel' : '');
      b.textContent = opt.text;
      b.addEventListener('click', () => {
        sel.value = opt.value;
        pop.querySelectorAll('.qk-sel-opt').forEach(x => x.classList.remove('sel'));
        b.classList.add('sel');
        trigger.querySelector('.qk-sel-val').textContent = opt.text;
        wrap.classList.remove('open');
        sel.dispatchEvent(new Event('change'));
      });
      pop.appendChild(b);
    });
    trigger.addEventListener('click', (e) => {
      e.stopPropagation();
      document.querySelectorAll('.qk-sel.open').forEach(x => { if (x !== wrap) x.classList.remove('open'); });
      wrap.classList.toggle('open');
    });
    wrap.appendChild(trigger);
    wrap.appendChild(pop);
  };
  document.addEventListener('click', () => {
    document.querySelectorAll('.qk-sel.open').forEach(x => x.classList.remove('open'));
  });
  ['addrFilter', 'regSource', 'cfgMailSource'].forEach(id => {
    const s = document.getElementById(id);
    if (s) enhanceSelect(s);
  });
  /* ── 收件箱渲染增强：专业邮件客户端（列表 + 点击展开全文）── */
  const _esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const _timeStr = s => {
    if (!s) return '';
    try {
      const t = new Date(s);
      if (isNaN(t.getTime())) return '';
      const p = n => String(n).padStart(2, '0');
      return `${p(t.getMonth()+1)}-${p(t.getDate())} ${p(t.getHours())}:${p(t.getMinutes())}`;
    } catch(e) { return ''; }
  };
  const _avColor = name => {
    const n = (name || '?').split('').reduce((a,c) => a + c.charCodeAt(0), 0);
    const colors = ['#b6f36a','#6ec2f5','#a68ff0','#f5b544','#f5645a','#7bc96f','#f0b84a','#e06a5f'];
    return colors[n % colors.length];
  };
  const enhanceMails = () => {
    const box = $('drawMails');
    if (!box) return;
    // 用户已展开详情时不重建（防止 fetch 回调/重复触发把详情打回列表）
    const detail = document.getElementById('qkDetail');
    if (detail && detail.style.display === 'block') return;
    // 优先用已 fetch 的完整数据（subject/date/body）；否则从生产渲染的 .mail 提取
    const mails = [...box.querySelectorAll('.mail')];
    const dataArr = window.__qkMailData;
    if (!mails.length && !dataArr) return;
    const listHtml = (dataArr && dataArr.length ? dataArr : mails).map((it, i) => {
      const mail = it.querySelector ? it : null;
      const otpEl = mail ? mail.querySelector('.otp') : null;
      const mutedEl = mail ? mail.querySelector('.muted') : null;
      const txt = mutedEl ? mutedEl.textContent : '';
      const m = txt.match(/id=(\\S+)\\s*·\\s*from=(\\S+)\\s*·\\s*len=(\\d+)/);
      let from = dataArr ? (it.from || '') : (m ? m[2] : '');
      let otp = '';
      if (dataArr) otp = (it.otp || '');
      else if (otpEl) otp = (otpEl.textContent || '').replace(/^OTP:\\s*/i, '').trim();
      const subject = dataArr ? (it.subject || '(无主题)') : '(未加载主题)';
      const date = dataArr ? _timeStr(it.date) : '';
      const body = dataArr ? (it.body || '') : '';
      const at = from.lastIndexOf('@');
      const name = at > -1 ? from.slice(0, at) : (from || '?');
      const domain = at > -1 ? from.slice(at + 1) : 'duck.com';
      const av = name.slice(0, 2).toUpperCase();
      const avc = _avColor(name);
      return `<div class="qk-row ${i===0?'qk-row-new':''}" data-qk-i="${i}">
        <div class="qk-av" style="background:${avc}">${_esc(av)}</div>
        <div class="qk-main">
          <div class="qk-line1">
            <span class="qk-name">${_esc(name)}${domain ? ` <span class="qk-dom">@${_esc(domain)}</span>` : ''}</span>
            <span class="qk-date">${_esc(date)}</span>
          </div>
          <div class="qk-subj">${otp ? `<span class="qk-otptag">${_esc(otp)}</span>` : ''}${_esc(subject)}</div>
          <div class="qk-prev">${_esc(body.slice(0, 160))}</div>
        </div>
      </div>`;
    }).join('');
    box.innerHTML = `<div class="qk-list">${listHtml}</div>
      <div class="qk-detail" id="qkDetail" style="display:none">
        <button class="qk-back" onclick="window.__qkBack && window.__qkBack()">← 返回列表</button>
        <div class="qk-detail-head" id="qkDetailHead"></div>
        <div class="qk-detail-body" id="qkDetailBody"></div>
      </div>`;
    // 点击展开全文
    box.querySelectorAll('.qk-row').forEach(row => {
      row.addEventListener('click', () => {
        const i = +row.dataset.qkI;
        const data = window.__qkMailData && window.__qkMailData[i];
        if (!data) return;
        const otpEl2 = row.querySelector('.qk-otptag');
        const otp = otpEl2 ? otpEl2.textContent : '';
        const at2 = (data.from||'').lastIndexOf('@');
        const nm = at2 > -1 ? data.from.slice(0, at2) : (data.from || '未知');
        document.getElementById('qkDetailHead').innerHTML =
          `<div class="qk-dsubj">${_esc(data.subject || '(无主题)')}</div>
           <div class="qk-dmeta">${_esc(nm)} · ${_esc(_timeStr(data.date))} · ${data.raw_len||0} bytes${otp ? ` · OTP: <b>${_esc(otp)}</b>` : ''}</div>`;
        document.getElementById('qkDetailBody').textContent = data.body || '(无正文)';
        box.querySelector('.qk-list').style.display = 'none';
        document.getElementById('qkDetail').style.display = 'block';
      });
    });
    window.__qkBack = () => {
      document.getElementById('qkDetail').style.display = 'none';
      const l = box.querySelector('.qk-list'); if (l) l.style.display = 'block';
    };
    // 详情区滚动到顶部
    const dl = document.querySelector('.drawer .dl'); if (dl) dl.scrollTop = 0;
  };
  const mailsBox = $('drawMails');
  if (mailsBox) {
    // 常驻 observer：每次生产 inbox() 写入 .mail 都触发增强（不 disconnect）
    // 防重入：_enhancing 标志挡住 enhanceMails 内部 innerHTML 替换引起的递归
    let _enhancing = false;
    let _qkFetchSeq = 0;   // 请求序号：防快速切换地址时旧请求覆盖新数据
    const _observer = new MutationObserver(() => {
      if (_enhancing) return;
      if (!mailsBox.querySelector('.mail')) return;   // 只响应生产 inbox() 写入的 .mail
      _enhancing = true;
      window.__qkMailData = null;   // 清空旧地址缓存，避免换地址时短暂显示上一封
      try { enhanceMails(); } finally { _enhancing = false; }
      // 抽屉信息区加复制按钮：复制完整 duck 地址 / 绑定邮箱
      try {
        const dm = document.querySelector('.drawer .dm');
        const addr = $('drawTitle') ? $('drawTitle').textContent.trim() : '';
        if (dm && addr && !dm.querySelector('.qk-copyrow')) {
          const bind = dm.querySelector('b') ? dm.querySelector('b').textContent : '';
          const row = document.createElement('div');
          row.className = 'qk-copyrow';
          row.innerHTML = `<button class="qk-copy" data-copy="${_esc(addr)}" data-lbl="收件地址"><span class="qk-copylbl">收件地址</span>${_esc(addr)} ⧉</button>` +
                          (bind && bind !== '-' ? `<button class="qk-copy" data-copy="${_esc(bind)}" data-lbl="绑定邮箱"><span class="qk-copylbl">绑定邮箱</span>${_esc(bind)} ⧉</button>` : '');
          row.querySelectorAll('.qk-copy').forEach(b => b.addEventListener('click', () => {
            navigator.clipboard.writeText(b.dataset.copy).then(() => {
              const lbl = b.dataset.lbl;
              b.innerHTML = `<span class="qk-copylbl">${lbl}</span>已复制 ✓`;
              setTimeout(() => { b.innerHTML = `<span class="qk-copylbl">${lbl}</span>${_esc(b.dataset.copy)} ⧉`; }, 1200);
            });
          }));
          dm.appendChild(row);
        }
      } catch (e) {}
      // 生产 inbox() 渲染完成后再 fetch 本地址完整数据（补 subject/date/body）
      const addr = $('drawTitle') ? $('drawTitle').textContent.trim() : '';
      if (addr && addr.indexOf('@') > 0) {
        const mySeq = ++_qkFetchSeq;
        fetch(`/api/addresses/${encodeURIComponent(addr)}/inbox`).then(r => r.json()).then(d => {
          // 竞态保护：仅当仍是最新请求且抽屉标题还是该地址时才写入
          const curAddr = $('drawTitle') ? $('drawTitle').textContent.trim() : '';
          if (mySeq !== _qkFetchSeq || curAddr !== addr) return;
          if (d && d.ok && d.mails) {
            window.__qkMailData = d.mails;
            _enhancing = true;
            try { enhanceMails(); } finally { _enhancing = false; }
          }
        }).catch(()=>{});
      }
    });
    _observer.observe(mailsBox, { childList: true, subtree: true });
  }
  /* ── 导航入口 → 功能区滚动定位（A 方案入口实际带动）── */
  const findSec = (page, idx) => {
    const pg = document.getElementById('pg-' + page);
    if (!pg) return null;
    const secs = pg.querySelectorAll('.sec');
    for (const s of secs) {
      const hd = s.querySelector('.hd');
      if (hd && hd.querySelector('.idx') && hd.querySelector('.idx').textContent.trim() === idx) return s;
    }
    return null;
  };
  const goTab = (dataP) => {
    const tg = document.getElementById('pg-' + dataP);
    if (tg) tg.classList.add('on');
    document.querySelectorAll('.page').forEach(x => x.classList.remove('on'));
    if (tg) tg.classList.add('on');
    // 同步 tab 高亮：只高亮第一个匹配 tab（避免多个同页 tab 同时亮）
    document.querySelectorAll('.tab').forEach(x => x.classList.remove('on'));
    const firstTab = [...document.querySelectorAll('.tab')].find(x => x.dataset.p === dataP);
    if (firstTab) firstTab.classList.add('on');
  };
  /* 概览页快捷入口（qk-tile onclick 调用，需全局可见） */
  window.goTab = goTab;
  window.qkGo = (page, idx) => {
    setTimeout(() => {
      const sec = findSec(page, idx);
      const tg = document.getElementById('pg-' + page);
      if (sec) {
        sec.scrollIntoView({ behavior: 'smooth', block: 'center' });
        sec.style.boxShadow = '0 0 0 2px #b6f36a, 0 0 22px rgba(182,243,106,.45)';
        setTimeout(() => { sec.style.boxShadow = ''; }, 1600);
      } else if (tg) {
        tg.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    }, 380);
  };
  window.qkInboxTile = () => {
    setTimeout(() => {
      const poolPg = document.getElementById('pg-pool');
      if (poolPg && !poolPg.classList.contains('on')) {
        document.querySelectorAll('.page').forEach(x => x.classList.remove('on'));
        poolPg.classList.add('on');
        document.querySelectorAll('.tab').forEach(x => x.classList.remove('on'));
        const firstPoolTab = [...document.querySelectorAll('.tab')].find(x => x.dataset.p === 'pool');
        if (firstPoolTab) firstPoolTab.classList.add('on');
      }
      const firstAddrBtn = document.querySelector('#addrBody button[data-addr]');
      if (firstAddrBtn) {
        const sec2 = findSec('pool', 'L-01');
        if (sec2) sec2.scrollIntoView({ behavior: 'smooth', block: 'center' });
        const addr = firstAddrBtn.dataset.addr;
        setTimeout(() => { try { window.inbox(addr); } catch(e) { console.error(e); } }, 300);
      }
    }, 380);
  };
  const navMap = [
    { label: '概览',     page: 'overview', idx: null },
    { label: '子号池',   page: 'pool',     idx: null },
    { label: '子号',     page: 'pool',     idx: null },
    { label: '提号入口', page: 'pool',     idx: 'F-01' },
    { label: '提号',     page: 'pool',     idx: 'F-01' },
    { label: 'GPT',      page: 'pool',     idx: 'F-01' },
    { label: '母号池',   page: 'accounts', idx: 'L-03' },
    { label: '母号',     page: 'accounts', idx: 'L-03' },
    { label: '绑定邮箱', page: 'mailbox',  idx: 'L-02' },
    { label: '收件探测', page: 'mailbox',  idx: 'L-04' },
    { label: '收件箱',   page: 'pool',     idx: 'L-01', action: 'inbox' },
    { label: '产号任务', page: 'tasks',    idx: null },
    { label: '任务',     page: 'tasks',    idx: null },
    { label: '代理配置', page: 'config',   idx: 'C-04' },
    { label: '设置',     page: 'config',   idx: null }
  ];
  document.querySelectorAll('.tab').forEach(t => {
    t.addEventListener('click', () => {
      const label = (t.textContent || '').trim();
      // 精确匹配优先，其次按标签长度降序做子串匹配（防「子号池/子号」误命中）
      let hit = navMap.find(n => n.label === label);
      if (!hit) {
        const cands = navMap.filter(n => label.indexOf(n.label) !== -1);
        hit = cands.sort((a,b) => b.label.length - a.label.length)[0];
      }
      if (!hit) return;
      const page = hit.page;
      const tg = document.getElementById('pg-' + page);
      setTimeout(() => {
        const sec = findSec(page, hit.idx);
        if (hit.action === 'inbox') {
          // 真收件箱：切到 pool 页，从地址表第一行拿地址，调用生产 inbox(addr) 打开抽屉
          const poolPg = document.getElementById('pg-pool');
          if (poolPg && !poolPg.classList.contains('on')) {
            document.querySelectorAll('.page').forEach(x => x.classList.remove('on'));
            poolPg.classList.add('on');
          }
          const firstAddrBtn = document.querySelector('#addrBody button[data-addr]');
          const sec2 = findSec('pool', 'L-01');
          if (firstAddrBtn && sec2) {
            sec2.scrollIntoView({ behavior: 'smooth', block: 'center' });
            const addr = firstAddrBtn.dataset.addr;
            setTimeout(() => { try { window.inbox(addr); } catch(e) { console.error(e); } }, 300);
          } else if (sec2) {
            sec2.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
          return;
        }
        if (sec) {
          sec.scrollIntoView({ behavior: 'smooth', block: 'center' });
          sec.style.boxShadow = '0 0 0 2px #b6f36a, 0 0 22px rgba(182,243,106,.45)';
          setTimeout(() => { sec.style.boxShadow = ''; }, 1600);
        } else if (tg) {
          tg.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
      }, 350);
    }, true);
  });
  window.addEventListener('load', () => { sync(); bindTotal(); injectClearButtons(); });
  document.addEventListener('DOMContentLoaded', injectClearButtons);
  setInterval(injectClearButtons, 2000);
})();

/* ── SYNC 心跳指示（gemini 优化，v4.1）── */
(function(){
  try {
    const tb = document.querySelector('.topbar');
    if (!tb) return;
    const el = document.createElement('span');
    el.className = 'qk-sync';
    el.innerHTML = '<span class="qk-sync-dot"></span><span class="qk-sync-t">SYNC 5s</span>';
    tb.appendChild(el);
    setInterval(() => {
      const d = el.querySelector('.qk-sync-dot');
      if (d) { d.classList.remove('on'); void d.offsetWidth; d.classList.add('on'); }
    }, 5000);
  } catch (e) { /* 心跳失败不影响主流程 */ }
})();
'''
html = html.replace('</script>\n</body>', enhance + '</script>\n</body>', 1)
if 'QuackDeck 增强' not in html or 'qkClearAddr' not in html:
    raise SystemExit('merge: 增强 JS 注入失败（未找到 </script></body> 锚点）')

# 2026-10-09（组2 merge）：原子写 + utf-8（防半截 HTML / 非 UTF-8 locale 乱码）；
# 临时文件名带 PID 防并发构建互相覆盖
tmp_out = f'{OUT}.{os.getpid()}.tmp'
with open(tmp_out, 'w', encoding='utf-8') as f:
    f.write(html)
    f.flush()
    os.fsync(f.fileno())
os.replace(tmp_out, OUT)
print(f'生成 {OUT}: {len(html)} chars')

# ── 5. 验证 ──
with open(OUT, encoding='utf-8') as f:
    new = f.read()
ja = re.search(r'<script>(.*?)</script>', src, re.S).group(1)
jb = re.search(r'<script>(.*?)</script>', new, re.S).group(1)
print(f'生产 script 完整保留: {ja in new}')
for pid in ['kpiAcct','kpiAddr','kpiFree','kpiBind','kpiDomain','nAddr','nAcct','nBind','qkCmd','boundDomain','stAcct','stAddr','stFree','addrBody','acctBody','bindBody']:
    assert f'id="{pid}"' in new, f'缺失 {pid}'
print('关键 ID 全部存在')
print('script 前导不变:', jb[:50] == ja[:50])