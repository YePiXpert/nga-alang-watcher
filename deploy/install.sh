#!/usr/bin/env bash
set -euo pipefail

# NGA -阿狼- 发言高频监控 VPS 一键安装 / 无损升级脚本
# 适用：Ubuntu / Debian / CentOS / Rocky / AlmaLinux (systemd)
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/YePiXpert/nga-alang-watcher/main/deploy/install.sh | sudo bash
#
# 也支持环境变量免交互部署：
#   curl -fsSL https://raw.githubusercontent.com/YePiXpert/nga-alang-watcher/main/deploy/install.sh | \
#     sudo WEB_PORT=8765 WEB_PASSWORD='your_password' NGA_UID='123456' NGA_CID='xxx' \
#     BARK_URL='https://api.day.app/xxx' SERVERCHAN_SENDKEY='scx-1024-xxx' bash

REPO_SLUG="${REPO_SLUG:-YePiXpert/nga-alang-watcher}"
REPO_BRANCH="${REPO_BRANCH:-main}"
REPO_URL="${REPO_URL:-https://github.com/${REPO_SLUG}.git}"
APP_DIR="${APP_DIR:-/opt/nga-alang-watcher}"
SERVICE_NAME="${SERVICE_NAME:-nga-alang-watcher}"
CLI_BIN="/usr/local/bin/nga-watcher"

if [[ "${EUID}" -ne 0 ]]; then
  echo "[错误] 请使用 root 权限运行，例如：curl -fsSL ... | sudo bash"
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未检测到 python3，请先安装 Python 3.9+（例如：apt update && apt install -y python3）"
  exit 1
fi

PYTHON_BIN="$(command -v python3)"
echo ">>> 检测到 Python: $(${PYTHON_BIN} --version)"

# 校验 Python >= 3.9
"${PYTHON_BIN}" - <<'PY'
import sys
if sys.version_info < (3, 9):
    raise SystemExit(f"[错误] 需要 Python 3.9+，当前为 {sys.version}")
PY

prompt_input() {
  local prompt="$1"
  local var_name="$2"
  local is_secret="${3:-0}"
  local val=""
  if (exec </dev/tty) 2>/dev/null; then
    if [[ "${is_secret}" == "1" ]]; then
      read -r -s -p "${prompt}" val </dev/tty || true
      echo "" >/dev/tty || true
    else
      read -r -p "${prompt}" val </dev/tty || true
    fi
  fi
  printf -v "${var_name}" '%s' "${val}"
}

sync_source_code() {
  local tmp_dir
  tmp_dir="$(mktemp -d)"
  trap 'rm -rf "${tmp_dir}"' RETURN

  if [[ -d "${APP_DIR}/.git" ]] && command -v git >/dev/null 2>&1; then
    echo ">>> 检测到已有 Git 仓库，正在拉取最新代码 (${REPO_BRANCH})..."
    git -C "${APP_DIR}" fetch --depth 1 origin "${REPO_BRANCH}"
    git -C "${APP_DIR}" reset --hard "origin/${REPO_BRANCH}"
    return
  fi

  mkdir -p "${APP_DIR}"
  if command -v git >/dev/null 2>&1 && [[ ! -f "${APP_DIR}/watcher.py" ]]; then
    echo ">>> 正在从 GitHub 克隆仓库 ${REPO_URL}..."
    git clone --depth 1 --branch "${REPO_BRANCH}" "${REPO_URL}" "${tmp_dir}/repo"
    cp -a "${tmp_dir}/repo/." "${APP_DIR}/"
    return
  fi

  echo ">>> 正在通过 tarball 下载最新代码 (${REPO_SLUG}@${REPO_BRANCH})..."
  local tar_url="https://github.com/${REPO_SLUG}/archive/refs/heads/${REPO_BRANCH}.tar.gz"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "${tar_url}" -o "${tmp_dir}/src.tar.gz"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "${tmp_dir}/src.tar.gz" "${tar_url}"
  else
    echo "[错误] 需要 git、curl 或 wget 中的至少一个工具来拉取代码。"
    exit 1
  fi
  tar -xzf "${tmp_dir}/src.tar.gz" -C "${tmp_dir}"
  local extracted
  extracted="$(find "${tmp_dir}" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  # 仅覆盖代码与部署脚本，保留用户现有的 config.json / state.json / logs/
  for item in watcher.py web_ui.py gui.py config.example.json README.md VPS_DEPLOY.md deploy tests; do
    if [[ -e "${extracted}/${item}" ]]; then
      rm -rf "${APP_DIR:?}/${item}"
      cp -a "${extracted}/${item}" "${APP_DIR}/${item}"
    fi
  done
}

IS_UPGRADE="0"
if [[ -f "${APP_DIR}/config.json" ]]; then
  IS_UPGRADE="1"
fi

sync_source_code
mkdir -p "${APP_DIR}/logs"

WEB_PORT_IN="${WEB_PORT:-}"
WEB_PASSWORD_IN="${WEB_PASSWORD:-}"
NGA_UID_IN="${NGA_UID:-}"
NGA_CID_IN="${NGA_CID:-}"
BARK_URL_IN="${BARK_URL:-}"
SERVERCHAN_KEY_IN="${SERVERCHAN_SENDKEY:-}"

if [[ "${IS_UPGRADE}" == "0" ]]; then
  echo ""
  echo "================ 首次安装配置（均可直接回车跳过，稍后在网页后台填写） ================"
  if [[ -z "${WEB_PORT_IN}" ]]; then
    prompt_input "Web 后台端口 [默认 8765]: " WEB_PORT_IN 0
  fi
  if [[ -z "${WEB_PASSWORD_IN}" ]]; then
    prompt_input "Web 后台登录密码（至少 6 位，留空自动生成随机强密码）: " WEB_PASSWORD_IN 1
  fi
  if [[ -z "${NGA_UID_IN}" ]]; then
    prompt_input "NGA 账号 UID (ngaPassportUid，可留空稍后填): " NGA_UID_IN 0
  fi
  if [[ -z "${NGA_CID_IN}" && -n "${NGA_UID_IN}" ]]; then
    prompt_input "NGA 登录 CID (ngaPassportCid，可留空稍后填): " NGA_CID_IN 1
  fi
  if [[ -z "${BARK_URL_IN}" ]]; then
    prompt_input "Bark 推送 URL（例如 https://api.day.app/你的Key，可留空）: " BARK_URL_IN 0
  fi
  if [[ -z "${SERVERCHAN_KEY_IN}" ]]; then
    prompt_input "Server酱·Max / SC3 / Turbo SendKey（如 scx-uid-token，可留空）: " SERVERCHAN_KEY_IN 0
  fi
else
  echo ">>> 检测到已有配置文件 ${APP_DIR}/config.json，将无损保留你的账号与推送配置并补齐新版本默认项。"
fi

"${PYTHON_BIN}" - "${APP_DIR}" "${WEB_PORT_IN}" "${WEB_PASSWORD_IN}" "${NGA_UID_IN}" "${NGA_CID_IN}" "${BARK_URL_IN}" "${SERVERCHAN_KEY_IN}" <<'PY'
import json
import secrets
import sys
from pathlib import Path

app_dir = Path(sys.argv[1])
sys.path.insert(0, str(app_dir))
import watcher  # noqa: E402

port_in, pw_in, uid_in, cid_in, bark_in, sc_in = [s.strip() for s in sys.argv[2:8]]
cfg_path = app_dir / "config.json"

cfg = watcher.load_config(cfg_path) if cfg_path.exists() else watcher.default_config()

# VPS 环境关闭 Windows 弹窗
notify = cfg.setdefault("notify", {})
notify["windows_toast"] = False
notify["sound_alert"] = False
if bark_in:
    notify["bark_url"] = bark_in
if sc_in:
    notify["serverchan_sendkey"] = sc_in

if uid_in or cid_in:
    old_uid, old_cid = watcher.extract_uid_cid(str(cfg.get("nga_cookie", "")))
    cfg["nga_cookie"] = watcher.build_cookie_string(
        uid_in or old_uid,
        cid_in or old_cid,
        extra_cookie=str(cfg.get("nga_cookie", "")),
    )

web = cfg.setdefault("web", {})
web.setdefault("host", "0.0.0.0")
if port_in:
    web["port"] = int(port_in)
else:
    web.setdefault("port", 8765)
web.setdefault("auto_start", True)

if pw_in:
    web["password"] = pw_in
elif not str(web.get("password", "")).strip():
    web["password"] = secrets.token_urlsafe(12)

watcher.save_config(cfg_path, cfg)
print(f"CONFIG_PORT={web['port']}")
print(f"CONFIG_PW={web['password']}")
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
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

# 安装全局运维命令 nga-watcher（支持一键更新、查日志、测连通性、测推送）
cat >"${CLI_BIN}" <<EOF
#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR}"
SERVICE_NAME="${SERVICE_NAME}"
REPO_SLUG="${REPO_SLUG}"
REPO_BRANCH="${REPO_BRANCH}"

cmd="\${1:-help}"
case "\${cmd}" in
  status)
    systemctl status "\${SERVICE_NAME}" --no-pager
    ;;
  logs)
    journalctl -u "\${SERVICE_NAME}" -f -n 80
    ;;
  start|stop|restart)
    systemctl "\${cmd}" "\${SERVICE_NAME}"
    systemctl status "\${SERVICE_NAME}" --no-pager -n 10
    ;;
  update)
    echo ">>> 正在从 GitHub 拉取最新版本并平滑重启..."
    REPO_SLUG="\${REPO_SLUG}" REPO_BRANCH="\${REPO_BRANCH}" APP_DIR="\${APP_DIR}" SERVICE_NAME="\${SERVICE_NAME}" \
      bash -c "curl -fsSL https://raw.githubusercontent.com/\${REPO_SLUG}/\${REPO_BRANCH}/deploy/install.sh | bash"
    ;;
  test)
    python3 "\${APP_DIR}/watcher.py" --config "\${APP_DIR}/config.json" --show-latest
    ;;
  test-notify)
    python3 "\${APP_DIR}/watcher.py" --config "\${APP_DIR}/config.json" --test-notify
    ;;
  password)
    python3 -c "import json; c=json.load(open('\${APP_DIR}/config.json')); print('端口:', c.get('web',{}).get('port',8765), '| 密码:', c.get('web',{}).get('password',''))"
    ;;
  uninstall)
    systemctl disable --now "\${SERVICE_NAME}" 2>/dev/null || true
    rm -f "/etc/systemd/system/\${SERVICE_NAME}.service"
    systemctl daemon-reload
    rm -f "${CLI_BIN}"
    echo "服务已卸载。配置与归档保留在 \${APP_DIR}（如需彻底删除请手动执行 rm -rf \${APP_DIR}）。"
    ;;
  *)
    echo "用法: nga-watcher <status|logs|restart|start|stop|update|test|test-notify|password|uninstall>"
    ;;
esac
EOF
chmod +x "${CLI_BIN}"

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}" >/dev/null 2>&1 || true
systemctl restart "${SERVICE_NAME}"

FINAL_PORT="$("${PYTHON_BIN}" -c "import json; print(json.load(open('${APP_DIR}/config.json')).get('web', {}).get('port', 8765))")"
FINAL_PW="$("${PYTHON_BIN}" -c "import json; print(json.load(open('${APP_DIR}/config.json')).get('web', {}).get('password', ''))")"
PUBLIC_IP="$(curl -fsS --max-time 3 https://api.ipify.org 2>/dev/null || echo '<你的VPS公网IP>')"

echo ""
echo "================================================================"
echo "  NGA -阿狼- 监控部署完成！"
echo "================================================================"
echo "  网页后台地址 : http://${PUBLIC_IP}:${FINAL_PORT}"
echo "  后台登录密码 : ${FINAL_PW}"
echo "  安装目录     : ${APP_DIR}"
echo ""
echo "  常用一键运维命令："
echo "    nga-watcher status       # 查看服务运行状态"
echo "    nga-watcher logs         # 查看实时监控日志"
echo "    nga-watcher update       # 一键从 GitHub 更新并重启（保留配置）"
echo "    nga-watcher test         # 测试 VPS 线路直连 NGA 抓取最新 3 条"
echo "    nga-watcher test-notify  # 立即发送 Bark / Server酱 测试通知"
echo ""
echo "  提示：如无法打开网页，请在云厂商安全组与系统防火墙放行 TCP ${FINAL_PORT}。"
echo "================================================================"
