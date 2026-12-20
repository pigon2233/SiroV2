"""Opt-in, one-question Claude help. Never pass a Pups prompt or tool replay to the CLI."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta

from siro.adapters.models.claude_cli import ClaudeRateLimited
from siro.adapters.models.router import ClaudeBudget, RouteStatus, classify_user_text
from siro.ports.models import CancellationToken, LanguageModel, ModelChunk, ModelRequest, Privacy

_LOG = logging.getLogger(__name__)
_EXPLICIT = re.compile(
    r"^(?:請|请|讓|讓我問|問)?\s*claude(?:\s*(?:協助|幫忙|回答))?[\s:：,，]+",  # noqa: RUF001
    re.I,
)
_TECHNICAL = re.compile(
    r"程式碼|函式|函數|演算法|重構|除錯|系統架構|debug|refactor|implement|python|javascript|typescript",
    re.I,
)
_PRIVATE = re.compile(
    r"(?:不要|禁止|不准|不能|別).{0,10}(?:上傳|外送|外傳|送出|雲端|claude)|(?:僅|只).{0,5}本機|"
    r"local.only|私密|個資|私人|住址|電話|"
    r"錄音|螢幕|攝影機|密鑰|金鑰|憑證|password|secret|token|cookie|authorization|bearer|"
    r"sk-[\w-]+|gh[pousr]_|/home/|[A-Z]:\\|https?://|@|\d{8,}",
    re.I,
)


def _task(text: str) -> tuple[str, bool] | None:
    text = text.strip()
    if not 2 <= len(text) <= 2000 or _PRIVATE.search(text) or classify_user_text(text) == "local":
        return None
    explicit = _EXPLICIT.match(text)
    if explicit:
        question = text[explicit.end() :].strip()
        return (question, True) if len(question) >= 2 else None
    if _TECHNICAL.search(text) and classify_user_text(text) == "reason":
        return text, False
    return None


class PupsAssist:
    """Only main turns selected before prompt assembly are eligible. No side-job fallback."""

    def __init__(
        self,
        local: LanguageModel,
        claude: LanguageModel,
        budget: ClaudeBudget,
        *,
        enabled: Callable[[], bool],
        recoverable: tuple[type[Exception], ...],
        wait_seconds: float = 60,
        on_status: Callable[[RouteStatus], None] | None = None,
        on_notice: Callable[[ModelRequest, str], Awaitable[None]] | None = None,
    ) -> None:
        self.name = f"{local.name}+claude-assist"
        self._local = local
        self._claude = claude
        self._budget = budget
        self._enabled = enabled
        self._recoverable: tuple[type[Exception], ...] = (TimeoutError, *recoverable)
        self._wait = wait_seconds
        self._status = on_status
        self._notice = on_notice

    def turn_privacy(self, text: str, mode: str) -> Privacy:
        task = _task(text)
        if task and (mode == "text" or task[1]) and self._enabled() and self._budget.peek().allowed:
            return Privacy.CLOUD_ALLOWED
        return Privacy.LOCAL_ONLY

    async def _announce(self, request: ModelRequest, name: str, notice: str) -> None:
        if self._status:
            self._status(RouteStatus(name, notice, None))
        if self._notice and notice:
            await self._notice(request, notice)

    async def _watch_cloud(self, cancellation: CancellationToken) -> None:
        while self._enabled() and not cancellation.cancelled:
            await asyncio.sleep(0.05)
        cancellation.cancel()

    async def _answer(self, request: ModelRequest, cancellation: CancellationToken) -> str:
        # The one-shot CLI returns a single text chunk, never a SIRO tool call.
        answer = ""
        async for chunk in self._claude.stream(request, cancellation):
            if chunk.tool_call is not None:
                raise PermissionError("assistant may not dispatch tools")
            if chunk.kind == "text":
                answer += chunk.text
        return answer

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        if cancellation.cancelled:
            return
        task = None
        if (
            request.privacy is Privacy.CLOUD_ALLOWED
            and request.conversation_id
            and request.messages
            and request.messages[-1].role == "user"
            and self._enabled()
        ):
            task = _task(request.messages[-1].content)
        if task is None or not self._budget.peek().allowed:
            await self._announce(request, self._local.name, "")
            async for chunk in self._local.stream(request, cancellation):
                yield chunk
            return

        question, explicit = task
        local_error: Exception | None = None
        if not explicit:
            await self._announce(request, self._local.name, "")
            emitted = False
            try:
                async with asyncio.timeout(self._wait) as deadline:
                    async for chunk in self._local.stream(request, cancellation):
                        if cancellation.cancelled:
                            return
                        if not emitted:
                            deadline.reschedule(None)
                            emitted = True
                        yield chunk
                return
            except self._recoverable as exc:
                if emitted:
                    raise
                local_error = exc
        if cancellation.cancelled or not self._enabled():
            if local_error is not None and not cancellation.cancelled:
                raise local_error
            return
        reserved = await self._budget.try_reserve()
        if reserved.allowed:
            await self._announce(request, self._claude.name, "Claude 協作中，只傳送這次的問題。")  # noqa: RUF001
            if cancellation.cancelled or not self._enabled():
                return
            minimal = ModelRequest(
                question, request.generation_id, Privacy.CLOUD_ALLOWED, request.max_output_tokens
            )
            _LOG.info(
                "Claude assist: cloud_allowed question bytes=%d policy=v1", len(question.encode())
            )
            guard = asyncio.create_task(self._watch_cloud(cancellation))
            job = asyncio.create_task(self._answer(minimal, cancellation))
            try:
                await asyncio.wait((job, guard), return_when=asyncio.FIRST_COMPLETED)
                if guard.done() or cancellation.cancelled or not self._enabled():
                    return
                answer = job.result()
                if answer:
                    yield ModelChunk("text", answer)
                    yield ModelChunk("finished")
                    return
            except ClaudeRateLimited as exc:
                await self._budget.note_rate_limit(
                    exc.retry_at or datetime.now(UTC) + timedelta(minutes=15)
                )
            except PermissionError:
                raise
            except (OSError, RuntimeError, TimeoutError):
                _LOG.warning("Claude assist unavailable")
            finally:
                guard.cancel()
                job.cancel()
                await asyncio.gather(job, guard, return_exceptions=True)
        if cancellation.cancelled:
            return
        if local_error is not None:
            await self._announce(request, self.name, "本機未能完成，Claude 協作也暫時無法使用。")  # noqa: RUF001
            raise local_error
        await self._announce(request, self._local.name, "Claude 暫時無法使用，改由本機回答。")  # noqa: RUF001
        async for chunk in self._local.stream(request, cancellation):
            yield chunk
