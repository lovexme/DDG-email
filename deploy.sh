#!/usr/bin/env bash
# DDG 邮箱池一键部署脚本
# 用法: sudo bash deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

PY=python3
PORT=5910

echo "==> [1/4] 检查环境变量文件 .env"
if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "已生成 .env（权限 600）。请先编辑 .env 填入你的配置，再重新运行本脚本。"
  exit 0
fi

while IFS='=' read -r key template_value; do
  case "$key" in ''|\#*) continue ;; esac
  value=$(grep -E "^${key}=" .env | tail -n 1 | cut -d= -f2-)
  if [ -z "$value" ] || printf '%s' "$value" | grep -qE 'REPLACE_WITH_|YOUR_|YOUR-CF|YOUR-VISION|\[REDACTED_'; then
    echo "!! .env 的必填项 ${key} 未填写或仍为占位符，拒绝启动。"
    exit 1
  fi
done < <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' .env.example)

echo "==> [2/4] 安装 Python 依赖"
$PY -m pip install -q --upgrade pip
$PY -m pip install -q fastapi uvicorn pydantic curl_cffi pyyaml requests

echo "==> [3/4] 语法自检"
$PY -m py_compile duck_pool.py duck_webui.py chain_proxy.py plus_register_batch.py plus_tag_batch.py sync_gpt_used.py

echo "==> [4/4] 启动 WebUI（端口 ${PORT}）"
if [ -f /etc/systemd/system/duck-mail-pool-webui.service ]; then
  echo "检测到已有 systemd 服务，使用 systemctl 管理"
  systemctl daemon-reload
  systemctl enable duck-mail-pool-webui
  systemctl restart duck-mail-pool-webui
  systemctl --no-pager status duck-mail-pool-webui | head -8
else
  echo "提示：可安装 systemd 服务（见 duck-mail-pool-webui.service），或直接前台运行："
  echo "  $PY duck_webui.py --host :: --port ${PORT} --no-browser"
  nohup $PY duck_webui.py --host :: --port ${PORT} --no-browser > webui.log 2>&1 &
  echo "WebUI 已后台启动，日志: webui.log"
fi

sleep 2
echo "==> 完成。访问 http://<服务器IP>:${PORT}"
