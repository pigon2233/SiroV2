"""SIRO Phase 2 persistent audit log (`PostToolUse` hook -> `/var/log/siro/audit.jsonl`).

Every shell command, file edit, and tool invocation performed by SIRO's background brain
is appended as a single redacted JSON line so any past action can be inspected by timestamp.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_AUDIT_LOG = Path("/var/log/siro/audit.jsonl")
FALLBACK_AUDIT_LOG = Path.home() / "siro" / "logs" / "audit.jsonl"

_SECRET_KV = re.compile(
    r"(?i)((?:api[_-]?key|token|secret|password|passwd|authorization)[\"']?\s*[:=]\s*[\"']?)"
    r"(?!bearer\s)[^\s\"',;]+"
)
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+")
_TG_BOT_URL = re.compile(r"(https?://api\.telegram\.org/bot)[^/\s\"']+")
_ANTHROPIC_KEY = re.compile(r"\bsk-(?:ant|proj|live|test)-[A-Za-z0-9_\-]{12,}\b")

MAX_FIELD_CHARS = 500
MAX_SUMMARY_CHARS = 240


def redact_text(text: str, limit: int = MAX_FIELD_CHARS) -> str:
    """Collapse whitespace, mask secrets/tokens, and bound length."""
    cleaned = " ".join(str(text).split())
    cleaned = _TG_BOT_URL.sub(r"\1***", cleaned)
    cleaned = _ANTHROPIC_KEY.sub("sk-***", cleaned)
    cleaned = _BEARER.sub(r"\1***", _SECRET_KV.sub(r"\1***", cleaned))
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def redact_value(value: Any, *, depth: int = 0) -> Any:
    """Recursively redact strings inside dicts/lists for safe JSONL storage."""
    if depth > 4:
        return "<truncated>"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 24:
                out["_truncated_keys"] = len(value) - idx
                break
            key_str = str(k)
            if any(
                tok in key_str.lower()
                for tok in ("password", "secret", "token", "api_key", "authorization")
            ):
                out[key_str] = "***"
            else:
                out[key_str] = redact_value(v, depth=depth + 1)
        return out
    if isinstance(value, list):
        return [redact_value(item, depth=depth + 1) for item in value[:20]]
    return value


def summarize_tool_input(tool_name: str, tool_input: Mapping[str, Any]) -> str:
    """Extract the primary human-readable target (command, file_path, url, pattern)."""
    for key in ("command", "file_path", "path", "url", "pattern", "query", "description"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return redact_text(val, limit=MAX_SUMMARY_CHARS)
    if not tool_input:
        return tool_name
    try:
        return redact_text(json.dumps(tool_input, ensure_ascii=False), limit=MAX_SUMMARY_CHARS)
    except (TypeError, ValueError):
        return tool_name


def resolve_audit_log_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    env_path = os.environ.get("SIRO_AUDIT_LOG", "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_AUDIT_LOG


def append_audit_record(
    record: Mapping[str, Any],
    *,
    log_path: Path | None = None,
) -> Path | None:
    """Append one JSONL record to the audit log (falls back to ~/siro/logs if needed)."""
    target = resolve_audit_log_path(log_path)
    line = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"

    candidates = [target]
    if log_path is None and target == DEFAULT_AUDIT_LOG:
        candidates.append(FALLBACK_AUDIT_LOG)

    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            return path
        except OSError:
            continue
    return None


def _extract_ok(tool_response: Any) -> bool:
    if isinstance(tool_response, Mapping):
        if tool_response.get("is_error") is True or tool_response.get("isError") is True:
            return False
        exit_code = tool_response.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            return False
        stderr = tool_response.get("stderr")
        if isinstance(stderr, str) and tool_response.get("interrupted") is True:
            return False
    return True


def handle_post_tool_use(
    payload: Mapping[str, Any],
    *,
    log_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Convert a Claude Code `PostToolUse` hook payload into a persisted audit record."""
    ts = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
    tool_name = str(payload.get("tool_name") or "unknown")
    raw_input = payload.get("tool_input")
    tool_input: Mapping[str, Any] = raw_input if isinstance(raw_input, Mapping) else {}
    tool_response = payload.get("tool_response")

    record: dict[str, Any] = {
        "timestamp": ts,
        "event": str(payload.get("hook_event_name") or "PostToolUse"),
        "session_id": str(payload.get("session_id") or ""),
        "cwd": str(payload.get("cwd") or ""),
        "tool_name": tool_name,
        "summary": summarize_tool_input(tool_name, tool_input),
        "tool_input": redact_value(tool_input),
        "ok": _extract_ok(tool_response),
    }
    file_path = tool_input.get("file_path") or tool_input.get("path")
    if isinstance(file_path, str) and file_path.strip():
        record["file_path"] = redact_text(file_path, limit=300)

    append_audit_record(record, log_path=log_path)
    return record


def _parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def query_audit_log(
    log_path: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    tool_name: str | None = None,
    tier: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Filter audit records by time window, tool name, or guard tier."""
    if not log_path.is_file():
        return []
    since_dt = _parse_iso(since) if since else None
    until_dt = _parse_iso(until) if until else None
    matches: list[dict[str, Any]] = []

    for raw in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        item_ts = _parse_iso(str(item.get("timestamp") or ""))
        if since_dt is not None and (item_ts is None or item_ts < since_dt):
            continue
        if until_dt is not None and (item_ts is None or item_ts > until_dt):
            continue
        if tool_name and str(item.get("tool_name") or "").lower() != tool_name.lower():
            continue
        if tier and str(item.get("tier") or "").lower() != tier.lower():
            continue
        matches.append(item)

    if limit > 0 and len(matches) > limit:
        return matches[-limit:]
    return matches


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="siro-audit",
        description="SIRO Phase 2 PostToolUse audit logger and audit.jsonl query tool.",
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=None,
        help="Path to audit.jsonl (default: $SIRO_AUDIT_LOG or /var/log/siro/audit.jsonl).",
    )
    parser.add_argument(
        "--query",
        action="store_true",
        help="Query existing audit records instead of reading a hook event from stdin.",
    )
    parser.add_argument("--since", default=None, help="ISO-8601 start timestamp filter.")
    parser.add_argument("--until", default=None, help="ISO-8601 end timestamp filter.")
    parser.add_argument("--tool", default=None, help="Filter by tool name (e.g. Bash, Edit).")
    parser.add_argument("--tier", default=None, help="Filter by guard tier (notify, ask_owner).")
    parser.add_argument("--limit", type=int, default=50, help="Maximum records to return.")
    args = parser.parse_args(argv)

    if args.query:
        path = resolve_audit_log_path(args.log)
        rows = query_audit_log(
            path,
            since=args.since,
            until=args.until,
            tool_name=args.tool,
            tier=args.tier,
            limit=args.limit,
        )
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if isinstance(payload, Mapping):
        handle_post_tool_use(payload, log_path=args.log)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
