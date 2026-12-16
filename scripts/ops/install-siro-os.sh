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
chmod +x "$CUR/rust/siro-os/target/release/siro-os-shell.new" "$CUR/scripts/start-siro-os"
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
  if [[ -f "$OLD/models/siro-gsv-v3/siro_v3-e12.ckpt" ]]; then
    old_sz="$(stat -c%s "$OLD/models/siro-gsv-v3/siro_v3-e12.ckpt" 2>/dev/null || echo 0)"
    cur_sz="$(stat -c%s "$CUR/models/siro-gsv-v3/siro_v3-e12.ckpt" 2>/dev/null || echo 0)"
    if (( old_sz >= 1024 && cur_sz < 1024 )); then
      rm -rf "$CUR/models/siro-gsv-v3"
      mkdir -p "$CUR/models"
      cp -a "$OLD/models/siro-gsv-v3" "$CUR/models/siro-gsv-v3"
    fi
  fi
  if [[ -f "$OLD/config/.env.local" ]]; then
    cp -a "$OLD/config/.env.local" "$CUR/config/.env.local"
    chmod u+w "$CUR/config/.env.local" || true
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

echo "==> [2/5] 安裝 SIRO OS Wayland session（保留 siro-kiosk.desktop 作為自動回滾備援）"
install -m 0644 /home/siro/siro/current/config/siro-os/siro-os.desktop \
  /usr/share/wayland-sessions/siro-os.desktop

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
VERIFY_EOF

echo "==> [5/5] 完成！jasonliao 帳號完全未動。"
echo "    驗證 /srv/siro.git 標籤："
git --git-dir=/srv/siro.git tag -l "$TAG"
