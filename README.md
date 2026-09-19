# DDG 邮箱池 (duck_pool)

DDG (duck.com) 邮箱批量注册 + 接码池。注册 DDG 账号，通过 Cloudflare Worker 邮箱转发接收验证码，生成 `username@duck.com` 地址供接码/注册平台绑定收信。

## 功能

- **DDG 母号批量注册**：纯 API 注册，无需打开浏览器；鸭子验证码（9 tile 二分类）走视觉模型 + tid 知识库，挑战通过后回灌真值自动提升命中率
- **子号（@duck.com 私密地址）生成**：单母号每日子号上限 20 个（实测，`DAILY_ADDR_LIMIT`）；撞 403 自动标记冷却到次日
- **绑定主邮箱多方案**：cf（CF Worker 自建域名）/ outlook（号池 +别名）/ tempmail（反代）/ fmail（公共临时邮箱）
- **WebUI 面板**：子号邮箱池 / DDG 母号 / 绑定主邮箱三页管理、任务中心（注册、产号、+tag 分裂）、代理池管理、提号接口、收件箱抽屉、批量导入
- **+tag 分裂**：outlook 基底号 `base+tag@outlook.com` 复用一份凭据分裂多个绑定地址

## 文件清单

| 文件 | 说明 |
|---|---|
| `duck_pool.py` | 核心库：DDG 注册、鸭子验证码识别（视觉模型 + KB）、CF 收发信、Outlook/fmail/tempmail 收信 |
| `duck_webui.py` | WebUI 服务 (FastAPI, 端口 5910)：账号/地址/任务/配置/提号 API |
| `duck_webui.html` | 前端页面（配置、代理池管理、任务、收件箱抽屉） |
| `chain_proxy.py` | 本地 SOCKS5 链式转发器（本机出口 → 住宅代理），供注册走住宅 IP |
| `outlook_fetch_server.py` | 统一 Outlook 收信服务（FastAPI, 端口 2553，仅绑定 127.0.0.1）：所有注册方案经它收信，Graph refresh_token 单点刷新/缓存/原子回写，避免并发互踩 401 |
| `plus_register_batch.py` | 批量 +别名(outlook) 注册 DDG 母号脚本 |
| `plus_tag_batch.py` | 对全部未分裂 done 基底批量跑 +tag 分裂脚本 |
| `sync_gpt_used.py` | 从 GPT 注册面板 DB 同步已使用子号标记 |
| `samples/tid_kb.json` | 验证码 tile 知识库（tid 哈希 → 投票，无图片无密钥） |
| `deploy.sh` | 一键部署脚本（生成 .env → 校验占位符 → 装依赖 → 启动） |
| `.env.example` | 环境变量模板（复制为 .env 并填写） |
| `duck-mail-pool-webui.service` | systemd unit 示例（5910 面板） |
| `outlook-fetch-server.service.example` | systemd unit 示例（2553 统一收信服务） |

## 界面预览

**01 子号邮箱池**（提号 / 定时产号 / 生成地址 / 批量导入 / 反向别名）

![子号邮箱池](screenshots/01-addr-pool.png)

**02 DDG 母号**（批量注册 / 母号台账）

![DDG 母号](screenshots/02-accounts.png)

**03 主账号邮箱**（绑定邮箱方案 / Outlook 号池 / +tag 分裂）

![主账号邮箱](screenshots/03-mailbox.png)

**04 任务中心**（注册 / 产号 / +tag 任务进度与日志）

![任务中心](screenshots/04-tasks.png)

**05 配置**（邮箱方案 / 自动供给 / 代理池）

![配置](screenshots/05-config.png)

> 截图已打码（统计数据/真实地址/域名已模糊处理）。

## 部署

```bash
git clone <repo> && cd DDG-email
sudo bash deploy.sh          # 首次运行生成 .env 后退出
vim .env                     # 填入视觉网关/CF Worker/住宅代理等配置
sudo bash deploy.sh          # 校验通过后启动
```

依赖：`pip install fastapi uvicorn pydantic curl_cffi pyyaml requests`

首次启动自动生成 `duck_webui.json`（运行时配置）和 `duck_pool.db`（SQLite）。

## 环境变量

见 `.env.example`，关键项：

- `DDG_VISION_BASE / DDG_VISION_API_KEY / DDG_VISION_MODEL`：视觉识别网关（OpenAI 兼容 /v1），鸭子二分类模型
- `DDG_CF_API_URL / DDG_CF_ADMIN_TOKEN / DDG_CF_DOMAIN`：CF Worker 临时邮箱（绑定主邮箱源 cf）
- `DDG_CHAIN_*`：chain_proxy.py 的住宅代理凭据
- `GPT_PANEL_DB`：sync_gpt_used.py 用（可选）

## 验证码识别（鸭子二分类）

挑战流程：signup 返回 `401 rc` → 下载 9 张 tile → 视觉模型判定每张是否有鸭子 → 提交 ca（按 tile 原始顺序）。

- 识别协议：每 tile 主模型双票取多数（温度 0）；主模型失败走 fallback 列表
- **tid 知识库**（`samples/tid_kb.json`）：每个 tile id 跨挑战累积投票；挑战通过（DDG 接受答案）后 `mark_captcha_ok` 回灌真值（权重 +5），KB 命中直接判定不调模型——越跑越准、越省调用
- KB 命中率高的时段产号快（0 次视觉调用），新 tile 比例高的时段需等待视觉网关响应（单张可 30-60s，属正常负载）

## 产号链路要点

- 代理池：注册必须走住宅链（每连接换 IP）绕开 DDG 按出口 IP 的每日注册配额；`chain_proxy.py` 提供链式转发
- 每出口 IP 每日 1 个母号注册（`signup_quota_reached_daily`）——固定 IP 出口一天最多 N 个母号，rotating 住宅链可连续注册
- 确认信延迟 3-4 分钟，OTP 超时必须 ≥300s
- 注册成功入库才算成功：signup `200 created` 只是 DDG 侧建号，还要等确认信 → verify → dashboard 拿 access_token → 入库

## 统一 Outlook 收信服务（outlook_fetch_server.py）

多注册方案（GPT 面板、z.ai 批量、其他）共用同一批 Outlook 号收 OTP/验证信时，若各自直读 `outlook_accounts` 凭据并发刷新 Graph refresh_token，会因微软滚动轮换机制互相作废（一边 401 收不到信），同时高频打开 duck_pool.db 会触发 SQLite 锁冲突。`outlook_fetch_server.py` 把收信收敛为单点：

- **集中刷新**：所有 Graph refresh_token 只在本服务进程内刷新，per-base 邮箱互斥锁 + access_token 缓存（expires_in - 90s 裕量）
- **原子回写**：轮换后的新 refresh_token 通过 CAS（`WHERE refresh_token=旧值`）写回 `outlook_accounts`，重启不丢最新 token
- **单飞去重**：同 base+target 并发请求共享同一轮询结果，不重复长轮询
- **429 退避**：Graph 限流读 Retry-After 退避，不静默丢 OTP
- **安全**：仅绑定 127.0.0.1，独立 key（`OUTLOOK_FETCH_KEY` 或自动生成），不返回/不接受任何凭据字段

```bash
pip install fastapi uvicorn
# 或 systemd：复制 outlook-fetch-server.service.example 并改 DUCK_POOL_DB 路径
python3 outlook_fetch_server.py 2553
```

调用方式：`POST http://127.0.0.1:2553/v1/fetch`，请求 `{email: "base+tag@outlook.com", want_username?, timeout?, issued_after?, sender_domains?}`，header 带 `x-fetch-key`；成功返回 `{ok:true, token, preview, mailbox, target_email}`，超时 408 / 无账号 404 / Graph 失败 502。

> 消费方（GPT 面板 duck.py / z.ai 收信脚本）应改为只调此 HTTP 接口，不再直读 duck_pool.db 凭据与 Graph token，否则竞争依旧。

## 常见错误

| 错误 | 含义 | 处理 |
|---|---|---|
| `signup_quota_reached_daily` | 出口 IP 当日注册配额耗尽 | 换干净 IP / 住宅链 |
| `registration_disallowed` | OpenAI 侧拒绝 IP（GPT 面板场景） | 换代理 |
| `unsupported_email` | 域名被拉黑 | 换邮箱域名 |
| `mail_timeout` | 确认信超时（3-4 分钟 300s） | 换 IP + 换新 user 重试，单号上限 4 轮 |
| OTP 提取不到 | 确认信链接格式已变动 | 匹配 `(?:verify\?\|/email/login\?)otp=([a-z0-9-]+)&(?:amp;)?user=` 前先 `html.unescape` |

## 免责声明

本项目仅用于学习与研究个人数据自动化。请遵守 DuckDuckGo 服务条款与当地法律法规；批量注册/接码可能违反目标平台政策，使用者自行承担风险。