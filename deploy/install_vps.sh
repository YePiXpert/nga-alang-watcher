#!/usr/bin/env bash
set -euo pipefail

# 从本地已上传目录安装（适合离线或已通过 scp 上传源码的场景）
# 在线部署建议直接使用 deploy/install.sh

APP_DIR="/opt/nga-alang-watcher"
SERVICE_NAME="nga-alang-watcher"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "请使用 root 权限运行，例如：sudo bash deploy/install_vps.sh"
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "未检测到 python3，请先安装 Python 3.9+（例如：apt update && apt install -y python3）"
  exit 1
fi

PYTHON_BIN="$(command -v python3)"
echo "检测到 Python: $(${PYTHON_BIN} --version)"

mkdir -p "${APP_DIR}/logs"
for item in core server watcher.py web_ui.py sentinel.py screener.py config.example.json; do
  if [[ -e "${SRC_DIR}/${item}" ]]; then
    rm -rf "${APP_DIR:?}/${item}"
    cp -a "${SRC_DIR}/${item}" "${APP_DIR}/${item}"
  fi
done
if [[ -f "${SRC_DIR}/state.json" && ! -f "${APP_DIR}/state.json" ]]; then
  cp -f "${SRC_DIR}/state.json" "${APP_DIR}/state.json"
fi
if [[ -f "${SRC_DIR}/config.json" && ! -f "${APP_DIR}/config.json" ]]; then
  cp -f "${SRC_DIR}/config.json" "${APP_DIR}/config.json"
fi

read -r -p "请输入 Web 后台监听端口 [默认 8765]: " WEB_PORT
WEB_PORT="${WEB_PORT:-8765}"

read -r -s -p "请设置 Web 后台登录密码（至少 6 位，留空则沿用现有/自动生成）: " WEB_PASSWORD
echo ""

"${PYTHON_BIN}" - "${APP_DIR}" "${WEB_PORT}" "${WEB_PASSWORD}" <<'PY'
import secrets
import sys
from pathlib import Path

app_dir = Path(sys.argv[1])
sys.path.insert(0, str(app_dir))
import watcher  # noqa: E402

port = int(sys.argv[2])
pw = sys.argv[3].strip()
cfg_path = app_dir / "config.json"
cfg = watcher.load_config(cfg_path) if cfg_path.exists() else watcher.default_config()

cfg.setdefault("notify", {})["windows_toast"] = False
cfg["notify"]["sound_alert"] = False

web = cfg.setdefault("web", {})
web["host"] = "0.0.0.0"
web["port"] = port
web.setdefault("auto_start", True)
if pw:
    web["password"] = pw
elif not str(web.get("password", "")).strip():
    web["password"] = secrets.token_urlsafe(12)

watcher.save_config(cfg_path, cfg)
print(f"配置已就绪 -> 端口: {port} | 后台登录密码: {web['password']}")
PY

chmod 600 "${APP_DIR}/config.json"

cat >/etc/systemd/system/${SERVICE_NAME}.service <<EOF
[Unit]
Description=NGA -Alang- High-Frequency Watcher & Web Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
ExecStart=${PYTHON_BIN} ${APP_DIR}/web_ui.py --config ${APP_DIR}/config.json
Restart=always
RestartSec=5
TimeoutStopSec=15
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}"
systemctl restart "${SERVICE_NAME}"

echo ""
echo "================ 部署完成 ================"
echo "服务状态查询：systemctl status ${SERVICE_NAME}"
echo "实时日志查看：journalctl -u ${SERVICE_NAME} -f"
echo "网页后台地址：http://<你的VPS公网IP>:${WEB_PORT}"
echo "防火墙提醒：如无法访问，请在云厂商安全组及系统防火墙放行 TCP ${WEB_PORT} 端口。"
echo "测试连通性：python3 ${APP_DIR}/watcher.py --show-latest"
echo "=========================================="
