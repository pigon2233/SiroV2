"""SIRO Phase 2 safety net: audit logging, PreToolUse guard, and Claude hook config."""

from __future__ import annotations

from siro.safety.audit import (
    DEFAULT_AUDIT_LOG,
    append_audit_record,
    handle_post_tool_use,
    query_audit_log,
    redact_text,
    redact_value,
)
from siro.safety.claude_hooks import (
    build_claude_hooks_settings,
    install_claude_hooks,
)
from siro.safety.guard import (
    GuardDecision,
    classify_tool_call,
    handle_pre_tool_use,
)

__all__ = [
    "DEFAULT_AUDIT_LOG",
    "GuardDecision",
    "append_audit_record",
    "build_claude_hooks_settings",
    "classify_tool_call",
    "handle_post_tool_use",
    "handle_pre_tool_use",
    "install_claude_hooks",
    "query_audit_log",
    "redact_text",
    "redact_value",
]
