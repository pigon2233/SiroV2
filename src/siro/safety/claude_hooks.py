"""Install and maintain SIRO Phase 2 Claude Code hooks (`PreToolUse` + `PostToolUse`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def build_claude_hooks_settings(
    guard_command: str,
    audit_command: str,
    *,
    guard_timeout: int = 15,
    audit_timeout: int = 10,
) -> dict[str, Any]:
    """Return the Claude Code `hooks` block wiring `siro-guard` and `siro-audit`."""
    return {
        "PreToolUse": [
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
        ],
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


def _entry_has_command(entry: Any, command: str) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(isinstance(h, dict) and h.get("command") == command for h in hooks)


def install_claude_hooks(
    settings_path: Path,
    *,
    guard_command: str = "/home/siro/siro/bin/siro-guard",
    audit_command: str = "/home/siro/siro/bin/siro-audit",
) -> dict[str, Any]:
    """Idempotently merge `siro-guard` and `siro-audit` hooks into a Claude `settings.json`."""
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
    for event_name, target_cmd in (
        ("PreToolUse", guard_command),
        ("PostToolUse", audit_command),
    ):
        current_list = hooks_section.get(event_name)
        entries: list[Any] = list(current_list) if isinstance(current_list, list) else []
        # Replace any prior entry referencing the same hook command (or basename siro-guard/audit)
        basename = Path(target_cmd).name
        filtered = [
            e
            for e in entries
            if not _entry_has_command(e, target_cmd)
            and not (
                isinstance(e, dict)
                and isinstance(e.get("hooks"), list)
                and any(
                    isinstance(h, dict) and Path(str(h.get("command") or "")).name == basename
                    for h in e["hooks"]
                )
            )
        ]
        filtered.extend(desired[event_name])
        hooks_section[event_name] = filtered

    existing["hooks"] = hooks_section
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return existing
