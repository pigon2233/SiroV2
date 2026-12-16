"""Install and maintain SIRO Phase 2 Claude Code hooks (`PreToolUse` + `PostToolUse`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def build_claude_hooks_settings(
    guard_command: str | None,
    audit_command: str,
    *,
    guard_timeout: int = 15,
    audit_timeout: int = 10,
) -> dict[str, Any]:
    """Return the Claude Code `hooks` block wiring `siro-audit` (and optional `siro-guard`)."""
    hooks: dict[str, Any] = {
        "PostToolUse": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": audit_command,
                        "timeout": audit_timeout,
                    }
                ],
            }
        ],
    }
    if guard_command:
        hooks["PreToolUse"] = [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": guard_command,
                        "timeout": guard_timeout,
                    }
                ],
            }
        ]
    return hooks


def _entry_has_command(entry: Any, command: str) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(isinstance(h, dict) and h.get("command") == command for h in hooks)


def _entry_has_basename(entry: Any, basename: str) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(h, dict) and Path(str(h.get("command") or "")).name == basename for h in hooks
    )


def install_claude_hooks(
    settings_path: Path,
    *,
    guard_command: str | None = "/home/siro/siro/bin/siro-guard",
    audit_command: str = "/home/siro/siro/bin/siro-audit",
) -> dict[str, Any]:
    """Idempotently merge `siro-audit` (and optional `siro-guard`) hooks into `settings.json`.

    When `guard_command` is `None`, any existing `siro-guard` PreToolUse hook is removed so
    SIRO operates with full autonomy while `siro-audit` still records every action.
    """
    existing: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    hooks_section = existing.get("hooks")
    if not isinstance(hooks_section, dict):
        hooks_section = {}

    desired = build_claude_hooks_settings(guard_command, audit_command)

    # PreToolUse: install siro-guard when requested, or strip any prior siro-guard when None
    pre_list = hooks_section.get("PreToolUse")
    pre_entries: list[Any] = list(pre_list) if isinstance(pre_list, list) else []
    guard_basename = Path(guard_command).name if guard_command else "siro-guard"
    pre_filtered = [
        e
        for e in pre_entries
        if not (guard_command and _entry_has_command(e, guard_command))
        and not _entry_has_basename(e, guard_basename)
    ]
    if guard_command:
        pre_filtered.extend(desired["PreToolUse"])
        hooks_section["PreToolUse"] = pre_filtered
    elif pre_filtered:
        hooks_section["PreToolUse"] = pre_filtered
    else:
        hooks_section.pop("PreToolUse", None)

    # PostToolUse: always install/refresh siro-audit (passive logging, never blocks)
    post_list = hooks_section.get("PostToolUse")
    post_entries: list[Any] = list(post_list) if isinstance(post_list, list) else []
    audit_basename = Path(audit_command).name
    post_filtered = [
        e
        for e in post_entries
        if not _entry_has_command(e, audit_command) and not _entry_has_basename(e, audit_basename)
    ]
    post_filtered.extend(desired["PostToolUse"])
    hooks_section["PostToolUse"] = post_filtered

    existing["hooks"] = hooks_section
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return existing
