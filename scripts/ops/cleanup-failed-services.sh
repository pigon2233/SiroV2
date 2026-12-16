#!/usr/bin/env bash
# Phase 0: Diagnose failed SIRO units (including siro-enable-initiative), reset failed units,
# and clear /var/crash.
# Run with: sudo bash scripts/ops/cleanup-failed-services.sh
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run as root: sudo bash $0" >&2
  exit 1
fi

REPORT="/tmp/siro-failed-units-report.txt"
: > "$REPORT"

{
  echo "=== 1. SYSTEM FAILED UNITS (BEFORE) ==="
  systemctl --failed --no-pager || true

  echo ""
  echo "=== 2. SIRO USER FAILED UNITS (BEFORE) ==="
  sudo -iu siro systemctl --user --failed --no-pager || true

  echo ""
  echo "=== 3. DIAGNOSIS: siro-enable-initiative & siro-fulltest ==="
  for unit in siro-enable-initiative siro-fulltest; do
    echo "--- status $unit ---"
    sudo -iu siro systemctl --user status "$unit" --no-pager 2>&1 || true
    echo "--- journal $unit ---"
    sudo -iu siro journalctl --user -u "$unit" -n 40 --no-pager 2>&1 || true
  done

  echo ""
  echo "=== 4. /home/siro/siro/brain/enable-initiative.sh (IF PRESENT) ==="
  if [[ -f /home/siro/siro/brain/enable-initiative.sh ]]; then
    cat /home/siro/siro/brain/enable-initiative.sh
  fi
} > "$REPORT" 2>&1
chmod a+r "$REPORT"
echo "==> Wrote diagnostic report to $REPORT"

echo "==> Resetting failed units (system + siro user)..."
systemctl reset-failed || true
sudo -iu siro systemctl --user reset-failed || true

echo "==> Clearing /var/crash/*..."
rm -f /var/crash/*

echo "==> Verification (system --failed):"
systemctl --failed --no-pager || true
echo "==> Verification (siro user --failed):"
sudo -iu siro systemctl --user --failed --no-pager || true
echo "==> Done!"
