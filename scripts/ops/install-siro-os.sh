#!/usr/bin/env bash
# Deploy SIRO OS (pure Rust shell on Sway) ONLY for the `siro` account.
# Pushes main + tag into /srv/siro.git FIRST, then deploys strictly from /srv/siro.git.
# Does NOT modify `jasonliao` or GNOME in any way.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

TAG="${1:-v0.1.15-laptop}"
STAGE_DIR="/tmp/siro-os-deploy"

if [[ ! -d "$STAGE_DIR/repo.git" || ! -x "$STAGE_DIR/siro-os-shell" || ! -x "$STAGE_DIR/siro-deploy" ]]; then
  echo "Missing staged artifacts in $STAGE_DIR" >&2
  exit 1
fi

echo "==> [1/5] 同步 main 與標籤 $TAG 進 /srv/siro.git，再從 /srv/siro.git 部署到 siro"
install -d -o siro -g siro -m 0755 /home/siro/siro/models
chown -R siro:siro /home/siro/siro/models
sudo -iu siro bash -euo pipefail -s -- "$TAG" "$STAGE_DIR" <<'SIRO_EOF'
TAG="$1"
STAGE_DIR="$2"
OLD="$(readlink -f /home/siro/siro/current || true)"

if ! git config --global --get-all safe.directory 2>/dev/null | grep -Fxq "$STAGE_DIR/repo.git"; then
  git config --global --add safe.directory "$STAGE_DIR/repo.git"
fi

# Sync main + tag into /srv/siro.git BEFORE deploy so verify_tag_in_repo passes against /srv/siro.git
git --git-dir=/srv/siro.git fetch --no-tags "$STAGE_DIR/repo.git" refs/heads/main:refs/heads/main
git --git-dir=/srv/siro.git fetch --force "$STAGE_DIR/repo.git" "refs/tags/$TAG:refs/tags/$TAG"

if [[ "$OLD" != "/home/siro/siro/releases/$TAG" ]]; then
  if [[ -d "/home/siro/siro/releases/$TAG" ]]; then
    chmod -R u+w "/home/siro/siro/releases/$TAG" || true
  fi
  rm -rf "/home/siro/siro/releases/$TAG"
  "$STAGE_DIR/siro-deploy" deploy "$TAG" --repo /srv/siro.git --writable
else
  echo "  $TAG is already current; refreshing files from /srv/siro.git"
  chmod -R u+w "/home/siro/siro/releases/$TAG" || true
  git -C "/home/siro/siro/releases/$TAG" fetch --tags --force /srv/siro.git "$TAG"
  git -C "/home/siro/siro/releases/$TAG" checkout -f FETCH_HEAD
fi

CUR="$(readlink -f /home/siro/siro/current)"
chmod -R u+w "$CUR" || true
mkdir -p "$CUR/rust/siro-os/target/release"
cp -a "$STAGE_DIR/siro-os-shell" "$CUR/rust/siro-os/target/release/siro-os-shell.new"
chmod +x "$CUR/rust/siro-os/target/release/siro-os-shell.new" "$CUR/scripts/start-siro-os" "$CUR/scripts/siro-os-status-bar"
mv -f "$CUR/rust/siro-os/target/release/siro-os-shell.new" "$CUR/rust/siro-os/target/release/siro-os-shell"

# Preserve local models & .env.local from previous release
if [[ -n "$OLD" && -d "$OLD" && "$OLD" != "$CUR" ]]; then
  for rel in models/vrm-renderer config/body-assets; do
    if [[ -e "$OLD/$rel" && ! -e "$CUR/$rel" ]]; then
      mkdir -p "$(dirname "$CUR/$rel")"
      cp -a "$OLD/$rel" "$CUR/$rel"
    fi
  done
  # Replace Git-LFS pointer stub in models/siro-gsv-v3 with real local weights if present
  cur_sz="$(stat -c%s "$CUR/models/siro-gsv-v3/siro_v3-e12.ckpt" 2>/dev/null || echo 0)"
  if (( cur_sz < 1024 )); then
    for gsv_src in "$STAGE_DIR/siro-gsv-v3" /home/siro/siro/models/siro-gsv-v3 "$OLD/models/siro-gsv-v3"; do
      if [[ -f "$gsv_src/siro_v3-e12.ckpt" ]]; then
        src_sz="$(stat -c%s "$gsv_src/siro_v3-e12.ckpt" 2>/dev/null || echo 0)"
        if (( src_sz >= 1024 )); then
          rm -rf "$CUR/models/siro-gsv-v3"
          mkdir -p "$CUR/models"
          cp -a "$gsv_src" "$CUR/models/siro-gsv-v3"
          if [[ "$gsv_src" != "/home/siro/siro/models/siro-gsv-v3" && ! -f /home/siro/siro/models/siro-gsv-v3/siro_v3-e12.ckpt ]]; then
            mkdir -p /home/siro/siro/models
            cp -a "$gsv_src" /home/siro/siro/models/siro-gsv-v3
          fi
          break
        fi
      fi
    done
  fi
  if [[ -f "$OLD/config/.env.local" ]]; then
    cp -a "$OLD/config/.env.local" "$CUR/config/.env.local"
    chmod u+w "$CUR/config/.env.local" || true
  fi
fi

# Configure fcitx5 Chewing (新酷音注音) for siro account so Chinese input works in Sway/Wayland
mkdir -p /home/siro/.config/fcitx5
cat >/home/siro/.config/fcitx5/profile <<'FCITX_EOF'
[Groups/0]
Name=預設
Default Layout=us
DefaultIM=chewing

[Groups/0/Items/0]
Name=keyboard-us
Layout=

[Groups/0/Items/1]
Name=chewing
Layout=

[GroupOrder]
0=預設
FCITX_EOF

# Point brain/state/signal.py away from read-only releases/*/models/vrm-renderer/siro-state.json
# to writable ~/.local/state/siro-os/siro-state.json (served by gateway at /vrm/siro-state.json)
mkdir -p /home/siro/.local/state/siro-os
SIGNAL_PY="/home/siro/siro/brain/state/signal.py"
if [[ -f "$SIGNAL_PY" ]]; then
  python3 - "$SIGNAL_PY" <<'SIG_PY'
import re
import sys
from pathlib import Path

p = Path(sys.argv[1])
src = p.read_text(encoding="utf-8")
new_path = "/home/siro/.local/state/siro-os/siro-state.json"
updated = re.sub(
    r"/home/siro/siro/(?:current|releases/[^/]+)/models/vrm-renderer/siro-state\.json",
    new_path,
    src,
)
# Handle Path(...) / "models" / "vrm-renderer" / "siro-state.json" or string join patterns
new_lines = []
for line in updated.splitlines(keepends=True):
    if "vrm-renderer" in line and "siro-state.json" in line and "=" in line:
        lhs, rhs = line.split("=", 1)
        if "Path(" in rhs or "/" in rhs:
            nl = "\n" if line.endswith("\n") else ""
            if "Path(" in rhs or "Path." in rhs:
                line = f'{lhs}= Path("{new_path}"){nl}'
            else:
                line = f'{lhs}= "{new_path}"{nl}'
    new_lines.append(line)
updated = "".join(new_lines)
if updated != src:
    bak = p.with_suffix(".py.bak-before-writable-state")
    if not bak.exists():
        bak.write_text(src, encoding="utf-8")
    p.write_text(updated, encoding="utf-8")
    print(f"  patched {p} -> {new_path}")
if "vrm-renderer" in updated and "siro-state.json" in updated:
    print(f"  WARNING: {p} still references vrm-renderer/siro-state.json; check manually!")
SIG_PY
fi

# Switch siro's PipeWire default audio source to the laptop's built-in PCI microphone (not USB webcam)
if command -v pactl >/dev/null 2>&1; then
  laptop_mic="$(pactl list short sources 2>/dev/null | awk '$2 ~ /^alsa_input\.pci-/ && $2 !~ /\.monitor$/ {print $2; exit}')"
  if [[ -n "$laptop_mic" ]]; then
    pactl set-default-source "$laptop_mic" >/dev/null 2>&1 || true
    pactl set-source-mute "$laptop_mic" 0 >/dev/null 2>&1 || true
    pactl set-source-volume "$laptop_mic" 100% >/dev/null 2>&1 || true
    echo "  default mic -> $laptop_mic"
  fi
fi

# Cache wheels, pinned context tokenizer, and siro-runtime for self-promote clean-copy tests
mkdir -p /home/siro/siro/wheels
cp -a "$STAGE_DIR"/siro_companion-*.whl /home/siro/siro/wheels/
if [[ -d "$STAGE_DIR/tokenizers/gpt-oss-20b" ]]; then
  mkdir -p /home/siro/siro/cache/tokenizers
  rm -rf /home/siro/siro/cache/tokenizers/gpt-oss-20b
  cp -a "$STAGE_DIR/tokenizers/gpt-oss-20b" /home/siro/siro/cache/tokenizers/gpt-oss-20b
fi
if [[ -x "$STAGE_DIR/siro-runtime" && ! -x "$CUR/target/debug/siro-runtime" ]]; then
  mkdir -p "$CUR/target/debug"
  cp -a "$STAGE_DIR/siro-runtime" "$CUR/target/debug/siro-runtime"
fi

# Install siro_companion Rust extension into release .venv
cd "$CUR"
uv pip install --python .venv/bin/python "$STAGE_DIR"/siro_companion-*.whl
.venv/bin/python -c 'import siro_companion; print("siro_companion OK")'

# Write SIRO 2.1 flags to BOTH global /home/siro/siro/config/.env.local (systemd EnvironmentFile)
# and release config/.env.local
for ENV_FILE in /home/siro/siro/config/.env.local "$CUR/config/.env.local"; do
  mkdir -p "$(dirname "$ENV_FILE")"
  if [[ -f "$ENV_FILE" ]]; then
    chmod u+w "$ENV_FILE" || true
  fi
  touch "$ENV_FILE"
  for k in \
    SIRO_COMPANION_CORE_STANCE \
    SIRO_COMPANION_HEARTBEAT_GUARD \
    SIRO_COMPANION_COOLDOWN_GATE \
    SIRO_COMPANION_RHYTHM \
    SIRO_COMPANION_ANTI_SYCOPHANCY \
    SIRO_COMPANION_TELEMETRY \
    SIRO_GATE_UNRESTRICTED; do
    if ! grep -q "^${k}=" "$ENV_FILE"; then
      echo "${k}=1" >> "$ENV_FILE"
    fi
  done
done
# Refresh /home/siro/siro/bin/siro-deploy from stage so self-promote uses the latest binary
mkdir -p /home/siro/siro/bin
cp -a "$STAGE_DIR/siro-deploy" /home/siro/siro/bin/siro-deploy.new
chmod 0755 /home/siro/siro/bin/siro-deploy.new
mv -f /home/siro/siro/bin/siro-deploy.new /home/siro/siro/bin/siro-deploy

# Lock deployed release read-only so live code cannot be edited in place
chmod -R a-w "$CUR"
SIRO_EOF

echo "==> [2/5] 安裝 SIRO OS Wayland session 與共用 GSV NLTK 資料（保留 siro-kiosk.desktop 作為備援）"
install -m 0644 /home/siro/siro/current/config/siro-os/siro-os.desktop \
  /usr/share/wayland-sessions/siro-os.desktop
if [[ -d /home/jasonliao/nltk_data ]]; then
  mkdir -p /usr/share/nltk_data
  cp -a /home/jasonliao/nltk_data/. /usr/share/nltk_data/
  chmod -R a+rX /usr/share/nltk_data
fi
if [[ -d /opt/GPT-SoVITS/GPT_SoVITS/text/G2PWModel ]]; then
  chmod -R a+rX /opt/GPT-SoVITS/GPT_SoVITS/text/G2PWModel || true
fi

echo "==> [3/5] 將 siro 帳號預設桌面切換為 siro-os（不動 jasonliao！）"
ACCT="/var/lib/AccountsService/users/siro"
if [[ -f "$ACCT" ]]; then
  if [[ ! -f "${ACCT}.bak-before-siro-os" ]]; then
    cp -a "$ACCT" "${ACCT}.bak-before-siro-os"
  fi
  if grep -q '^Session=' "$ACCT"; then
    sed -i 's/^Session=.*/Session=siro-os/' "$ACCT"
  else
    printf '\n[User]\nSession=siro-os\n' >> "$ACCT"
  fi
  if grep -q '^XSession=' "$ACCT"; then
    sed -i 's/^XSession=.*/XSession=siro-os/' "$ACCT"
  fi
else
  printf '[User]\nSession=siro-os\nSystemAccount=false\n' > "$ACCT"
fi

echo "==> [4/5] 重啟 siro-gateway、siro-telegram、siro-state 並驗證"
sudo -iu siro bash -euo pipefail <<'VERIFY_EOF'
systemctl --user reset-failed siro-gateway.service siro-telegram.service siro-state.service || true
systemctl --user restart siro-gateway.service
sleep 3
systemctl --user restart siro-telegram.service siro-state.service || true
systemctl --user is-active siro-gateway.service
echo "current -> $(readlink -f /home/siro/siro/current)"
curl -sf http://127.0.0.1:8000/health/ready && echo ""
curl -sf http://127.0.0.1:8000/v1/brain/status && echo ""
curl -sf http://127.0.0.1:8000/v1/brain/companion && echo ""
curl -sf http://127.0.0.1:8000/v1/brain/questions && echo ""
# Reload fcitx5 and fix live Sway status bar config if Sway is currently running
SWAY_SOCK="$(ls /run/user/$(id -u)/sway-ipc.*.sock 2>/dev/null | head -n 1 || true)"
if [[ -n "$SWAY_SOCK" ]]; then
  for sway_tmp in /run/user/$(id -u)/siro-os-sway.*; do
    if [[ -f "$sway_tmp" ]] && grep -q 'status_command while true' "$sway_tmp"; then
      sed -i 's|status_command while true.*|status_command /home/siro/siro/current/scripts/siro-os-status-bar|' "$sway_tmp"
      SWAYSOCK="$SWAY_SOCK" swaymsg reload >/dev/null 2>&1 || true
    fi
  done
  SWAYSOCK="$SWAY_SOCK" swaymsg 'exec fcitx5 -d --replace' >/dev/null 2>&1 || true
fi
# Warm up & verify local GPT-SoVITS TTS
TOK="$(curl -sf -X POST http://127.0.0.1:8000/v1/session -H 'Origin: http://127.0.0.1:8000' | python3 -c 'import sys,json; print(json.load(sys.stdin)["token"])')"
TTS_RES="$(curl -sS --max-time 60 -w 'HTTP=%{http_code} BYTES=%{size_download}' -o /dev/null \
  -X POST http://127.0.0.1:8000/v1/audio/speech \
  -H 'Origin: http://127.0.0.1:8000' -H "Authorization: Bearer $TOK" \
  -H 'Content-Type: application/json' -d '{"text":"你好，語音就緒。"}')"
echo "TTS check: $TTS_RES"
VERIFY_EOF

echo "==> [5/5] 完成！jasonliao 帳號完全未動。"
echo "    驗證 /srv/siro.git 標籤："
git --git-dir=/srv/siro.git tag -l "$TAG"
