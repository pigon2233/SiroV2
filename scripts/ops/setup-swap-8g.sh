#!/usr/bin/env bash
# Phase 0: Expand host swap to 8 GiB (/swap.img) so GPT-SoVITS + Rust/Python builds never OOM.
# Run with: sudo bash scripts/ops/setup-swap-8g.sh
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run as root: sudo bash $0" >&2
  exit 1
fi

SWAP_FILE="/swap.img"
TARGET_BYTES=$((8 * 1024 * 1024 * 1024))

echo "==> Current swap:"
swapon --show || true

if [[ -f "$SWAP_FILE" ]]; then
  cur_bytes="$(stat -c %s "$SWAP_FILE")"
  if (( cur_bytes >= TARGET_BYTES )) && swapon --show=NAME --noheadings | grep -Fxq "$SWAP_FILE"; then
    echo "==> $SWAP_FILE is already >= 8G and active. Nothing to do."
    exit 0
  fi
fi

echo "==> Turning off existing swap..."
swapoff -a || true

echo "==> Allocating 8G $SWAP_FILE..."
rm -f "$SWAP_FILE"
fallocate -l 8G "$SWAP_FILE"
chmod 0600 "$SWAP_FILE"
mkswap "$SWAP_FILE"
swapon "$SWAP_FILE"

if ! grep -Eq "^${SWAP_FILE}[[:space:]]" /etc/fstab; then
  cp -a /etc/fstab /etc/fstab.bak-before-swap8g
  echo "${SWAP_FILE} none swap sw 0 0" >> /etc/fstab
  echo "==> Added $SWAP_FILE to /etc/fstab (backup: /etc/fstab.bak-before-swap8g)"
fi

echo "==> New swap status:"
swapon --show
free -h
