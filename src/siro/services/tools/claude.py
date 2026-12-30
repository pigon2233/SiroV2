"""Claude as a tool: SIRO's own model stays the mind and hands Claude a task when it needs one.

Claude (Haiku, through the logged-in `claude` CLI) answers read-only in an empty scratch
directory, with only the WebSearch tool for the research path. Only the task text is sent (no
chat history or memories); its network use is not visible to SIRO, and the activity monitor
says so. The child gets the restricted environment only. The tool name stays `claude.ask` so
saved runs, the catalog and the UI keep working.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from siro.adapters.models.claude_cli import ClaudeRateLimited, interpret_cli_result
from siro.adapters.models.router import (
    current_shared_claude_budget,
    shared_claude_budget_from_env,
)
from siro.host import resolve_claude_binary
from siro.ports.models import ToolDefinition
from siro.services.tools.execution import (
    ExecutionContext,
    execute_bounded_argv,
    restricted_environment,
)

CLAUDE_TOOL = "claude.ask"
MAX_TASK = 2000
MAX_ANSWER = 8000
TIMEOUT_SECONDS = 240
DEFAULT_MODEL = "claude-haiku-5-5"
SYSTEM_PROMPT = "Answer the user's task directly and briefly. Do not ask questions."
Runner = Callable[..., Awaitable[dict[str, object]]]
CLAUDE_DEFINITION = ToolDefinition(
    CLAUDE_TOOL,
    "Ask Claude, a stronger cloud model that can search the live web, to look something up or "
    "work through a multi-step task. It is read-only and slower than you. Use it for current "
    "facts (weather, news, prices, schedules) or careful research, not for small talk. Send "
    "only the task in your own words; it returns a text answer with source links.",
    {
        "type": "object",
        "properties": {"task": {"type": "string", "minLength": 2, "maxLength": MAX_TASK}},
        "required": ["task"],
        "additionalProperties": False,
    },
)
PROMPT = (
    "你是 SIRO 的研究助手。用繁體中文簡潔回答下面的任務，"  # noqa: RUF001
    "每個事實後面附上你實際讀到的來源網址；不確定就說不確定，不要編造。"  # noqa: RUF001
    "這是唯讀任務，不要修改任何檔案。\n\n任務："  # noqa: RUF001
)


class ClaudeUnavailable(RuntimeError):
    """Claude gave no answer (not logged in, offline, quota or a crash)."""


def claude_model() -> str:
    return os.environ.get("SIRO_CLAUDE_MODEL") or DEFAULT_MODEL


def claude_binary() -> Path | None:
    return resolve_claude_binary()


def claude_ready(binary: Path | None = None) -> bool:
    """The CLI is installed; login is only proven by a call that succeeds."""
    binary = binary or claude_binary()
    return binary is not None and binary.is_file()


async def ask_claude(
    arguments: dict[str, object],
    context: ExecutionContext | None = None,
    *,
    model: str = DEFAULT_MODEL,
    binary: Path | None = None,
    run: Runner = execute_bounded_argv,
    prefix: str = PROMPT,
    limit: int = MAX_TASK,
    search: bool = True,
) -> dict[str, object]:
    task = arguments.get("task")
    if not isinstance(task, str) or not 2 <= len(task.strip()) <= limit:
        raise ValueError("claude.ask requires a task of 2-2000 characters")
    binary = binary or claude_binary()
    if binary is None:
        raise ClaudeUnavailable("claude CLI not found")
    budget = current_shared_claude_budget()
    if budget is None and os.environ.get("SIRO_DATA_DIR"):
        budget = shared_claude_budget_from_env()
    if budget is not None:
        reserved = await budget.try_reserve()
        if not reserved.allowed:
            raise ClaudeUnavailable(f"claude unavailable: {reserved.reason}")
    environment = restricted_environment(("SIRO_CLAUDE_BIN", "CLAUDE_CONFIG_DIR"))
    with tempfile.TemporaryDirectory(prefix="siro-claude-") as scratch:
        argv = (
            str(binary),
            "-p",
            "--model",
            model,
            "--output-format",
            "json",
            "--tools",
            "WebSearch" if search else "",
            "--system-prompt",
            SYSTEM_PROMPT,
            *(("--allowedTools", "WebSearch") if search else ()),
            "--no-session-persistence",
            prefix + task.strip(),
        )
        result = await run(
            argv,
            cwd=Path(scratch),
            environment=environment,
            timeout=TIMEOUT_SECONDS,
            context=context,
        )
    try:
        answer = interpret_cli_result(result)
    except ClaudeRateLimited as error:
        if budget is not None:
            until = error.retry_at or (datetime.now(UTC) + timedelta(seconds=900))
            await budget.note_rate_limit(until)
        raise ClaudeUnavailable("claude did not return an answer") from error
    except Exception as error:
        raise ClaudeUnavailable("claude did not return an answer") from error
    if not answer:
        raise ClaudeUnavailable("claude did not return an answer")
    return {"answer": answer[:MAX_ANSWER], "truncated": len(answer) > MAX_ANSWER, "model": model}
