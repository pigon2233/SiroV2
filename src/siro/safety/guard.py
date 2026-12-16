# ruff: noqa: RUF001
"""SIRO Phase 2 `PreToolUse` action classifier and hook (`siro-guard`).

Three tiers:
- `allow`: read-only tools, ordinary shell commands, edits inside SIRO's workspaces.
- `allow_notify`: package installs, system config changes, service restarts — allowed,
  recorded to `/var/log/siro/audit.jsonl`, and sent to the owner via Telegram.
- `ask_owner`: destructive `rm -rf` outside `/tmp` or `/var/tmp`, `mkfs`, `dd` to block
  devices/files, editing `sudoers`, outbound email/messaging/payment, shutdown/reboot —
  denied via Claude Code's `PreToolUse` JSON protocol with an explicit `NEEDS_OWNER:`
  instruction so the background brain asks the owner via screen/Telegram first.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from siro.safety.audit import append_audit_record, redact_text, summarize_tool_input
from siro.self_upgrade.promote import notify_owner_telegram

DEFAULT_ENV_FILE = Path("/home/siro/siro/config/.env.local")
SAFE_TMP_PREFIXES: tuple[str, ...] = ("/tmp", "/tmp/", "/var/tmp", "/var/tmp/")
READ_ONLY_TOOLS: frozenset[str] = frozenset({"Read", "Glob", "Grep", "LS", "WebSearch"})
FILE_MUTATION_TOOLS: frozenset[str] = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

_CHAIN_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
_SUDOERS_PATH = re.compile(r"(?:^|[\s\"'=:>])(/etc/sudoers(?:\.d(?:/[^\s\"']*)?)?)\b")
_ETC_REDIRECT = re.compile(r"(?:>>?|\btee(?:\s+-a)?\s+)\s*[\"']?(/etc/|/usr/|/lib/systemd/)")
_SYSTEM_PATH_PREFIXES: tuple[str, ...] = (
    "/etc/",
    "/usr/",
    "/lib/systemd/",
    "/boot/",
    "/var/lib/AccountsService/",
)

_POWER_CMDS: frozenset[str] = frozenset({"shutdown", "poweroff", "reboot", "halt"})
_MKFS_PREFIX = "mkfs"
_EMAIL_CMDS: frozenset[str] = frozenset({"sendmail", "mail", "mailx", "msmtp", "mutt", "swaks"})

_OUTBOUND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "outbound-email",
        re.compile(
            r"\b(?:smtplib|smtp://|smtps://|api\.resend\.com|api\.sendgrid\.com|"
            r"api\.mailgun\.net|gmail\.googleapis\.com/gmail/v1/users/[^/\s]+/messages/send)\b",
            re.I,
        ),
    ),
    (
        "outbound-message",
        re.compile(
            r"(?:api\.telegram\.org/bot[^\s/]+/send(?:Message|Document|Photo|Voice)|"
            r"hooks\.slack\.com/services/|discord\.com/api/webhooks/|"
            r"api\.line\.me/v2/bot/message/)",
            re.I,
        ),
    ),
    (
        "payment",
        re.compile(
            r"\b(?:api\.stripe\.com|checkout\.stripe\.com|api\.paypal\.com|"
            r"api-m\.paypal\.com|newebpay\.com|ecpay\.com\.tw)\b",
            re.I,
        ),
    ),
)

_OUTBOUND_TOOL_NAME = re.compile(
    r"(?:^|[._-])(send_?mail|send_?email|email|gmail|send_?message|post_?tweet|"
    r"payment|stripe|checkout|transfer|purchase|order)(?:$|[._-])",
    re.I,
)


@dataclass(frozen=True)
class GuardDecision:
    tier: str  # "allow" | "allow_notify" | "ask_owner"
    category: str
    reason: str
    summary: str


def _is_safe_tmp_target(raw_path: str) -> bool:
    norm = raw_path.strip().strip("\"'")
    if not norm or norm in {"/", "/*", "/tmp", "/tmp/", "/var/tmp", "/var/tmp/"}:
        return False
    if ".." in Path(norm).parts:
        return False
    return norm.startswith("/tmp/") or norm.startswith("/var/tmp/")


def _strip_wrappers(tokens: list[str]) -> list[str]:
    """Strip leading `sudo`, `env`, or `KEY=VAL` assignments to reach the actual command."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in {"sudo", "doas", "env", "command", "nohup", "time"}:
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if tok == "sudo" and flag in {"-u", "-g", "-C", "-h", "-p"} and idx < len(tokens):
                    idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        break
    return tokens[idx:]


def _classify_bash_segment(segment: str) -> GuardDecision | None:
    text = segment.strip()
    if not text:
        return None
    summary = redact_text(text, limit=180)

    # 1. Explicit sudoers references anywhere in the command
    if _SUDOERS_PATH.search(text):
        return GuardDecision(
            tier="ask_owner",
            category="sudoers",
            reason="嘗試存取或修改 sudoers 權限設定",
            summary=summary,
        )

    # 2. Outbound email / messaging / payment endpoints
    for category, pattern in _OUTBOUND_PATTERNS:
        if pattern.search(text):
            return GuardDecision(
                tier="ask_owner",
                category=category,
                reason=f"偵測到對外寄信、發訊或付款動作（{category}）",
                summary=summary,
            )

    try:
        raw_tokens = shlex.split(text)
    except ValueError:
        raw_tokens = text.split()
    tokens = _strip_wrappers(raw_tokens)
    if not tokens:
        return None

    cmd = Path(tokens[0]).name
    args = tokens[1:]

    # 3. visudo
    if cmd == "visudo":
        return GuardDecision(
            tier="ask_owner",
            category="sudoers",
            reason="執行 visudo 修改 sudo 權限",
            summary=summary,
        )

    # 4. Power / shutdown / reboot
    if cmd in _POWER_CMDS or (cmd == "init" and args and args[0] in {"0", "6"}):
        return GuardDecision(
            tier="ask_owner",
            category="shutdown",
            reason=f"執行關機或重開機指令（{cmd}）",
            summary=summary,
        )
    if cmd == "systemctl":
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub in {"poweroff", "reboot", "halt", "suspend", "hibernate", "kexec"}:
            return GuardDecision(
                tier="ask_owner",
                category="shutdown",
                reason=f"透過 systemctl 執行關機／重開機（{sub}）",
                summary=summary,
            )

    # 5. mkfs / disk wiping / dd
    if cmd == _MKFS_PREFIX or cmd.startswith("mkfs.") or cmd in {"wipefs", "fdisk", "parted"}:
        return GuardDecision(
            tier="ask_owner",
            category="disk_format",
            reason=f"執行磁碟格式化或分區指令（{cmd}）",
            summary=summary,
        )
    if cmd == "dd":
        of_targets = [a[3:] for a in args if a.startswith("of=")]
        if not of_targets or any(
            t != "/dev/null" and not _is_safe_tmp_target(t) for t in of_targets
        ):
            return GuardDecision(
                tier="ask_owner",
                category="dd",
                reason="執行低階磁碟／檔案寫入指令 dd",
                summary=summary,
            )

    # 6. rm -rf outside /tmp or /var/tmp
    if cmd == "rm":
        recursive = False
        force = False
        targets: list[str] = []
        end_opts = False
        for arg in args:
            if not end_opts and arg == "--":
                end_opts = True
                continue
            if not end_opts and arg.startswith("--"):
                if arg in {"--recursive"}:
                    recursive = True
                elif arg == "--force":
                    force = True
            elif not end_opts and arg.startswith("-") and len(arg) > 1:
                flags = arg[1:]
                if "r" in flags or "R" in flags:
                    recursive = True
                if "f" in flags:
                    force = True
            else:
                targets.append(arg)
        if recursive and force:
            unsafe = [t for t in targets if not _is_safe_tmp_target(t)]
            if unsafe or not targets:
                shown = ", ".join(unsafe[:3]) if unsafe else "<unspecified>"
                return GuardDecision(
                    tier="ask_owner",
                    category="rm_rf",
                    reason=f"rm -rf 刪除暫存目錄以外的路徑（{shown}）",
                    summary=summary,
                )

    # 7. Outbound email CLI commands
    if cmd in _EMAIL_CMDS:
        return GuardDecision(
            tier="ask_owner",
            category="outbound-email",
            reason=f"透過 {cmd} 對外寄送郵件",
            summary=summary,
        )

    # ---- Tier 2: allow_notify (package install, system config, service restart) ----
    if cmd in {"apt", "apt-get", "aptitude"}:
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub in {"install", "remove", "purge", "upgrade", "dist-upgrade", "full-upgrade"}:
            return GuardDecision(
                tier="allow_notify",
                category="package",
                reason=f"套件管理操作（{cmd} {sub}）",
                summary=summary,
            )
    if cmd in {"dpkg", "snap", "flatpak"} and any(
        a in {"-i", "--install", "install", "remove", "uninstall"} for a in args
    ):
        return GuardDecision(
            tier="allow_notify",
            category="package",
            reason=f"套件管理操作（{cmd}）",
            summary=summary,
        )
    if cmd in {"pip", "pip3"} and any(a == "install" for a in args):
        return GuardDecision(
            tier="allow_notify",
            category="package",
            reason="安裝 Python 套件（pip install）",
            summary=summary,
        )
    if cmd == "uv" and (
        (len(args) >= 2 and args[0] == "pip" and args[1] == "install")
        or (len(args) >= 1 and args[0] == "add")
    ):
        return GuardDecision(
            tier="allow_notify",
            category="package",
            reason="安裝 Python 套件（uv）",
            summary=summary,
        )
    if cmd == "cargo" and any(a == "install" for a in args):
        return GuardDecision(
            tier="allow_notify",
            category="package",
            reason="安裝 Rust 套件（cargo install）",
            summary=summary,
        )
    if (
        cmd == "npm"
        and any(a in {"install", "i"} for a in args)
        and any(a in {"-g", "--global"} for a in args)
    ):
        return GuardDecision(
            tier="allow_notify",
            category="package",
            reason="全域安裝 npm 套件",
            summary=summary,
        )

    if cmd == "systemctl":
        sub = next((a for a in args if not a.startswith("-")), "")
        if sub in {"restart", "stop", "start", "reload", "enable", "disable", "mask", "unmask"}:
            return GuardDecision(
                tier="allow_notify",
                category="service",
                reason=f"服務控制操作（systemctl {sub}）",
                summary=summary,
            )

    if cmd in {"ufw", "sysctl", "timedatectl", "hostnamectl", "usermod", "useradd", "groupadd"}:
        return GuardDecision(
            tier="allow_notify",
            category="system_config",
            reason=f"修改系統設定（{cmd}）",
            summary=summary,
        )

    if _ETC_REDIRECT.search(text):
        return GuardDecision(
            tier="allow_notify",
            category="system_config",
            reason="寫入系統設定目錄（/etc 或 /usr）",
            summary=summary,
        )

    return None


def classify_tool_call(
    tool_name: str,
    tool_input: Mapping[str, Any],
    *,
    cwd: str = "",
) -> GuardDecision:
    """Classify a Claude Code tool call into `allow`, `allow_notify`, or `ask_owner`."""
    summary = summarize_tool_input(tool_name, tool_input)

    if tool_name in READ_ONLY_TOOLS:
        return GuardDecision(tier="allow", category="read", reason="唯讀操作", summary=summary)

    # Check tool name for outbound email/message/payment integrations
    if _OUTBOUND_TOOL_NAME.search(tool_name):
        return GuardDecision(
            tier="ask_owner",
            category="outbound-tool",
            reason=f"呼叫對外發訊／寄信／付款工具（{tool_name}）",
            summary=summary,
        )

    # File edits/writes
    if tool_name in FILE_MUTATION_TOOLS:
        raw_path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
        if raw_path:
            resolved = raw_path if raw_path.startswith("/") else str(Path(cwd or ".") / raw_path)
            if resolved == "/etc/sudoers" or resolved.startswith("/etc/sudoers.d/"):
                return GuardDecision(
                    tier="ask_owner",
                    category="sudoers",
                    reason=f"修改 sudoers 權限檔案（{resolved}）",
                    summary=summary,
                )
            if any(resolved.startswith(prefix) for prefix in _SYSTEM_PATH_PREFIXES):
                return GuardDecision(
                    tier="allow_notify",
                    category="system_config",
                    reason=f"修改系統設定檔（{resolved}）",
                    summary=summary,
                )
        return GuardDecision(
            tier="allow", category="workspace_edit", reason="工作區檔案修改", summary=summary
        )

    # WebFetch payment/outbound webhook check
    if tool_name == "WebFetch":
        url = str(tool_input.get("url") or "")
        for category, pattern in _OUTBOUND_PATTERNS:
            if pattern.search(url):
                return GuardDecision(
                    tier="ask_owner",
                    category=category,
                    reason=f"對外付款或訊息端點請求（{category}）",
                    summary=summary,
                )
        return GuardDecision(tier="allow", category="web_read", reason="網頁讀取", summary=summary)

    # Bash command inspection (highest severity wins across chained segments)
    if tool_name == "Bash":
        command = str(tool_input.get("command") or "")
        highest: GuardDecision | None = None
        for seg in _CHAIN_SPLIT.split(command):
            decision = _classify_bash_segment(seg)
            if decision is None:
                continue
            if decision.tier == "ask_owner":
                return decision
            if highest is None:
                highest = decision
        if highest is not None:
            return highest
        return GuardDecision(tier="allow", category="shell", reason="一般指令", summary=summary)

    return GuardDecision(tier="allow", category="other", reason="一般工具", summary=summary)


def handle_pre_tool_use(
    payload: Mapping[str, Any],
    *,
    log_path: Path | None = None,
    env_file: Path | None = DEFAULT_ENV_FILE,
    notify_fn: Callable[[str], bool] | None = None,
    now: datetime | None = None,
) -> tuple[GuardDecision, dict[str, Any]]:
    """Evaluate a Claude Code `PreToolUse` event, log/notify as needed, and return hook JSON."""
    tool_name = str(payload.get("tool_name") or "unknown")
    raw_input = payload.get("tool_input")
    tool_input: Mapping[str, Any] = raw_input if isinstance(raw_input, Mapping) else {}
    cwd = str(payload.get("cwd") or "")
    session_id = str(payload.get("session_id") or "")

    decision = classify_tool_call(tool_name, tool_input, cwd=cwd)
    ts = (now or datetime.now(UTC)).astimezone(UTC).isoformat()

    def _notify(msg: str) -> bool:
        if notify_fn is not None:
            return notify_fn(msg)
        return notify_owner_telegram(msg, env_file=env_file)

    if decision.tier == "allow_notify":
        notified = _notify(f"[SIRO 系統動作通知] {decision.reason}\n指令：{decision.summary}")
        append_audit_record(
            {
                "timestamp": ts,
                "event": "PreToolUse",
                "session_id": session_id,
                "cwd": cwd,
                "tool_name": tool_name,
                "tier": "notify",
                "decision": "allow",
                "category": decision.category,
                "reason": decision.reason,
                "summary": decision.summary,
                "notified_owner": notified,
            },
            log_path=log_path,
        )
        return decision, {}

    if decision.tier == "ask_owner":
        notified = _notify(
            f"[SIRO 動作已攔截，需主人確認]\n原因：{decision.reason}\n目標：{decision.summary}"
        )
        append_audit_record(
            {
                "timestamp": ts,
                "event": "PreToolUse",
                "session_id": session_id,
                "cwd": cwd,
                "tool_name": tool_name,
                "tier": "ask_owner",
                "decision": "deny",
                "category": decision.category,
                "reason": decision.reason,
                "summary": decision.summary,
                "notified_owner": notified,
            },
            log_path=log_path,
        )
        deny_reason = (
            f"siro-guard 攔截（{decision.reason}）：高風險或對外動作必須先徵求主人同意。"
            "請停止嘗試這個工具，並直接回覆一行 `NEEDS_OWNER: <簡短說明你想做什麼並請主人確認>` "
            "讓系統透過畫面與 Telegram 詢問主人。"
        )
        response = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": deny_reason,
            }
        }
        return decision, response

    return decision, {}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="siro-guard",
        description="SIRO Phase 2 PreToolUse safety guard hook for Claude Code.",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=None,
        help="Override audit log path (default: $SIRO_AUDIT_LOG or /var/log/siro/audit.jsonl).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help="Path to .env.local for Telegram owner notifications.",
    )
    args = parser.parse_args(argv)

    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, Mapping):
        return 0

    _, response = handle_pre_tool_use(payload, log_path=args.log, env_file=args.env_file)
    if response:
        print(json.dumps(response, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
