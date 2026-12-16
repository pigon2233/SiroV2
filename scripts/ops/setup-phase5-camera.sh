#!/usr/bin/env bash
# Phase 5 optional camera setup:
# 1. Adds `siro` user to the `video` group so SIRO can open USB webcams (/dev/video*).
# 2. Optionally installs opencv-python-headless + mediapipe into the active release venv
#    when passed `--install-deps`.
# 3. Enables SIRO_CAMERA_PRESENCE=1 in /home/siro/siro/config/.env.local (idempotent).
# Does NOT touch jasonliao's desktop or files.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0 [--install-deps]" >&2
  exit 1
fi

INSTALL_DEPS=0
if [[ "${1:-}" == "--install-deps" ]]; then
  INSTALL_DEPS=1
fi

echo "==> [1/3] 將 siro 帳號加入 video 群組並立即授與 /dev/video* 權限"
usermod -aG video siro
if compgen -G "/dev/video*" >/dev/null 2>&1; then
  ls -la /dev/video*
  if command -v setfacl >/dev/null 2>&1; then
    setfacl -m u:siro:rw /dev/video* || true
  fi
else
  echo "  目前尚未偵測到 /dev/video*（插入 USB 攝影機後即會自動偵測）"
fi

if [[ "$INSTALL_DEPS" -eq 1 ]]; then
  echo "==> [2/3] 安裝 opencv-python-headless 與 mediapipe 到線上版本 .venv"
  sudo -iu siro bash -euo pipefail <<'DEPS_EOF'
CUR="$(readlink -f /home/siro/siro/current)"
chmod -R u+w "$CUR/.venv"
uv pip install --python "$CUR/.venv/bin/python" opencv-python-headless mediapipe
chmod -R a-w "$CUR/.venv"
DEPS_EOF
else
  echo "==> [2/3] 跳過安裝額外套件（需要時請加 --install-deps）"
fi

echo "==> [3/3] 開啟 SIRO_CAMERA_PRESENCE=1 並重啟 siro-gateway"
sudo -iu siro bash -euo pipefail <<'ENV_EOF'
ENV_FILE="/home/siro/siro/config/.env.local"
mkdir -p "$(dirname "$ENV_FILE")"
touch "$ENV_FILE"
if grep -q '^SIRO_CAMERA_PRESENCE=' "$ENV_FILE"; then
  sed -i 's/^SIRO_CAMERA_PRESENCE=.*/SIRO_CAMERA_PRESENCE=1/' "$ENV_FILE"
else
  echo "SIRO_CAMERA_PRESENCE=1" >> "$ENV_FILE"
fi
systemctl --user restart siro-gateway.service
sleep 3
curl -sf -X POST http://127.0.0.1:8000/v1/brain/presence/check && echo ""
ENV_EOF

echo "==> Phase 5 camera presence setup complete!"
