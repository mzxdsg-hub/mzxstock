#!/usr/bin/env bash
# One-click deployment script for AWS EC2 / Lightsail (Ubuntu & Amazon Linux)
# Usage: bash deploy.sh [PORT]
set -euo pipefail

PORT="${1:-8000}"
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "=== 部署 mzxstock (目录: ${APP_DIR}, 端口: ${PORT}) ==="

# Mode 1: Docker Compose (preferred if Docker is available)
if command -v docker >/dev/null 2>&1; then
  echo "[1/2] 检测到 Docker，使用容器方式构建并常驻启动..."
  if docker compose version >/dev/null 2>&1; then
    PORT="${PORT}" docker compose -f "${APP_DIR}/docker-compose.yml" up -d --build
  else
    docker build -t mzxstock:latest "${APP_DIR}"
    docker rm -f mzxstock >/dev/null 2>&1 || true
    docker run -d --name mzxstock --restart always -p "${PORT}:8000" -e TZ=Asia/Shanghai mzxstock:latest
  fi
  echo "[2/2] 部署完成！"
else
  # Mode 2: Python venv + systemd service (works out of the box on Ubuntu & Amazon Linux)
  echo "[1/3] 未检测到 Docker，使用 Python venv + systemd 常驻服务部署..."
  PYTHON_BIN="$(command -v python3 || true)"
  if [ -z "${PYTHON_BIN}" ]; then
    echo "错误：未找到 python3，请先安装 python3（例如 sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip）"
    exit 1
  fi

  # Ensure ensurepip/venv is available on Debian/Ubuntu (venv --help succeeds even without ensurepip)
  if ! "${PYTHON_BIN}" -c "import ensurepip" >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1; then
      echo "正在安装 python3-venv..."
      PY_VER="$("${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
      sudo apt-get update -y && sudo apt-get install -y "python${PY_VER}-venv" python3-venv python3-pip
    fi
  fi

  cd "${APP_DIR}"
  rm -rf .venv
  "${PYTHON_BIN}" -m venv .venv
  .venv/bin/pip install --upgrade pip -q
  .venv/bin/pip install -r requirements.txt -q

  echo "[2/3] 配置 systemd 开机自启服务 mzxstock.service..."
  ENV_FILE="${APP_DIR}/.env"
  if [ -f "${ENV_FILE}" ]; then
    chmod 600 "${ENV_FILE}"
  fi
  SERVICE_FILE="/etc/systemd/system/mzxstock.service"
  sudo tee "${SERVICE_FILE}" >/dev/null <<EOF
[Unit]
Description=mzxstock A-share Leading Stock Screener & Dashboard
After=network.target

[Service]
Type=simple
User=$(whoami)
WorkingDirectory=${APP_DIR}
Environment="TZ=Asia/Shanghai"
EnvironmentFile=-${ENV_FILE}
ExecStart=${APP_DIR}/.venv/bin/uvicorn mzxstock.web.app:app --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

  sudo systemctl daemon-reload
  sudo systemctl enable --now mzxstock.service
  sudo systemctl restart mzxstock.service
  echo "[3/3] 服务已启动！查看状态: sudo systemctl status mzxstock"
fi

PUBLIC_IP="$(curl -s --max-time 3 https://checkip.amazonaws.com || echo '<你的AWS公网IP>')"
echo ""
echo "=========================================================="
echo "  mzxstock 已上线！"
echo "  访问地址: http://${PUBLIC_IP}:${PORT}"
echo "  提示：请确认 AWS 安全组入站规则已放行 TCP ${PORT} 端口。"
echo "=========================================================="
