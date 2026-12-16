#!/usr/bin/env bash
# Phase 5 camera & 0-AI hand-gesture setup:
# 1. Adds `siro` to `video` group + immediate ACL on /dev/video* so no reboot is required.
# 2. Downloads Google official MediaPipe Tasks models into /home/siro/siro/models/mediapipe/
#    (gesture_recognizer.task ~8.4MB + blaze_face_short_range.tflite ~230KB).
# 3. With `--install-deps`: installs mediapipe (includes opencv-contrib-python) into active .venv.
# 4. With `--enable-presence`: sets SIRO_CAMERA_PRESENCE=1 in /home/siro/siro/config/.env.local.
# Note: Hand-gesture control is ALWAYS OFF by default until you click "🖐 手勢 ON" in HUD.
# Does NOT touch jasonliao's desktop or personal files.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0 [--install-deps] [--enable-presence]" >&2
  exit 1
fi

INSTALL_DEPS=0
ENABLE_PRESENCE=0
for arg in "$@"; do
  case "$arg" in
    --install-deps) INSTALL_DEPS=1 ;;
    --enable-presence) ENABLE_PRESENCE=1 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

echo "==> [1/4] 將 siro 帳號加入 video 群組並立即授與 /dev/video* 權限"
usermod -aG video siro
if compgen -G "/dev/video*" >/dev/null 2>&1; then
  ls -la /dev/video*
  if command -v setfacl >/dev/null 2>&1; then
    setfacl -m u:siro:rw /dev/video* || true
  fi
else
  echo "  目前尚未偵測到 /dev/video*"
fi

echo "==> [2/4] 下載 MediaPipe 本機離線模型到 /home/siro/siro/models/mediapipe/"
install -d -o siro -g siro -m 0755 /home/siro/siro/models/mediapipe
sudo -iu siro bash -euo pipefail <<'MODEL_EOF'
DIR="/home/siro/siro/models/mediapipe"
if [[ ! -f "$DIR/gesture_recognizer.task" ]]; then
  curl -fsSL -o "$DIR/gesture_recognizer.task.tmp" \
    "https://storage.googleapis.com/mediapipe-models/gesture_recognizer/gesture_recognizer/float16/latest/gesture_recognizer.task"
  mv -f "$DIR/gesture_recognizer.task.tmp" "$DIR/gesture_recognizer.task"
fi
if [[ ! -f "$DIR/blaze_face_short_range.tflite" ]]; then
  curl -fsSL -o "$DIR/blaze_face_short_range.tflite.tmp" \
    "https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/latest/blaze_face_short_range.tflite"
  mv -f "$DIR/blaze_face_short_range.tflite.tmp" "$DIR/blaze_face_short_range.tflite"
fi
ls -lh "$DIR"
MODEL_EOF

if [[ "$INSTALL_DEPS" -eq 1 ]]; then
  echo "==> [3/4] 安裝 mediapipe（含 opencv）到線上版本 .venv"
  sudo -iu siro bash -euo pipefail <<'DEPS_EOF'
CUR="$(readlink -f /home/siro/siro/current)"
chmod -R u+w "$CUR/.venv"
uv pip install --python "$CUR/.venv/bin/python" mediapipe
chmod -R a-w "$CUR/.venv"
DEPS_EOF
else
  echo "==> [3/4] 跳過套件安裝（需要時請加 --install-deps）"
fi

echo "==> [4/4] 套用設定並驗證 /v1/brain/gestures"
sudo -iu siro bash -euo pipefail -s -- "$ENABLE_PRESENCE" <<'ENV_EOF'
ENABLE_PRESENCE="$1"
ENV_FILE="/home/siro/siro/config/.env.local"
mkdir -p "$(dirname "$ENV_FILE")"
touch "$ENV_FILE"
if [[ "$ENABLE_PRESENCE" -eq 1 ]]; then
  if grep -q '^SIRO_CAMERA_PRESENCE=' "$ENV_FILE"; then
    sed -i 's/^SIRO_CAMERA_PRESENCE=.*/SIRO_CAMERA_PRESENCE=1/' "$ENV_FILE"
  else
    echo "SIRO_CAMERA_PRESENCE=1" >> "$ENV_FILE"
  fi
fi
systemctl --user restart siro-gateway.service
sleep 3
curl -sf http://127.0.0.1:8000/v1/brain/gestures && echo ""
ENV_EOF

echo "==> Phase 5 gesture & camera setup complete!"
