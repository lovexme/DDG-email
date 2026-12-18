# 本地地址管理

管理程序只监听回环地址，默认使用 `127.0.0.1:5910`。仅管理已有档案，不读取真实邮件或验证码。外部任务、在线配置写入和导入导出接口已停用。两个旧附加服务仅保留状态响应，历史独立脚本不属于本部署。

## 使用与升级

- 管理员用户名固定为 `admin`。通过受保护的环境变量提供至少 24 字符的 `DDG_ADMIN_PASSWORD`。不要把口令提交到仓库、放在 URL 或经远程明文链路传送。
- `DDG_DB_PATH` 指定 SQLite 主文件。未设置时，网页默认查找程序目录内的 `duck_pool.db`。所有网页读写都要求数据库已存在且结构兼容，路径不正确不会生成空库。
- 地址、账号和备注支持逗号分隔的多关键词查询。百分号与下划线按普通字符处理。标签按完整项目匹配，支持中文和中英文逗号，忽略大小写和两侧空白。
- 编辑时会回填标签与备注。遇到并发修改，先复制未保存的输入，再刷新核对。API 省略字段表示保留，显式空字符串表示清空。可传入 `expected_tags` 和 `expected_note` 检查旧值。
- 仅未用地址可以标记或软删除。已删除记录通过“已删除”筛选查看，保留原备注，页面只读。没有在线撤销。批量写入中途异常会整批回滚，已用或不存在的条目按跳过计数。

## 本机准备

使用专用普通用户和受保护的本地目录。以下命令在项目根目录执行，测试环境为 Python 3.12。管理程序不自动读取 `.env`。先确认路径与目标服务实际使用的数据库一致，避免把空库当作旧库。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install fastapi uvicorn
umask 077
export DDG_DB_PATH="$HOME/.local/share/ddg-email/duck_pool.db"
mkdir -p "$(dirname "$DDG_DB_PATH")"
```

### 已有档案

先停止所有使用该库的进程，并保留独立的可恢复备份。首次升级请在副本上验证。以下命令要求已有数据库，自动在同目录生成唯一的 `.bak` 文件，使用 SQLite 备份接口并执行 `quick_check`。请确认空间充足。

```sh
.venv/bin/python duck_webui.py --prepare-db
```

准备工作会检查主键及必要字段，按需补齐 `accounts.status`、`addresses.tags`，建立排序和未用地址索引并更新统计信息。不兼容的旧库会被拒绝。已包含管理字段的库可直接打开，建议离线准备以获得索引优化。旧版 `duck_webui.json` 如仍存在，必须可读取且格式有效。它不是管理员口令文件。

### 首次创建空档案

仅适用于明确需要空档案的情况。当前页面没有导入或添加入口。运行 `.venv/bin/python duck_webui.py --init-db` 只建本地管理表，目标文件已存在时退出。两个维护命令都要求显式指定 `DDG_DB_PATH`，执行完毕不会启动服务。

### 手动运行

在 Bash 中交互输入管理员口令。服务启动后，在本机打开 [管理页面](http://127.0.0.1:5910/)。

```bash
read -rs -p '管理员口令 ' DDG_ADMIN_PASSWORD
export DDG_ADMIN_PASSWORD
.venv/bin/python duck_webui.py --host 127.0.0.1 --port 5910
```

## systemd 部署

仓库提供 `duck-mail-pool-webui.service` 示例。约定程序和虚拟环境位于 `/opt/DDG-email`，数据文件位于 `/var/lib/ddg-email/duck_pool.db`。该服务使用动态用户和私有状态目录。请在离线准备后将核对过的档案放入服务可写的状态目录，确保数据库仅对服务用户可读写，目录权限为 0700，文件权限为 0600。不要把手动运行示例中的用户主目录路径用于该服务。

1. 将程序、`admin_storage.py`、页面和依赖同步至安装目录。将服务单元安装到 `/etc/systemd/system/`。
2. 创建仅 root 可读写的 `/etc/ddg-email/admin.env`，只填写 `.env.example` 顶部的两项，并核对路径。默认直接使用服务单元中的数据库路径也可以。
3. 执行 `systemctl daemon-reload`，确认状态目录和数据库已经就位后启动 `systemctl start duck-mail-pool-webui.service`。
4. 使用 `bash deploy.sh` 检查本机默认服务。它不会安装、重启、建库或迁移。自定义端口应另行检查对应的 `/api/health`。缺少口令、无有效配置、路径权限异常或结构不兼容时返回 503。就绪检查不执行数据库写入，也不能替代备份恢复验证。

## 回滚与验证

保留对应版本的程序和备份，备份同样含私人数据。停止所有写入后，先把备份复制到新的受保护目录，使用独立路径检查 SQLite 完整性、账号数、地址数和抽样备注。确认无误再切换数据库和匹配的程序版本。不要将旧的 WAL 或 SHM 文件与恢复后的主文件混用。回滚会丢失备份之后的变更，应先保留当前库副本。

离线回归使用临时数据库、合成数据和进程内 HTTP 客户端。测试额外依赖 httpx 与 Node.js。

```sh
.venv/bin/python -m pip install httpx
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest discover -s tests -v
node --test tests/*.test.cjs
bash -n deploy.sh
```
