# DDG 本地地址管理

当前 `main` 用于维护已有的本地地址档案，支持搜索、互斥状态筛选、分页、标签和备注编辑、手动用途标记与批量软删除。小屏设备使用卡片布局。网络自动化、任务、外部邮箱和导入导出入口已停用。

母邮箱与子邮箱页面均可按渠道和绑定域名清理本地档案，也可指定单个母账号。预览确认后跨页生效，支持按批次恢复。操作不会删除外部邮件。[查看清理范围和恢复方法](ADMIN-ONLY.zh-CN.md#按渠道和绑定域名清理档案)。

**[安装、旧库准备、备份与回滚说明](ADMIN-ONLY.zh-CN.md)**

- 首次使用请显式指定档案路径。网页不会自动建库，路径错误、缺少必要字段或配置损坏时健康检查返回 503。
- 更新已有服务时请同步程序文件和`admin_storage.py`、`mailbox_cleanup.py` 及页面。旧库请先在副本上验证。停服后，`--prepare-db` 会创建并校验备份，补齐管理字段及列表索引。
- `deploy.sh` 仅检查已运行的本机 systemd 服务。管理员口令不应写入代码、命令行或 URL。

<details>
<summary>历史版本资料（不适用于当前管理版，请勿照此部署）</summary>

# DDG 邮箱池 (duck_pool)

> 本地地址管理版请先读 [加固版范围与离线验证](ADMIN-ONLY.zh-CN.md)。下文保留的是原项目历史说明，不是当前管理版的部署指南。

DDG (duck.com) 邮箱批量注册 + 接码池。注册 DDG 账号，通过绑定邮箱（CF Worker / Outlook / Hotmail / iCloud 隐藏邮箱）接收验证码，生成 `username@duck.com` 地址供 GPT Outlook Register 面板绑定收信。

## 文件清单

| 文件 | 说明 |
|---|---|
| `duck_pool.py` | 核心库：DDG 注册、鸭子验证码识别（视觉模型 + KB 知识库）、CF/Outlook/Hotmail/iCloud 收发信、母号指纹绑定 |
| `duck_webui.py` | WebUI 服务 (FastAPI, 端口 5910)：账号/地址/任务/配置/提号/号池 API |
| `duck_webui.html` | 前端页面（配置、代理池管理、任务、收件箱抽屉、Hotmail/iCloud 台账） |
| `plus_register_batch.py` | Outlook +tag 分裂母号 / 正式别名注册批量脚本 |
| `chain_proxy.py` | 本地 SOCKS5 链式转发器（本机→境外节点→住宅出口） |
| `harvest_captcha.py` | 验证码主动收割器（触发挑战不创建账号，攒训练样本） |
| `label_samples.py` | 用视觉模型批量标注样本工具 |
| `probe_proxies.py` | 出口可用性探测（dry_run 不耗配额） |
| `import_to_panel.py` | 把注册成功的 duck 账号导入 GPT Outlook Register 面板 registered 表 |
| `README.md` | 本说明 |

## 依赖

```bash
pip install fastapi uvicorn pydantic curl_cffi pyyaml requests
```

`curl_cffi` 用于 socks5h 代理请求（DDG 注册必须走代理，且提供真实 Chrome TLS 指纹 impersonate）；`pyyaml` 读视觉识别服务凭据。`requests` 用于 CF Worker / iCloud relay 收发信。

视觉识别服务（鸭子验证码判定）的 `base` / `model` / `api_key` 可在 `duck_webui.json` 的 `vision` 字段配置；留空则使用代码内置默认（可用任意 OpenAI 兼容视觉接口，或自建本地模型服务）。

## 启动

```bash
python3 duck_webui.py --host :: --port 5910 --no-browser
```

首次启动自动生成 `duck_webui.json`（默认配置）和 `duck_pool.db`（SQLite）。

systemd 示例（`/etc/systemd/system/duck-mail-pool-webui.service`）：

```ini
[Unit]
Description=DDG Mail Pool WebUI
After=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/duck_pool
ExecStart=/usr/bin/python3 /root/duck_pool/duck_webui.py --host :: --port 5910 --no-browser
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## 邮箱源（四源：cf / outlook / hotmail / icloud）

2026-09-27 起取消 fmail / Temp-Mail 公共临时邮箱源（临时域被 DDG/OpenAI 端信誉差、易拒发），改为：

| mail_source | 绑定邮箱 | 收信通道 |
|---|---|---|
| `cf` | CF Worker 自建域（自有域，可配置） | `/admin/mails` API |
| `outlook` | Outlook 号池（outlook.com/live.com/msn.com） | 微软 OAuth + Graph/IMAP XOAUTH2 |
| `hotmail` | Hotmail 号池（hotmail.com 等专属域） | 与 outlook 共用微软通道（按域名隔离） |
| `icloud` | iCloud 隐藏邮箱（alias@icloud.com + relay_url） | 中转站取件（relay JSON/HTML 通用解析） |

### 号池导入格式
- **Outlook/Hotmail**：每行 `email----password----client_id----refresh_token`
- **iCloud 隐藏邮箱**：每行 `alias@icloud.com----https://relay.example/messages/TOKEN/alias%40icloud.com`（relay_url 是敏感凭据，UI/API 永不回显）
- 面板「绑定主邮箱」页有对应导入框 + 台账 + 测活/预检 + 重置失败 + 软禁用

### 母号指纹绑定（2026-09-27）
- `accounts.fingerprint` 列保存母号注册时实际 TLS 指纹（`_HTTP(proxy, imp=None)` 支持固定指纹）
- 子号生成/测活产号链路**复用母号注册指纹**（一号一指纹），消除注册/产号指纹漂移
- 老号 fingerprint 为空 = 历史未知，产号回退随机（兼容）

## 验证码识别（鸭子二分类）

挑战流程：signup 返回 `401 rc` → 下载 9 张 tile → 视觉模型判定每张是否有鸭子 → 提交 ca（按 tile 原始顺序）。

- 识别默认 **视觉模型双票**（`solve_captcha` 内可改模型）
- **tid 知识库**（`samples/tid_kb.json`）：每个 tile id 跨挑战累积投票；挑战通过（DDG 接受答案）后 `mark_captcha_ok` 回灌真值（权重 +5），KB 命中直接判定不调模型——越跑越准、越省调用
- **产号成功率关键修复**（都在这版）：
  - ca 必须按 `cp` 原始 tile 顺序重建（并发完成顺序 ≠ tile 顺序，DDG 按序校验）
  - tiles 用主 http 串行下载（独立 session 会换住宅 IP → 挑战会话被打断 → `signup_timing_notfound`）
  - prompt 放宽鸭子定义（真实鸭/橡皮鸭/局部/吉祥物都算，鹅/天鹅/鸡不算）+ 只答 1/0；解析容错（`_parse_duck_ans`）
  - ca 为空时禁止裸 signup（会触发 timing_notfound），直接放弃换重试
  - 挑战重试按 DDG 实时 `ar` 收敛；dry_run 网络错误重建 session 重试一次
- 样本收集：每次挑战自动落盘 `samples/<cp_md5>/`（9 tile + labels.json），挑战通过标 `verified_ok=true`

## 代理与白名单

- 代理池 `proxies` 支持 `never_disable: true` 白名单字段：白名单代理失败**不禁用**（住宅链每次连接换 IP，失败不代表出口死，靠重试撞干净 IP）
- **手动「立即检测」会测白名单代理但只报状态不禁用**（与每小时 `_proxy_loop` 巡检策略不同：巡检跳过白名单不测）；并行检测（≤10 workers）+ 返回逐行 `{url, ok, latency_ms, ip, error}` + 出口 IP/国家展示
- 产号任务每名额最多重试 3 次（每次重新注册 = 新连接新 IP）
- 注册数量 `count` 无上限（并发受 `concurrency` 配置限制）

## 链式住宅出口（chain_proxy.py）

```bash
python3 chain_proxy.py --listen-port 1099 --hop1 127.0.0.1:1080
```

监听本地 SOCKS5，内部自动两级链：本机 → 境外节点 → 住宅代理（每次新连接换住宅 IP）。把 `socks5://127.0.0.1:1099` 加进代理池即可用。住宅代理凭据写在文件顶部（`UP_USER`/`UP_PASS`）。DDG 注册必须走这种境外住宅出口（国内直连被墙 + 机房 IP 被限号）。

## 收割训练样本（harvest_captcha.py）

```bash
python3 harvest_captcha.py --proxy socks5://127.0.0.1:1099 --rounds 50 --sleep 8
```

原理：signup 返回 401 rc 时账号**未创建、不耗配额**，只有提交正确 ca 才 created。收割器反复触发挑战 → 下载 9 tiles → 视觉模型标注 → 落盘 → 故意不提交 → 换 user 继续。每轮新住宅 IP，DDG 几乎无感。攒的数据可直接喂 KB/训分类器。

## 配置 (duck_webui.json)

- `cf_api_url` / `cf_admin_token` / `cf_domain` / `cf_proxy`：CF 邮箱转发 Worker 地址、管理 token、绑定域名、访问 Worker 的代理
- `proxies`：代理池对象列表，每项 `{url, enabled, never_disable?, disabled_until, fail_reason, ...}`
- `concurrency`：注册并发（默认 3）
- `mail_source` / `mail_sources_enabled`：当前默认邮箱源（cf/outlook/hotmail/icloud）+ 四源开关
- `extract_token`：提号 API 访问令牌
- `auto_supply` / `supply_min` / `supply_target` / `supply_interval`：自动补货
- `prod_enabled` / `prod_interval` / `prod_count`：定时产号

## 提号 API

```bash
curl "http://127.0.0.1:5910/api/extract?count=10&token=你的token"
```

返回未用地址（事务 + 条件更新防超卖），GPT Outlook Register 面板 duck 源用它批量提号。

## 主要 API

- `GET /api/config` / `POST /api/config`：读/改配置（保存不会覆盖 proxies）
- `GET /api/proxies`：代理池列表 + 可用出口；`POST /api/proxies` 添加；`POST /api/proxies/check` 检测（并行+逐行结果）；`POST /api/proxies/disable` 禁用（白名单跳过）；`DELETE /api/proxies` 删除（不存在 404）
- `POST /api/register`：注册任务 `{count, mail_source:"cf"}`（count 无上限）
- `POST /api/addresses/generate`：生成地址（1-200）
- `POST /api/addresses/delete` / `POST /api/addresses/clear_unused`：软删地址（仅未用，已消费保护）
- `GET /api/accounts` / `GET /api/addresses` / `GET /api/tasks` / `GET /api/supply`
- `GET /api/inbox/{address}`：收件箱（接码 OTP；fmail/tempmail 历史绑定返回 410 已下线）
- `GET /api/bind-mailboxes`：绑定邮箱台账；`POST /api/bind-mailboxes/clear {source}`：按来源软禁（cf/outlook/hotmail/icloud/空=全部）
- `POST /api/hotmail/import` / `GET /api/hotmail/accounts` / `POST /api/hotmail/check` / `POST /api/hotmail/reset_failed`
- `POST /api/icloud/import` / `GET /api/icloud/accounts` / `POST /api/icloud/check` / `POST /api/icloud/reset_failed`（relay_url 永不回显）

## 注意

- 运行目录下的 `duck_webui.json`（含 CF token/代理凭据）、`duck_pool.db`（账号 access_token + iCloud relay_url）、`samples/`（含 tid_kb.json）是运行数据，未包含在本源码包中；部署时自行生成。
- 本包不含 `*.bak.*` 备份文件。

## 训练数据集（samples_train/）

`build_train.py` 从运行样本库生成去重训练集（分享包里自带一份）：

- `tiles/<tid>.jpg`：每唯一 tile 一张图（355 张，其中 346 张来自挑战通过=DDG 亲自验证的真值批次）
- `labels.csv`：`tid,label(0/1),verified` 三列标注
- `kb.json`：tid 判定知识库（跨挑战投票累计 + 真值高权重）

运行中自动落盘：每次鸭子验证码挑战写入 `samples/<cp_md5>/`（9 tile + labels.json，挑战通过标 verified_ok）。攒够后可用 `build_train.py` 重新导出训练集，或直接喂 KB。

## GPT 已用标记同步（sync_gpt_used.py）

从 GPT Outlook Register 面板 DB 同步"已注册 GPT 的 duck 邮箱"到接码池标记（gpt_registered），脚本顶部 `PANEL_DB`/`DUCK_DB` 换成自己的路径，配 cron 每 30 分钟跑一次。

</details>
