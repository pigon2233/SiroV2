#!/usr/bin/env bash
# Phase 1 one-time setup:
# 1. Single source of truth at /srv/siro.git shared via group `siro-dev` (jasonliao + siro).
# 2. SIRO's own dev workspace at /home/siro/siro/dev (branches siro/<task>).
# 3. Install siro-deploy into /home/siro/siro/bin/ and cache siro_companion wheel in /home/siro/siro/wheels/.
# 4. Lock existing /home/siro/siro/releases/* read-only so live releases cannot be edited in place.
# Does NOT touch jasonliao's GNOME desktop or session.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
BARE_REPO="/srv/siro.git"
SIRO_DEPLOY_SRC="$REPO_DIR/target/release/siro-deploy"

if [[ ! -d "$BARE_REPO" ]]; then
  echo "Missing bare repository at $BARE_REPO" >&2
  exit 1
fi

echo "==> [1/5] 建立 siro-dev 群組並授權 jasonliao 與 siro 共用 $BARE_REPO"
groupadd -f siro-dev
usermod -aG siro-dev jasonliao
usermod -aG siro-dev siro

git --git-dir="$BARE_REPO" config core.sharedRepository group
chown -R siro:siro-dev "$BARE_REPO"
chmod -R g+rwX "$BARE_REPO"
find "$BARE_REPO" -type d -exec chmod g+s {} +

echo "==> [2/5] 設定 jasonliao 與 siro 的 git safe.directory 與唯一 origin ($BARE_REPO)"
for u in jasonliao siro; do
  sudo -iu "$u" bash -euo pipefail -s -- "$BARE_REPO" <<'SAFE_EOF'
BARE="$1"
if ! git config --global --get-all safe.directory 2>/dev/null | grep -Fxq "$BARE"; then
  git config --global --add safe.directory "$BARE"
fi
SAFE_EOF
done

sudo -iu jasonliao bash -euo pipefail -s -- "$REPO_DIR" "$BARE_REPO" <<'ORIGIN_EOF'
REPO_DIR="$1"
BARE="$2"
cd "$REPO_DIR"
cur_origin="$(git remote get-url origin 2>/dev/null || true)"
if [[ -n "$cur_origin" && "$cur_origin" != "$BARE" ]]; then
  if ! git remote get-url github-archived >/dev/null 2>&1; then
    git remote rename origin github-archived
  else
    git remote remove origin
  fi
fi
if git remote get-url origin >/dev/null 2>&1; then
  git remote set-url origin "$BARE"
else
  git remote add origin "$BARE"
fi
echo "  jasonliao origin -> $(git remote get-url origin)"
ORIGIN_EOF

echo "==> [3/5] 安裝 siro-deploy 與快取 siro_companion wheel 到 /home/siro/siro/"
install -d -o siro -g siro -m 0755 /home/siro/siro/bin /home/siro/siro/wheels /home/siro/siro/brain/memory
if [[ -x "$SIRO_DEPLOY_SRC" ]]; then
  cp -a "$SIRO_DEPLOY_SRC" /home/siro/siro/bin/siro-deploy.new
  chown siro:siro /home/siro/siro/bin/siro-deploy.new
  chmod 0755 /home/siro/siro/bin/siro-deploy.new
  mv -f /home/siro/siro/bin/siro-deploy.new /home/siro/siro/bin/siro-deploy
  echo "  installed /home/siro/siro/bin/siro-deploy"
else
  echo "  warning: $SIRO_DEPLOY_SRC not found; build with cargo build --release --locked -p siro-deploy first" >&2
fi

for whl_dir in "$REPO_DIR/rust/siro-companion/target/wheels" /tmp/siro-os-deploy; do
  if compgen -G "$whl_dir/siro_companion-*.whl" >/dev/null 2>&1; then
    for whl in "$whl_dir"/siro_companion-*.whl; do
      cp -a "$whl" /home/siro/siro/wheels/
      chown siro:siro "/home/siro/siro/wheels/$(basename "$whl")"
      echo "  cached wheel $(basename "$whl")"
    done
    break
  fi
done

echo "==> [4/5] 初始化 SIRO 開發工作區 /home/siro/siro/dev"
sudo -iu siro bash -euo pipefail -s -- "$BARE_REPO" <<'DEV_EOF'
BARE="$1"
DEV="/home/siro/siro/dev"
if [[ ! -d "$DEV/.git" ]]; then
  rm -rf "$DEV"
  git clone "$BARE" "$DEV"
else
  git -C "$DEV" remote set-url origin "$BARE"
  git -C "$DEV" fetch --tags origin
fi
git -C "$DEV" config user.name "SIRO"
git -C "$DEV" config user.email "siro@localhost"
echo "  dev workspace ready at $DEV (HEAD $(git -C "$DEV" rev-parse --short HEAD))"
DEV_EOF

echo "==> [5/5] 將現有線上 releases/* 設為唯讀（不影響 data/logs/config/dev/brain）"
if [[ -d /home/siro/siro/releases ]]; then
  for rel in /home/siro/siro/releases/*; do
    if [[ -d "$rel" ]]; then
      chmod -R a-w "$rel"
      echo "  locked read-only: $rel"
    fi
  done
fi

echo "==> Phase 1 git & workspace setup complete!"
echo "    Note: jasonliao's current shell needs 'newgrp siro-dev' (or re-login) to pick up the new siro-dev group."
