"""Opt-in, local-only Pack of Pups conversation adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2.sandbox import ImmutableSandboxedEnvironment
from tokenizers import Tokenizer

from siro.adapters.models.openai_compatible import ProviderOutputIncomplete, ProviderOutputTruncated
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
    ToolCall,
)

if TYPE_CHECKING:
    from siro.adapters.models.pups_runtime import Prefix, Weights

TOKENIZER_SHA = "acfb8b5f1aefe5b6705cb33f4bd82e0525efcd6c26658f26a15397696983262e"
TEMPLATE_SHA = "f8d89c92915c77f00d2fd3cf886f88d949db3685d7f870a93bf4439f0116571c"
_LIVE_MARKER = "[SIRO_LIVE_CONTEXT]\n"  # siro.core.memory.LIVE_CONTEXT_MARKER
_TOOL = re.compile(r"<tool_call>\s*<function=([\w.+-]+)>\s*(.*?)</function>\s*</tool_call>", re.S)
_ARG = re.compile(r"<parameter=([\w.-]+)>\n?([^<>]*?)\n?</parameter>\s*")


def parse_tool(text: str, request: ModelRequest) -> ToolCall:
    """Only propose one complete, declared call. Runtime still validates and authorizes."""
    match = _TOOL.fullmatch(text.strip())
    if not match:
        raise ProviderOutputIncomplete("invalid tool envelope")
    name, body = match.groups()
    tool = next((item for item in request.tools if item.name == name), None)
    if tool is None:
        raise ProviderOutputIncomplete("undeclared tool")
    props = tool.input_schema.get("properties", {})
    required = tool.input_schema.get("required", [])
    if not isinstance(props, dict) or not isinstance(required, list):
        raise ProviderOutputIncomplete("unsupported tool schema")
    args: dict[str, object] = {}
    pos = 0
    while pos < len(body):
        arg = _ARG.match(body, pos)
        if not arg:
            raise ProviderOutputIncomplete("invalid tool parameter")
        key, raw = arg.groups()
        if key in args or not isinstance(props.get(key), dict):
            raise ProviderOutputIncomplete("unexpected tool parameter")
        kind = props[key].get("type")
        value = raw if kind == "string" else json.loads(raw)
        types = {
            "string": (str,),
            "boolean": (bool,),
            "integer": (int,),
            "number": (float, int),
            "array": (list,),
            "object": (dict,),
        }
        if type(value) not in types.get(kind, ()):
            raise ProviderOutputIncomplete("tool parameter has wrong type")
        json.dumps(value, allow_nan=False)
        args[key] = value
        pos = arg.end()
    if not all(key in args for key in required):
        raise ProviderOutputIncomplete("missing tool parameter")
    return ToolCall(f"pups-{request.generation_id}-0", name, args)


class _Stopped(Exception):
    pass


@dataclass(slots=True)
class _Inference:
    cancellation: CancellationToken
    stop: threading.Event
    interrupt: Callable[[], None] | None


def _system_length(ids: list[int], live_start: int | None = None) -> int:
    """Validate consecutive system messages, then cap reuse before the dynamic tail."""
    n = 0
    while ids[n : n + 3] == [248045, 8678, 198]:  # im_start, system, newline
        try:
            end = ids.index(248046, n + 3)
        except ValueError:
            return 0
        if ids[end + 1 : end + 3] != [198, 248045] or 248045 in ids[n + 3 : end]:
            return 0
        n = end + 2
        # Without SIRO's boundary only reuse the template-generated tools/settings.
        if live_start is None:
            break
    return min(n, 3072, live_start if live_start is not None else n)


class _PrefixCache:
    """Check out one entry during inference. Only successful turns return it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._entry: tuple[str, Privacy, float, Prefix] | None = None

    def _expire(self) -> None:
        with self._lock:
            if threading.current_thread() is self._timer:
                self._entry = self._timer = None

    def take(
        self, owner: str | None, privacy: Privacy, ids: list[int], *, borrow: bool = False
    ) -> Prefix | None:
        with self._lock:
            entry = self._entry
            # Session.restore makes deep copies. A previously warmed static snapshot
            # can survive interruption without resetting its original expiry timer.
            if not borrow:
                if self._timer:
                    self._timer.cancel()
                self._entry = self._timer = None
        if entry and owner:
            key, scope, deadline, prefix = entry
            if (
                (key, scope) == (owner, privacy)
                and time.monotonic() < deadline
                and prefix.tokens == tuple(ids)
            ):
                return prefix
        return None

    def clear(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._entry = self._timer = None

    def put(self, owner: str, privacy: Privacy, prefix: Prefix, *, static: bool = False) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
            elif self._entry and self._entry[3] is prefix:
                # A successful foreground hit returns the immutable startup snapshot.
                return
            if static:
                self._entry = (owner, privacy, float("inf"), prefix)
                self._timer = None
                return
            self._entry = (owner, privacy, time.monotonic() + 300, prefix)
            self._timer = threading.Timer(300, self._expire)
            self._timer.daemon = True
            self._timer.start()


class PupsModel:
    name = "pups:qwen4-35b-a3b-ptq1_s"

    def __init__(
        self,
        model: Path,
        tokenizer: Path,
        library: Path,
        threads: int,
        *,
        cache_prefix: bool = False,
        compact_context: bool = False,
        compact_memory: bool = False,
        keep_warm: bool = False,
        foreground_priority: bool = False,
    ) -> None:
        self.model = model
        self.tokenizer = tokenizer
        self.library = library
        self.threads = threads
        self._compact_context = compact_context
        self._compact_memory = compact_memory and compact_context
        self._keep_warm = keep_warm and cache_prefix
        self._foreground_priority = foreground_priority
        self._weights: Weights | None = None
        self._format_lock = threading.Lock()
        self._busy = threading.Lock()
        self._warming: asyncio.Event | None = None
        self._warm_owner: str | None = None
        self._active: _Inference | None = None
        self._codec: Tokenizer | None = None
        self._cache = _PrefixCache() if cache_prefix else None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> PupsModel:
        def path(key: str) -> Path:
            value = Path(env.get(key, ""))
            if not value.is_absolute():
                raise ValueError(f"{key} requires an absolute path")
            return value

        threads = int(env.get("SIRO_PUPS_THREADS", "6"))
        if not 1 <= threads <= 8:
            raise ValueError("SIRO_PUPS_THREADS must be in 1..8")
        return cls(
            path("SIRO_PUPS_MODEL"),
            path("SIRO_PUPS_TOKENIZER"),
            path("SIRO_PUPS_CPU_LIBRARY"),
            threads,
            cache_prefix=env.get("SIRO_PUPS_PREFIX_CACHE") == "1",
            compact_context=env.get("SIRO_PUPS_COMPACT_CONTEXT") == "1",
            compact_memory=env.get("SIRO_PUPS_COMPACT_MEMORY") == "1",
            keep_warm=env.get("SIRO_PUPS_KEEP_WARM") == "1",
            foreground_priority=env.get("SIRO_PUPS_FOREGROUND_PRIORITY") == "1",
        )

    def _encode(self, request: ModelRequest) -> tuple[Tokenizer, list[int], int | None]:
        with self._format_lock:
            if self._codec is None:
                with self.model.open("rb") as source:
                    source.seek(10935711)
                    template = source.read(11631)
                if hashlib.sha256(template).hexdigest() != TEMPLATE_SHA:
                    raise ValueError("unexpected Pups template")
                data = self.tokenizer.read_bytes()
                if hashlib.sha256(data).hexdigest() != TOKENIZER_SHA:
                    raise ValueError("unexpected Pups tokenizer")
                self._template = ImmutableSandboxedEnvironment().from_string(template.decode())
                self._codec = Tokenizer.from_buffer(data)
                self._codec.no_truncation()
                self._codec.no_padding()
            codec = self._codec
        messages = [
            {
                "role": m.role,
                "content": m.content,
                "tool_call_id": m.tool_call_id,
                "tool_calls": [
                    {"id": c.call_id, "function": {"name": c.name, "arguments": c.arguments}}
                    for c in m.tool_calls
                ],
            }
            for m in request.messages
        ] or [{"role": "user", "content": request.prompt}]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema,
                },
            }
            for t in request.tools
        ]
        # Do not let text or tool results introduce Qwen template control tokens.
        raw = json.dumps([messages, tools], ensure_ascii=False, allow_nan=False)
        if len(raw) > 65536 or any(
            i >= 248044 for i in codec.encode(raw, add_special_tokens=False).ids
        ):
            raise ValueError("oversized prompt or control token in content")
        if self._compact_context and request.messages:
            from siro.adapters.models.pups_compact import compact_system

            messages[0]["content"] = compact_system(request, compact_memory=self._compact_memory)
        rendered = self._template.render(
            messages=messages, tools=tools, enable_thinking=False, add_generation_prompt=True
        )
        encoded = codec.encode(rendered, add_special_tokens=False)
        live_start = None
        if (
            self._cache
            and request.messages
            and request.messages[0].role == "system"
            and _LIVE_MARKER in request.messages[0].content
            and (pos := rendered.find(_LIVE_MARKER.rstrip())) >= 0
        ):
            # Exclude even a token that straddles the marker boundary.
            live_start = encoded.char_to_token(pos)
        return codec, list(encoded.ids), live_start

    def count(self, request: ModelRequest) -> int:
        return len(self._encode(request)[1]) + request.max_output_tokens

    def clear_prefix(self) -> None:
        if self._cache:
            self._cache.clear()
        self._warm_owner = None

    async def warmup(self, request: ModelRequest) -> None:
        """A single startup prefill, with no logits, message history, or tool dispatch."""
        if not self._cache or not request.conversation_id or request.privacy != Privacy.LOCAL_ONLY:
            raise ValueError("Pups warmup requires scoped local caching")
        if self._keep_warm and (
            request.generation_id != "static-prefix"
            or request.prompt
            or len(request.messages) != 2
            or request.messages[0].role != "system"
            or not request.messages[0].content.endswith(_LIVE_MARKER)
            or request.messages[0].content.count(_LIVE_MARKER) != 1
            or request.messages[1] != ModelMessage("user")
        ):
            raise ValueError("expected static startup request")
        if not self._busy.acquire(blocking=False):
            return
        ready = self._warming = asyncio.Event()
        stop = threading.Event()
        try:
            job = asyncio.get_running_loop().run_in_executor(None, self._infer, request, stop, None)
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                stop.set()
                await asyncio.gather(job, return_exceptions=True)
                self.clear_prefix()
                raise
        finally:
            self._busy.release()
            self._warming = None
            ready.set()

    def _infer(
        self,
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None] | None,
    ) -> None:
        from siro.adapters.models.pups_runtime import (
            CONTEXT,
            END,
            EOS,
            PREFILL,
            Kernel,
            Session,
            Weights,
        )

        def check() -> None:
            if stop.is_set():
                raise _Stopped

        check()
        codec, ids, live_start = self._encode(request)
        if len(ids) + request.max_output_tokens > CONTEXT:
            raise ValueError("Pups context limit exceeded")
        if send is None and live_start is None:
            raise ValueError("missing static prefix boundary")
        check()
        if self._weights is None:
            kernel = Kernel(self.library, self.threads)
            file = self.model.open("rb")
            try:
                self._weights = Weights(file, kernel, check)
            except BaseException:
                file.close()
                raise
        with ThreadPoolExecutor(max_workers=6) as readers:
            session = Session(self._weights, readers, check)
            prompt_len = len(ids)
            prefix = None
            owner = request.conversation_id
            cache = self._cache
            if self._warm_owner and (
                owner != self._warm_owner
                or request.privacy is not Privacy.LOCAL_ONLY
                or live_start is None
            ):
                cache = None
            if cache:
                n = _system_length(ids, live_start) if owner else 0
                if send is not None or not self._keep_warm:
                    prefix = cache.take(
                        owner, request.privacy, ids[:n], borrow=bool(self._warm_owner)
                    )
                if prefix:
                    session.restore(prefix)
                    ids = ids[n:]
                elif n >= 128:  # tiny prefixes do not justify an extra model pass
                    for start in range(0, n, PREFILL):
                        session.forward(ids[start : min(start + PREFILL, n)], logits=False)
                    check()
                    prefix = session.snapshot()
                    ids = ids[n:]
            if send is None:
                check()
                if cache and owner and prefix:
                    cache.put(owner, request.privacy, prefix, static=self._keep_warm)
                    self._warm_owner = owner
                return
            while len(ids) > PREFILL:
                session.forward(ids[:PREFILL], logits=False)
                ids = ids[PREFILL:]
            output: list[int] = []
            emitted = ""
            for _ in range(request.max_output_tokens):
                check()
                token = int(session.forward(ids).argmax())
                check()
                if token in (END, EOS):
                    break
                if token >= EOS and token not in (248058, 248059):
                    raise ProviderOutputIncomplete("unexpected control token")
                output.append(token)
                ids = [token]
                # The tool delimiters are dedicated tokens. Never stream their contents.
                if 248058 in output:
                    continue
                text = codec.decode(output, skip_special_tokens=False)
                if text.endswith("\ufffd"):
                    continue
                if not text.startswith(emitted) or token == 248059:
                    raise ProviderOutputIncomplete("unexpected response framing")
                if text != emitted:
                    send(ModelChunk("text", text[len(emitted) :]))
                    emitted = text
            else:
                raise ProviderOutputTruncated("Pups output reached its limit")
            if 248058 in output:
                call = parse_tool(codec.decode(output, skip_special_tokens=False), request)
                send(ModelChunk("tool_request", tool_call=call))
            elif not emitted.strip() or emitted != codec.decode(output, skip_special_tokens=False):
                raise ProviderOutputIncomplete("empty or incomplete Pups response")
            check()
            if cache and owner and prefix:
                cache.put(owner, request.privacy, prefix)
            send(ModelChunk("usage", usage_tokens=prompt_len + len(output) + 1))

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        if cancellation.cancelled:
            return
        if self._warming is not None:
            ready = asyncio.create_task(self._warming.wait())
            cancelled = asyncio.create_task(cancellation.wait())
            try:
                await asyncio.wait((ready, cancelled), return_when=asyncio.FIRST_COMPLETED)
            finally:
                ready.cancel()
                cancelled.cancel()
                await asyncio.gather(ready, cancelled, return_exceptions=True)
            if cancellation.cancelled:
                return
        loop = asyncio.get_running_loop()
        # At most one chunk per token, usage, finished, terminal status and cancellation.
        queue: asyncio.Queue[ModelChunk | Exception | None] = asyncio.Queue(
            request.max_output_tokens + 4
        )
        stop = threading.Event()

        def send(item: ModelChunk | Exception | None) -> None:
            if not stop.is_set():
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def worker() -> None:
            error = None
            try:
                self._infer(request, stop, send)
            except _Stopped:
                return
            except Exception as exc:
                error = exc
            finally:
                self._busy.release()
            if error is None:
                send(ModelChunk("finished"))
            send(error)

        async def watch() -> None:
            await cancellation.wait()
            stop.set()
            queue.put_nowait(None)

        interrupted = False

        def interrupt() -> None:
            nonlocal interrupted
            interrupted = True
            stop.set()
            queue.put_nowait(None)

        # A barge-in may arrive after cancellation but before the CPU worker's
        # next checkpoint. Only wait for that worker, never queue behind live work.
        previous = self._active
        deadline = loop.time() + 1.0
        while not self._busy.acquire(blocking=False):
            if previous is None or self._active is not previous or loop.time() >= deadline:
                raise RuntimeError("Pups model busy")
            if not (previous.cancellation.cancelled or previous.stop.is_set()):
                if not (request.conversation_id and request.messages and previous.interrupt):
                    raise RuntimeError("Pups model busy")
                previous.interrupt()
            await asyncio.sleep(0.01)
            if cancellation.cancelled:
                return
        auxiliary = (
            self._foreground_priority
            and request.privacy is Privacy.LOCAL_ONLY
            and not request.conversation_id
            and not request.messages
            and not request.tools
        )
        active = self._active = _Inference(cancellation, stop, interrupt if auxiliary else None)
        try:
            loop.run_in_executor(None, worker)
        except BaseException:
            self._active = None
            self._busy.release()
            raise
        watcher = asyncio.create_task(watch())
        try:
            while not cancellation.cancelled:
                item = await queue.get()
                if interrupted:
                    raise RuntimeError("Pups auxiliary inference preempted")
                if item is None or cancellation.cancelled:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            active.interrupt = None
            stop.set()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
