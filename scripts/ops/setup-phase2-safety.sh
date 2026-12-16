#!/usr/bin/env bash
# Phase 2 safety net setup:
# 1. /var/log/siro/audit.jsonl + logrotate (PostToolUse persistent action audit)
# 2. /home/siro/siro/bin/{siro-guard,siro-audit,siro-snapshot} -> current/scripts/*
# 3. Claude Code PreToolUse (siro-guard) + PostToolUse (siro-audit) hooks in
#    /home/siro/siro/brain/.claude/settings.json and /home/siro/.claude/settings.json
# 4. Timeshift rsync config (/home/siro, /etc, /srv included; /home/jasonliao excluded;
#    daily schedule, 7-day retention) + narrow passwordless sudoers for `timeshift`
# Does NOT touch jasonliao's desktop or personal files.
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Please run with sudo: sudo bash $0" >&2
  exit 1
fi

echo "==> [1/5] 建立 /var/log/siro/audit.jsonl 與 logrotate 規則"
install -d -o siro -g siro-dev -m 0775 /var/log/siro
touch /var/log/siro/audit.jsonl
chown siro:siro-dev /var/log/siro/audit.jsonl
chmod 0664 /var/log/siro/audit.jsonl

cat >/etc/logrotate.d/siro-audit <<'LOGROTATE_EOF'
/var/log/siro/audit.jsonl {
    weekly
    rotate 8
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    create 0664 siro siro-dev
}
LOGROTATE_EOF
chmod 0644 /etc/logrotate.d/siro-audit

echo "==> [2/5] 安裝 /home/siro/siro/bin/{siro-guard,siro-audit,siro-snapshot}"
install -d -o siro -g siro -m 0755 /home/siro/siro/bin
for name in siro-guard siro-audit siro-snapshot; do
  ln -sfn "/home/siro/siro/current/scripts/$name" "/home/siro/siro/bin/$name"
  chown -h siro:siro "/home/siro/siro/bin/$name"
done

echo "==> [3/5] 註冊 Claude Code PreToolUse (siro-guard) 與 PostToolUse (siro-audit) hooks 並鎖定權限"
# Temporarily allow updating settings.json if previously locked root-owned
for target_dir in /home/siro/siro/brain/.claude /home/siro/.claude; do
  if [[ -d "$target_dir" ]]; then
    chown siro:siro "$target_dir" || true
  fi
  if [[ -f "$target_dir/settings.json" ]]; then
    chown siro:siro "$target_dir/settings.json" || true
    chmod 0644 "$target_dir/settings.json" || true
  fi
done

sudo -iu siro bash -euo pipefail <<'HOOKS_EOF'
CUR="$(readlink -f /home/siro/siro/current)"
PYTHONPATH="$CUR/src" python3 - <<'PY'
from pathlib import Path
from siro.safety.claude_hooks import install_claude_hooks

for target in (
    Path("/home/siro/siro/brain/.claude/settings.json"),
    Path("/home/siro/.claude/settings.json"),
):
    install_claude_hooks(
        target,
        guard_command="/home/siro/siro/bin/siro-guard",
        audit_command="/home/siro/siro/bin/siro-audit",
    )
    print(f"  configured hooks in {target}")
PY
HOOKS_EOF

# Lock hook settings.json owned by root:siro (0644) so siro cannot disable siro-guard/siro-audit,
# while keeping .claude/skills/ owned by siro:siro so she can still author reusable skills!
install -d -o root -g siro -m 0755 /home/siro/siro/brain/.claude
install -d -o siro -g siro -m 0755 /home/siro/siro/brain/.claude/skills
chown root:siro /home/siro/siro/brain/.claude/settings.json /home/siro/.claude/settings.json
chmod 0644 /home/siro/siro/brain/.claude/settings.json /home/siro/.claude/settings.json

# Create owner-only approval directory (siro cannot self-create approval tokens)
install -d -o root -g siro-dev -m 0750 /etc/siro/owner-approvals

echo "==> [4/5] 設定 Timeshift rsync（涵蓋 /home/siro、/etc、/srv，每日排程、保留 7 天）"
if [[ -f /etc/timeshift/timeshift.json && ! -f /etc/timeshift/timeshift.json.bak-before-phase2 ]]; then
  cp -a /etc/timeshift/timeshift.json /etc/timeshift/timeshift.json.bak-before-phase2
fi

ROOT_UUID="$(findmnt -no UUID / || true)"
python3 - "$ROOT_UUID" <<'TS_PY'
import json
import sys
from pathlib import Path

root_uuid = sys.argv[1].strip()
cfg_path = Path("/etc/timeshift/timeshift.json")
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg = {}
if cfg_path.is_file():
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except ValueError:
        cfg = {}

if not cfg.get("backup_device_uuid") and root_uuid:
    cfg["backup_device_uuid"] = root_uuid

cfg["do_first_run"] = "false"
cfg["btrfs_mode"] = "false"
cfg["stop_cron_emails"] = "true"
cfg["schedule_daily"] = "true"
cfg["count_daily"] = "7"

# Include /home/siro, /etc, /srv; keep /home/jasonliao, /root, and caches excluded.
cfg["exclude"] = [
    "/home/siro/.cache/**",
    "/home/siro/siro/releases/**/.venv/**",
    "+ /home/siro/**",
    "+ /etc/**",
    "+ /srv/**",
    "/home/jasonliao/**",
    "/root/**",
]
cfg.setdefault("exclude-apps", [])
cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
print(f"  wrote {cfg_path} (uuid={cfg.get('backup_device_uuid')}, daily=7)")
TS_PY

# Install root-owned narrow helper (sudo-rs disallows wildcards in sudoers command args)
cat >/usr/local/sbin/siro-timeshift-helper <<'HELPER_EOF'
#!/usr/bin/env bash
set -euo pipefail

action="${1:-}"
case "$action" in
  create)
    comment="${2:-siro-manual}"
    if [[ ! "$comment" =~ ^[A-Za-z0-9._:/\ -]{1,80}$ ]]; then
      echo "invalid snapshot comment" >&2
      exit 2
    fi
    exec /usr/bin/timeshift --create --comments "$comment" --tags O --scripted
    ;;
  list)
    exec /usr/bin/timeshift --list-snapshots
    ;;
  *)
    echo "usage: siro-timeshift-helper {create <comment>|list}" >&2
    exit 2
    ;;
esac
HELPER_EOF
chown root:root /usr/local/sbin/siro-timeshift-helper
chmod 0755 /usr/local/sbin/siro-timeshift-helper

# Allow `siro` to run ONLY the root-owned helper passwordlessly (no wildcards)
TMP_SUDOERS="$(mktemp /tmp/siro-timeshift-sudoers.XXXXXX)"
cat >"$TMP_SUDOERS" <<'SUDOERS_EOF'
siro ALL=(root) NOPASSWD: /usr/local/sbin/siro-timeshift-helper
SUDOERS_EOF
chmod 0440 "$TMP_SUDOERS"
visudo -cf "$TMP_SUDOERS"
mv -f "$TMP_SUDOERS" /etc/sudoers.d/50-siro-timeshift
chown root:root /etc/sudoers.d/50-siro-timeshift
chmod 0440 /etc/sudoers.d/50-siro-timeshift

# Also install updated siro-snapshot directly into /home/siro/siro/bin (replace symlink cleanly)
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
rm -f /home/siro/siro/bin/siro-snapshot
install -o siro -g siro -m 0755 "$REPO_DIR/scripts/siro-snapshot" /home/siro/siro/bin/siro-snapshot

echo "==> [5/5] 驗證 siro-guard、siro-audit 與 Timeshift 快照能力"
sudo -iu siro bash -euo pipefail <<'VERIFY_EOF'
# Smoke-test PostToolUse audit logger
printf '{"hook_event_name":"PostToolUse","session_id":"phase2-verify","cwd":"/home/siro/siro/brain","tool_name":"Bash","tool_input":{"command":"echo phase2-ok"},"tool_response":{"exit_code":0}}\n' \
  | /home/siro/siro/bin/siro-audit
tail -n 1 /var/log/siro/audit.jsonl

# Smoke-test PreToolUse siro-guard deny on outbound mail
OUT="$(printf '{"hook_event_name":"PreToolUse","session_id":"phase2-verify","cwd":"/home/siro/siro/brain","tool_name":"Bash","tool_input":{"command":"sendmail test@example.com < /tmp/body"}}\n' \
  | /home/siro/siro/bin/siro-guard)"
echo "siro-guard mail check: $OUT"
grep -q '"permissionDecision": "deny"' <<<"$OUT"

# Take a real baseline Timeshift snapshot to prove rsync backup works
/home/siro/siro/bin/siro-snapshot --comment "phase2-baseline"
sudo -n /usr/local/sbin/siro-timeshift-helper list | tail -n 10
VERIFY_EOF

echo "==> Phase 2 safety net setup complete!"
