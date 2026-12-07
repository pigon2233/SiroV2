"""Chat through Antigravity CLI (``SIRO_BRAIN_CHAT=agy``): agy speaks, local model is fallback.

Wraps the conversation model. The prompt SIRO already builds (persona, memory, history) goes to
the owner's logged-in ``agy`` CLI in print mode (``agy -p``); output chunks stream through
``SpokenText`` into the normal reply and TTS path. Any failure before the first token (CLI
missing, timeout, non-zero exit, empty reply) hands that same request to the wrapped local model
and records why.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from siro.brain.chat import INSTRUCTION, LOG_NAME, SpokenText, _clean, render, request_source
from siro.ports.models import CancellationToken, LanguageModel, ModelChunk, ModelRequest, Privacy

log = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 24_000


def find_agy_binary(env: Mapping[str, str] | None = None) -> Path | None:
    """Locate the ``agy`` CLI binary from env, PATH, or standard Windows install locations."""
    values = os.environ if env is None else env
    if configured := values.get("SIRO_AGY_BIN"):
        candidate = Path(configured)
        return candidate if candidate.is_file() else None
    for name in ("agy", "agy.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    win_default = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if win_default.is_file():
        return win_default
    wsl_users = Path("/mnt/c/Users")
    if wsl_users.is_dir():
        for user_dir in sorted(wsl_users.iterdir()):
            candidate = user_dir / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
            if candidate.is_file():
                return candidate
    return None


def _build_prompt(request: ModelRequest) -> str:
    system, conversation = render(request)
    prefix = f"【SIRO 設定】\n{system}\n\n" if system else ""
    body = conversation
    budget = MAX_PROMPT_CHARS - len(prefix) - len(INSTRUCTION)
    if budget > 0 and len(body) > budget:
        body = body[-budget:]
    return prefix + body + INSTRUCTION


class AgyChatModel:
    """LanguageModel wrapper routing owner chat through ``agy -p`` with local fallback."""

    def __init__(
        self,
        inner: LanguageModel,
        data_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        cloud_enabled: Callable[[], bool] | None = None,
        binary: Path | None = None,
    ) -> None:
        values = os.environ if env is None else env
        self._inner = inner
        self._binary = binary if binary is not None else find_agy_binary(values)
        self._log_path = data_dir / LOG_NAME
        self._dir = data_dir / "brain-agy"
        self._cloud_enabled = cloud_enabled or (lambda: True)
        self._first_token = float(values.get("SIRO_CHAT_AGY_TIMEOUT", "25"))
        self._total = float(values.get("SIRO_CHAT_AGY_TOTAL_TIMEOUT", "120"))
        self.name = inner.name
        self.last_fallback: dict[str, object] | None = None
        self.last_chat: dict[str, object] | None = None

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._inner, attribute)

    def status(self) -> dict[str, object]:
        return {
            "chat_route": "agy",
            "chat_binary": str(self._binary) if self._binary else None,
            "chat_last_fallback": self.last_fallback,
            "chat_last": self.last_chat,
        }

    def _skip_reason(self, request: ModelRequest) -> str:
        if request.privacy is not Privacy.CLOUD_ALLOWED:
            return "privacy_local_only"
        if not self._cloud_enabled():
            return "cloud_switch_off"
        if self._binary is None or not self._binary.is_file():
            return "cli_missing"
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
        if request_source(request) != "chat":
            self._record({"route": "local", "source": "background"}, remember=False)
            async for chunk in self._inner.stream(request, cancellation):
                yield chunk
            return
        if reason := self._skip_reason(request):
            self._record({"fallback": reason})
            async for chunk in self._inner.stream(request, cancellation):
                yield chunk
            return
        emitted = False
        failure = ""
        async with contextlib.aclosing(self._agy(request, cancellation)) as source:
            async for chunk in source:
                if chunk.kind == "text" and chunk.text:
                    emitted = True
                if chunk.kind == "failed":
                    failure = chunk.text
                    break
                yield chunk
        if not failure:
            return
        if emitted:
            yield ModelChunk("finished")
            return
        self._record({"fallback": failure})
        async for chunk in self._inner.stream(request, cancellation):
            yield chunk

    def _argv(self, prompt: str) -> list[str]:
        assert self._binary is not None
        timeout_s = max(5, int(self._total))
        return [str(self._binary), "--print-timeout", f"{timeout_s}s", "-p", prompt]

    async def _agy(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncGenerator[ModelChunk, None]:
        prompt = _build_prompt(request)
        self._dir.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        first_at: float | None = None
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self._argv(prompt),
                cwd=str(self._dir),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=1 << 22,
            )
            assert process.stdout is not None
            spoken = SpokenText()
            streamed = ""
            while True:
                if cancellation.cancelled:
                    return
                wait = (
                    self._first_token - (time.perf_counter() - started)
                    if first_at is None
                    else self._total - (time.perf_counter() - started)
                )
                try:
                    raw = await asyncio.wait_for(process.stdout.read(256), max(wait, 0.1))
                except TimeoutError:
                    yield ModelChunk("failed", "timeout")
                    return
                if not raw:
                    break
                piece = raw.decode("utf-8", "replace")
                if not piece:
                    continue
                if first_at is None:
                    first_at = time.perf_counter() - started
                if cleaned := spoken.feed(piece):
                    streamed += cleaned
                    yield ModelChunk("text", cleaned)
            if tail := spoken.flush().rstrip():
                if first_at is None:
                    first_at = time.perf_counter() - started
                streamed += tail
                yield ModelChunk("text", tail)
            code = await process.wait()
            stderr = (
                (await process.stderr.read()).decode("utf-8", "replace") if process.stderr else ""
            )
            if code != 0 and not streamed:
                yield ModelChunk("failed", "cli_error: " + _clean(stderr).strip()[:120])
                return
            if not streamed.strip():
                yield ModelChunk("failed", "empty_reply")
                return
            self._record(
                {
                    "route": "agy",
                    "first_token_s": round(first_at or 0.0, 2),
                    "total_s": round(time.perf_counter() - started, 2),
                }
            )
            yield ModelChunk("finished")
        except (OSError, ConnectionError) as error:
            yield ModelChunk("failed", f"cannot_start: {type(error).__name__}")
        finally:
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
