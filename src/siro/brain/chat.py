# ruff: noqa: RUF001
"""Chat through Claude (``SIRO_BRAIN_CHAT=claude``): the brain speaks, gemma is the fallback.

Wraps the conversation model. The prompt SIRO already builds (persona, memory, history) goes to
the owner's logged-in ``claude`` CLI with tools off; text deltas stream back into the normal reply
and TTS path. Any failure before the first token (CLI missing, cooldown, login, timeout, usage
limit) hands that same request to the wrapped local model and records why.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from siro.brain import workspace
from siro.brain.runner import LIMIT, BrainRunner
from siro.core.addressing import address_rule
from siro.ports.models import CancellationToken, LanguageModel, ModelChunk, ModelRequest, Privacy

log = logging.getLogger(__name__)
ROUTE_ENV = "SIRO_BRAIN_CHAT"
LOG_NAME = "brain-chat.jsonl"
WARM_SYSTEM = (
    "你是 SIRO，主人桌面上的陪伴 AI。每則訊息開頭的【SIRO 設定】是這一輪的人設、記憶與規則，"
    "一律以它為準；接著是對話，請只回覆主人最後一句話。" + address_rule()
)
STANDBY_MAX_AGE = 600.0  # a standby process older than this is recycled, not used
INSTRUCTION = (
    "\n\n（以上是 SIRO 與主人的對話。請以 SIRO 的身分回覆主人最後一句話；"
    "只輸出回覆本文，口語、簡短，不要加前綴或說明。這段會被念出來：不要表情符號、"
    "markdown、括號動作或標籤，英文能用中文說就用中文。）"
)


def route_is_claude(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(ROUTE_ENV, "local") == "claude"


def render(request: ModelRequest) -> tuple[str, str]:
    """(system prompt, conversation text) from the request the local model would have got."""
    if not request.messages:
        return "", request.prompt
    system: list[str] = []
    lines: list[str] = []
    for message in request.messages:
        if message.role == "system":
            system.append(message.content)
        elif message.role == "user":
            lines.append(f"主人：{message.content}")
        elif message.role == "assistant":
            if message.content:
                lines.append(f"SIRO：{message.content}")
            lines.extend(f"（SIRO 呼叫了工具 {call.name}）" for call in message.tool_calls)
        else:
            lines.append(f"（工具結果）{message.content}")
    return "\n\n".join(system), "\n".join(lines)


_TAG = re.compile(r"<([A-Za-z_][\w-]*)>.*?</\1>|</?[A-Za-z_][\w-]*/?>", re.S)
_MARKUP = re.compile(r"\*\*|__|`+|^#+\s*", re.M)
_PAIR = re.compile(r"<([A-Za-z_][\w-]*)>.*?</\1>", re.S)
_OPEN = re.compile(r"<([A-Za-z_][\w-]*)>")


def _clean(text: str) -> str:
    return _MARKUP.sub("", _TAG.sub("", text))


class SpokenText:
    """Streams Claude's text without what TTS would read as noise: stray tags such as
    ``<reasoning_effort>8</reasoning_effort>`` and markdown symbols. A ``<`` that may still
    open a tag is held back until it resolves (or proves to be plain text)."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, text: str) -> str:
        self._pending += text
        pending = _PAIR.sub("", self._pending)
        cut = len(pending)
        opened = [
            m for m in _OPEN.finditer(pending) if f"</{m.group(1)}>" not in pending[m.end() :]
        ]
        if opened and len(pending) - opened[-1].start() < 400:
            cut = opened[-1].start()  # an open tag waiting for its close
        elif (last := pending.rfind("<")) != -1 and re.fullmatch(r"</?[\w-]*", pending[last:]):
            cut = last  # may still become a tag
        self._pending = pending[cut:]
        return _clean(pending[:cut])

    def flush(self) -> str:
        rest, self._pending = self._pending, ""
        return _clean(rest)


def request_source(request: ModelRequest) -> str:
    """Chat for the owner's reply (conversation messages, full-size answer); the rest is
    background work (reminder intent, memory nomination, recap, touch lines) and stays local."""
    return "chat" if request.messages or request.max_output_tokens >= 512 else "background"


class ClaudeChatModel:
    def __init__(
        self,
        inner: LanguageModel,
        runner: BrainRunner,
        data_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        cloud_enabled: Callable[[], bool] | None = None,
    ) -> None:
        values = os.environ if env is None else env
        self._inner = inner
        self._runner = runner
        self._log_path = data_dir / LOG_NAME
        self._cloud_enabled = cloud_enabled or (lambda: True)
        self._model = values.get("SIRO_CHAT_CLAUDE_MODEL") or "haiku"
        self._first_token = float(values.get("SIRO_CHAT_CLAUDE_TIMEOUT", "12"))
        self._total = float(values.get("SIRO_CHAT_CLAUDE_TOTAL_TIMEOUT", "120"))
        self._dir = runner.root.parent / "brain-chat"  # no CLAUDE.md up the path: pure chat
        # Warm standby: one pre-spawned CLI waits on stdin for the next reply, then is spent;
        # a fresh one is spawned right away. Nothing carries over between replies.
        self._warm = values.get("SIRO_CHAT_CLAUDE_WARM", "1") == "1"
        self._standby: tuple[asyncio.subprocess.Process, float] | None = None
        self._spawning: asyncio.Task[None] | None = None
        self.name = inner.name
        self.last_fallback: dict[str, object] | None = None
        self.last_chat: dict[str, object] | None = None

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._inner, attribute)

    def status(self) -> dict[str, object]:
        return {
            "chat_route": "claude",
            "chat_model": self._model,
            "chat_last_fallback": self.last_fallback,
            "chat_last": self.last_chat,
            "chat_warm": self._warm,
        }

    def _skip_reason(self, request: ModelRequest) -> str:
        if request.privacy is not Privacy.CLOUD_ALLOWED:
            return "privacy_local_only"
        if not self._cloud_enabled():
            return "cloud_switch_off"
        if not self._runner.available():
            binary = self._runner.binary
            return "cli_missing" if binary is None or not binary.is_file() else "cooldown"
        return ""

    def _record(self, record: dict[str, object], *, remember: bool = True) -> None:
        record = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), **record}
        record.setdefault("source", "chat")
        if not remember:
            pass
        elif "fallback" in record:
            self.last_fallback = record
        else:
            self.last_chat = record
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            log.warning("brain chat log unavailable")

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        if request_source(request) != "chat":  # background work never leaves the machine
            self._record({"route": "local", "source": "background"}, remember=False)
            async for chunk in self._inner.stream(request, cancellation):
                yield chunk
            return
        if reason := self._skip_reason(request):
            self._record({"fallback": reason})
            async for chunk in self._inner.stream(request, cancellation):
                yield chunk
            return
        budget = self._runner._budget()
        reserved = await budget.try_reserve()
        if not reserved.allowed:
            self._record({"fallback": reserved.reason})
            async for chunk in self._inner.stream(request, cancellation):
                yield chunk
            return
        emitted = False
        failure = ""
        standby = self._take_standby() if self._warm else None
        for process in (standby, None) if standby is not None else (None,):
            failure = ""
            async with contextlib.aclosing(self._claude(request, cancellation, process)) as source:
                async for chunk in source:
                    if chunk.kind == "text" and chunk.text:
                        emitted = True
                    if chunk.kind == "failed":
                        failure = chunk.text
                        break
                    yield chunk
            if not failure or emitted or failure == "usage_limit":
                break  # a dead standby (or one that failed silently) falls to a cold spawn
        if not failure:
            return
        if failure == "usage_limit":
            await budget.note_rate_limit(datetime.now(UTC) + timedelta(seconds=900))
        if emitted:  # part of the reply is already out; end it rather than say it twice
            yield ModelChunk("finished")
            return
        self._record({"fallback": failure})
        async for chunk in self._inner.stream(request, cancellation):
            yield chunk

    def _argv(self) -> list[str]:
        return [
            str(self._runner.binary),
            "-p",
            "--model",
            self._model,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--tools",
            "",
            "--max-turns",
            "1",
            "--no-session-persistence",
        ]

    async def _spawn(self, argv: list[str]) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(self._dir),
            env=self._runner.environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1 << 22,
        )

    def _take_standby(self) -> asyncio.subprocess.Process | None:
        """The waiting standby if it is alive and fresh; a new one is started either way."""
        standby, self._standby = self._standby, None
        process = None
        if standby is not None:
            if standby[0].returncode is None and time.monotonic() - standby[1] < STANDBY_MAX_AGE:
                process = standby[0]
            else:
                _kill(standby[0])
        if self._spawning is None or self._spawning.done():
            self._spawning = asyncio.create_task(self._prepare(), name="siro-chat-standby")
        return process

    async def _prepare(self) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            system = self._dir / "warm-system.txt"
            system.write_text(WARM_SYSTEM, encoding="utf-8")
            argv = [
                *self._argv(),
                "--input-format",
                "stream-json",
                "--system-prompt-file",
                workspace.windows_path(system),
            ]
            self._standby = (await self._spawn(argv), time.monotonic())
        except OSError:
            log.warning("warm chat standby not started", exc_info=True)

    async def _claude(
        self,
        request: ModelRequest,
        cancellation: CancellationToken,
        standby: asyncio.subprocess.Process | None = None,
    ) -> AsyncGenerator[ModelChunk, None]:
        """Text chunks and a final ``finished``; ``failed`` (text = reason) on any error.

        With a warm ``standby`` the per-turn system prompt travels in the user message."""
        system, conversation = render(request)
        self._dir.mkdir(parents=True, exist_ok=True)
        system_file = self._dir / f"system-{uuid4().hex}.txt"
        argv = self._argv()
        if system and standby is None:
            system_file.write_text(system, encoding="utf-8")
            argv += ["--system-prompt-file", workspace.windows_path(system_file)]
        started = time.perf_counter()
        first_at: float | None = None
        answered_by = ""
        usage: dict[str, object] = {}
        process: asyncio.subprocess.Process | None = standby
        try:
            if process is None:
                payload = (conversation + INSTRUCTION).encode("utf-8")
                process = await self._spawn(argv)
            else:
                text = (
                    (f"【SIRO 設定】\n{system}\n\n" if system else "") + conversation + INSTRUCTION
                )
                message = {"type": "user", "message": {"role": "user", "content": text}}
                payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(payload)
            await process.stdin.drain()
            process.stdin.close()
            streamed = ""
            spoken = SpokenText()
            final = ""
            errored = False
            while True:
                if cancellation.cancelled:
                    return
                wait = (
                    self._first_token - (time.perf_counter() - started)
                    if first_at is None
                    else self._total - (time.perf_counter() - started)
                )
                try:
                    raw = await asyncio.wait_for(process.stdout.readline(), max(wait, 0.1))
                except TimeoutError:
                    yield ModelChunk("failed", "timeout")
                    return
                if not raw:
                    break
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "stream_event":
                    delta = (event.get("event") or {}).get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        if first_at is None:
                            first_at = time.perf_counter() - started
                        if text := spoken.feed(delta["text"]):
                            streamed += text
                            yield ModelChunk("text", text)
                elif kind == "assistant":
                    answered_by = str((event.get("message") or {}).get("model") or answered_by)
                elif kind == "result":
                    errored = event.get("is_error") is True
                    final = str(event.get("result") or "")
                    raw_usage = event.get("usage")
                    usage = raw_usage if isinstance(raw_usage, dict) else {}
                    models = event.get("modelUsage")
                    if isinstance(models, dict) and models:
                        answered_by = next(iter(models))
            if tail := spoken.flush().rstrip():
                streamed += tail
                yield ModelChunk("text", tail)
            code = await process.wait()
            stderr = (
                (await process.stderr.read()).decode("utf-8", "replace") if process.stderr else ""
            )
            if errored or (code != 0 and not streamed):
                detail = f"{final}\n{stderr}"
                if LIMIT.search(detail):
                    self._runner.enter_cooldown(detail)
                    yield ModelChunk("failed", "usage_limit")
                else:
                    yield ModelChunk("failed", "cli_error: " + detail.strip()[:120])
                return
            if not streamed and (cleaned := _clean(final).strip()):
                first_at = time.perf_counter() - started
                yield ModelChunk("text", cleaned)
            elif not streamed:
                yield ModelChunk("failed", "empty_reply")
                return
            self._record(
                {
                    "route": "claude",
                    "warm": standby is not None,
                    "model": answered_by or self._model,
                    "first_token_s": round(first_at or 0.0, 2),
                    "total_s": round(time.perf_counter() - started, 2),
                    "output_tokens": usage.get("output_tokens"),
                }
            )
            yield ModelChunk("finished")
        except (OSError, ConnectionError) as error:  # incl. a standby whose pipe is gone
            yield ModelChunk("failed", f"cannot_start: {type(error).__name__}")
        finally:
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            system_file.unlink(missing_ok=True)


def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
