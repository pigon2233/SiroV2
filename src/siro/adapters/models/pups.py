"""Opt-in, local-only Pack of Pups conversation adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
from collections.abc import AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2.sandbox import ImmutableSandboxedEnvironment
from tokenizers import Tokenizer

from siro.adapters.models.openai_compatible import ProviderOutputIncomplete, ProviderOutputTruncated
from siro.ports.models import CancellationToken, ModelChunk, ModelRequest, ToolCall

if TYPE_CHECKING:
    from siro.adapters.models.pups_runtime import Weights

TOKENIZER_SHA = "acfb8b5f1aefe5b6705cb33f4bd82e0525efcd6c26658f26a15397696983262e"
TEMPLATE_SHA = "f8d89c92915c77f00d2fd3cf886f88d949db3685d7f870a93bf4439f0116571c"
_TOOL = re.compile(r"<tool_call>\s*<function=([\w.-]+)>\s*(.*?)</function>\s*</tool_call>", re.S)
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


class PupsModel:
    name = "pups:qwen4-35b-a3b-ptq1_s"

    def __init__(self, model: Path, tokenizer: Path, library: Path, threads: int) -> None:
        self.model = model
        self.tokenizer = tokenizer
        self.library = library
        self.threads = threads
        self._weights: Weights | None = None
        self._format_lock = threading.Lock()
        self._busy = threading.Lock()
        self._codec: Tokenizer | None = None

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
        )

    def _encode(self, request: ModelRequest) -> tuple[Tokenizer, list[int]]:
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
        rendered = self._template.render(
            messages=messages, tools=tools, enable_thinking=False, add_generation_prompt=True
        )
        return codec, list(codec.encode(rendered, add_special_tokens=False).ids)

    def count(self, request: ModelRequest) -> int:
        return len(self._encode(request)[1]) + request.max_output_tokens

    def _infer(
        self, request: ModelRequest, stop: threading.Event, send: Callable[[ModelChunk], None]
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
        codec, ids = self._encode(request)
        if len(ids) + request.max_output_tokens > CONTEXT:
            raise ValueError("Pups context limit exceeded")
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
            send(ModelChunk("usage", usage_tokens=prompt_len + len(output) + 1))

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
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

        if not self._busy.acquire(blocking=False):
            raise RuntimeError("Pups model busy")
        try:
            loop.run_in_executor(None, worker)
        except BaseException:
            self._busy.release()
            raise
        watcher = asyncio.create_task(watch())
        try:
            while not cancellation.cancelled:
                item = await queue.get()
                if item is None or cancellation.cancelled:
                    break
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            stop.set()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
