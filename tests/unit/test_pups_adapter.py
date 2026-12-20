"""Adapter boundaries, no model files, network or actual tool execution."""

import asyncio
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

import numpy as np
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.adapters.models.pups import PupsModel, _PrefixCache, _Stopped, _system_length, parse_tool
from siro.adapters.models.pups_runtime import END, FloatArray, Prefix, Session, Weights
from siro.adapters.models.router import choose_conversation_model
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
    ToolDefinition,
)

NOTE = ToolDefinition(
    "read_note",
    "Test",
    {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
)
CALL = (
    "<tool_call>\n<function=read_note>\n<parameter=id>\nT-17\n"
    "</parameter>\n</function>\n</tool_call>"
)


def test_opt_in_is_local_even_when_cloud_is_configured(tmp_path: Path) -> None:
    env = {
        "SIRO_PUPS_ENABLED": "1",
        "SIRO_PUPS_MODEL": str(tmp_path / "weights.gguf"),
        "SIRO_PUPS_CPU_LIBRARY": str(tmp_path / "cpu.so"),
        "SIRO_PUPS_TOKENIZER": str(tmp_path / "tokenizer.json"),
        "SIRO_OPENAI_API_KEY": "unused",
        "SIRO_OPENAI_MODEL": "unused",
        "SIRO_MODEL_ROUTER": "1",
        "SIRO_CHAT_ROUTE": "claude",
    }
    choice = choose_conversation_model(env, data_dir=tmp_path)
    assert isinstance(choice.model, PupsModel)
    assert choice.model._cache is None
    assert not choice.model._keep_warm
    assert PupsModel.from_env({**env, "SIRO_PUPS_KEEP_WARM": "1"})._cache is None
    assert PupsModel.from_env({**env, "SIRO_PUPS_PREFIX_CACHE": "1"})._cache is not None
    assert choice.privacy is Privacy.LOCAL_ONLY
    assert choice.cloud_model is None and not choice.routed
    del env["SIRO_PUPS_CPU_LIBRARY"]
    with pytest.raises(ValueError, match="SIRO_PUPS_CPU_LIBRARY"):
        choose_conversation_model(env, data_dir=tmp_path)


def test_tool_output_is_a_proposal_only() -> None:
    call = parse_tool(CALL, ModelRequest("read", "test", tools=(NOTE,)))
    assert call.name == "read_note"
    assert call.arguments == {"id": "T-17"}
    browser = ToolDefinition("browser.navigate+read", "Test", NOTE.input_schema)
    assert (
        parse_tool(
            CALL.replace("read_note", browser.name), ModelRequest("read", "test", tools=(browser,))
        ).name
        == browser.name
    )


def test_prefix_boundary_excludes_user_history_and_later_system_text() -> None:
    system = [248045, 8678, 198, 123, END, 198]
    user = [248045, 846, 198, 456, END, 198]
    assert _system_length(system * 2 + user + system) == 6
    assert _system_length(system * 2 + user + system, 10) == 10
    assert _system_length(system * 2 + user + system, 20) == 12
    assert _system_length(user + system) == 0
    assert _system_length(system[:-2] + user) == 0
    assert _system_length(system) == 0
    assert _system_length(system * 600 + user, 3200) == 3072


def test_prefix_scope_expiry_and_single_use(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _PrefixCache()
    saved = Prefix((1, 2), {}, {}, {}, {})
    local = Privacy.LOCAL_ONLY
    for owner, privacy, tokens in (
        ("a", local, [1, 3]),
        ("a", Privacy.CLOUD_ALLOWED, [1, 2]),
        ("b", local, [1, 2]),
        (None, local, [1, 2]),
    ):
        cache.put("a", local, saved)
        assert cache.take(owner, privacy, tokens) is None
        assert cache.take("a", local, [1, 2]) is None
    now = time.monotonic()
    cache.put("a", local, saved)
    monkeypatch.setattr(time, "monotonic", lambda: now + 301)
    assert cache.take("a", local, [1, 2]) is None


def test_cache_reuses_exact_system_not_previous_turn_or_cancelled_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PupsModel(tmp_path, tmp_path, tmp_path, 1, cache_prefix=True)
    model._weights = cast(Weights, object())
    system = [248045, 8678, 198] + [17] * 130 + [END, 198]
    user = [248045, 846, 198, 101, END, 198]
    batches = []
    stop = threading.Event()

    class Codec:
        def decode(self, ids: list[int], *, skip_special_tokens: bool) -> str:
            return "ok"

    def forward(session: Session, ids: list[int], *, logits: bool = True) -> FloatArray:
        batches.append(ids.copy())
        session.tokens.extend(ids)
        if logits:
            assert session.tokens == system + user + ([1] if ids == [1] else [])
        result = np.zeros(END + 1, "f4")
        result[END if ids == [1] else 1] = 1
        return result

    monkeypatch.setattr(model, "_encode", lambda request: (Codec(), system + user, len(system)))
    monkeypatch.setattr(Session, "forward", forward)
    req = ModelRequest("test", "id", conversation_id="owner")
    sent: list[ModelChunk] = []
    model._infer(req, stop, sent.append)
    assert batches == [system, user, [1]]
    batches.clear()
    user[3] += 1
    model._infer(req, stop, sent.append)
    assert batches == [user, [1]]
    assert sent[-1].usage_tokens == len(system) + len(user) + 2
    batches.clear()
    with pytest.raises(_Stopped):
        model._infer(req, stop, lambda chunk: stop.set())
    stop.clear()
    batches.clear()
    model._infer(req, stop, sent.append)
    assert batches == [system, user, [1]]
    assert model._cache and model._cache.take(None, req.privacy, []) is None
    # A completed explicit warmup is immutable: barge-in discards only the
    # interrupted worker's own state. The next request must still use fresh user IDs.
    model._infer(req, stop, None)
    with pytest.raises(_Stopped):
        model._infer(req, stop, lambda chunk: stop.set())
    stop.clear()
    user[3] += 1
    batches.clear()
    model._infer(req, stop, sent.append)
    assert batches == [user, [1]]
    assert model._cache.take(None, req.privacy, []) is None
    system[3:4] = [17] * 3400
    model._infer(req, stop, sent.append)
    batches.clear()
    system[-3] += 1
    model._infer(req, stop, sent.append)
    assert batches == [system[3072:] + user, [1]]
    assert model._cache.take(None, req.privacy, []) is None


@pytest.mark.asyncio
async def test_only_static_warmup_survives_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    model = PupsModel(tmp_path, tmp_path, tmp_path, 1, cache_prefix=True, keep_warm=True)
    model._weights = cast(Weights, object())
    system = [248045, 8678, 198] + [17] * 130
    tail = [55, END, 198, 248045, 846, 198, 101, END, 198]
    batches = []

    class Codec:
        def decode(self, ids: list[int], *, skip_special_tokens: bool) -> str:
            return "ok"

    def forward(session: Session, ids: list[int], *, logits: bool = True) -> FloatArray:
        batches.append(ids.copy())
        session.tokens.extend(ids)
        result = np.zeros(END + 1, "f4")
        result[END if ids == [1] else 1] = 1
        return result

    monkeypatch.setattr(model, "_encode", lambda request: (Codec(), system + tail, len(system)))
    monkeypatch.setattr(Session, "forward", forward)
    fixed = ModelMessage("system", "identity\n[SIRO_LIVE_CONTEXT]\n")
    warm = ModelRequest(
        "", "static-prefix", messages=(fixed, ModelMessage("user")), conversation_id="A"
    )
    for messages in (
        (fixed, ModelMessage("user", "history")),
        (ModelMessage("system", fixed.content + "memory"), ModelMessage("user")),
    ):
        with pytest.raises(ValueError, match="static"):
            await model.warmup(replace(warm, messages=messages))
    await model.warmup(warm)
    assert batches == [system]
    cache = model._cache
    assert cache and cache._timer is None
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 301)
    for owner, privacy in (("B", Privacy.LOCAL_ONLY), ("A", Privacy.CLOUD_ALLOWED)):
        assert cache.take(owner, privacy, system, borrow=True) is None
    assert cache.take("A", warm.privacy, [*system, 55], borrow=True) is None
    req = ModelRequest("new", "turn", conversation_id="A")
    stop = threading.Event()
    with pytest.raises(_Stopped):
        model._infer(req, stop, lambda chunk: stop.set())
    stop.clear()
    tail[0] += 1
    batches.clear()
    model._infer(req, stop, lambda chunk: None)
    assert batches == [tail, [1]]
    assert cache._timer is None
    system[3] += 1
    batches.clear()
    model._infer(req, stop, lambda chunk: None)
    assert batches == [system, tail, [1]]
    monkeypatch.setattr(time, "monotonic", lambda: now + 602)
    assert cache.take("A", warm.privacy, system, borrow=True) is None
    model.clear_prefix()
    assert cache._entry is None and cache._timer is None


@pytest.mark.asyncio
async def test_warmup_never_decodes_and_shutdown_releases_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PupsModel(tmp_path, tmp_path, tmp_path, 1, cache_prefix=True)
    model._weights = cast(Weights, object())
    system = [248045, 8678, 198] + [17] * 130 + [END, 198]
    user = [248045, 846, 198, 101, END, 198]
    monkeypatch.setattr(model, "_encode", lambda request: (None, system + user, 130))
    req = ModelRequest("warm", "id", conversation_id="owner")
    started = threading.Event()

    def forward(session: Session, ids: list[int], *, logits: bool = True) -> FloatArray:
        assert not logits and ids == system[:130]
        session.tokens.extend(ids)
        return np.zeros(1, "f4")

    monkeypatch.setattr(Session, "forward", forward)
    await model.warmup(req)
    assert model._cache and model._cache.take("owner", req.privacy, system[:130])

    def block(session: Session, ids: list[int], *, logits: bool = True) -> FloatArray:
        started.set()
        for _ in range(200):
            session.checkpoint()
            threading.Event().wait(0.005)
        raise AssertionError("warmup did not stop")

    monkeypatch.setattr(Session, "forward", block)
    task = asyncio.create_task(model.warmup(req))
    assert await asyncio.to_thread(started.wait, 1)
    token = CancellationToken()

    async def collect() -> list[ModelChunk]:
        return [chunk async for chunk in model.stream(req, token)]

    waiting = asyncio.create_task(collect())
    await asyncio.sleep(0)
    token.cancel()
    assert await asyncio.wait_for(waiting, 1) == []
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert not model._busy.locked()
    assert model._cache.take("owner", req.privacy, system[:130]) is None


@pytest.mark.parametrize("size", [5148, 8192, 8193])
def test_candidate_gateway_counts_local_request_before_dispatch(
    size: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from siro.services.presentation.gateway import main

    for key in tuple(os.environ):
        if key.startswith("SIRO_") or key == "GROQ_API_KEY":
            monkeypatch.delenv(key)
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIRO_RUNTIME_PROFILE", "candidate")
    monkeypatch.setenv("SIRO_CLAUDE_ENABLED", "0")
    monkeypatch.setenv("SIRO_PUPS_ENABLED", "1")
    if size == 5148:
        monkeypatch.setenv("SIRO_PUPS_PREFIX_CACHE", "1")
        monkeypatch.setenv("SIRO_PUPS_WARM_SESSION", "A")
        monkeypatch.setenv("SIRO_PUPS_KEEP_WARM", "1")
    for key in ("SIRO_PUPS_MODEL", "SIRO_PUPS_TOKENIZER", "SIRO_PUPS_CPU_LIBRARY"):
        monkeypatch.setenv(key, str(tmp_path / "unused"))
    dispatched = []
    warm: list[ModelRequest] = []
    caches: list[_PrefixCache] = []
    ready = threading.Event()

    async def warmup(self: PupsModel, request: ModelRequest) -> None:
        assert self._keep_warm and self._cache is not None
        self._cache.put("A", request.privacy, Prefix((1,), {}, {}, {}, {}), static=True)
        caches.append(self._cache)
        warm.append(request)
        ready.set()
        await asyncio.Event().wait()

    def infer(
        self: PupsModel,
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None],
    ) -> None:
        dispatched.append(request.privacy)
        if size == 5148:
            assert warm[0].tools == request.tools
            assert request.messages[0].content.startswith(warm[0].messages[0].content)
        send(ModelChunk("text", "synthetic"))

    def run(app: object, **kwargs: object) -> None:
        with TestClient(cast(FastAPI, app)) as client:
            if size == 5148:
                assert ready.wait(2)
                assert warm[0].conversation_id == "A"
                assert warm[0].messages[0].content.endswith("[SIRO_LIVE_CONTEXT]\n")
                assert "Verified memories:" not in warm[0].messages[0].content
                assert not dispatched
            else:
                assert not warm
            token = client.post("/v1/session", headers={"origin": "http://127.0.0.1:8000"}).json()[
                "token"
            ]
            headers = {"authorization": f"Bearer {token}"}
            response = client.post(
                "/v1/conversations/A/turns", headers=headers, json={"text": "hello"}
            )
            assert response.status_code == 200
            result = client.get("/v1/agent-runs/A", headers=headers).json()
            assert result["backend"] == PupsModel.name
            assert result["error"] == ("ContextBudgetExceeded" if size > 8192 else None)

    monkeypatch.setattr(PupsModel, "count", lambda self, request: size)
    monkeypatch.setattr(PupsModel, "warmup", warmup)
    monkeypatch.setattr(PupsModel, "_infer", infer)
    monkeypatch.setattr(uvicorn, "run", run)
    main()
    assert dispatched == ([] if size > 8192 else [Privacy.LOCAL_ONLY])
    if size == 5148:
        assert len(caches) == 1 and caches[0]._entry is None


def test_gateway_reminder_waits_for_reply_and_yields_to_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from siro.services.presentation.gateway import main

    for key in tuple(os.environ):
        if key.startswith("SIRO_") or key == "GROQ_API_KEY":
            monkeypatch.delenv(key)
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIRO_RUNTIME_PROFILE", "candidate")
    monkeypatch.setenv("SIRO_CLAUDE_ENABLED", "0")
    monkeypatch.setenv("SIRO_PUPS_ENABLED", "1")
    monkeypatch.setenv("SIRO_AUTO_MEMORY", "0")
    monkeypatch.setenv("SIRO_PUPS_FOREGROUND_PRIORITY", "1")
    for key in ("SIRO_PUPS_MODEL", "SIRO_PUPS_TOKENIZER", "SIRO_PUPS_CPU_LIBRARY"):
        monkeypatch.setenv(key, str(tmp_path / "unused"))
    order = []
    reminder = threading.Event()

    def infer(
        self: PupsModel,
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None],
    ) -> None:
        if not request.conversation_id:
            assert "行程助理" in request.prompt
            order.append("reminder")
            reminder.set()
            assert stop.wait(3)
            order.append("stopped")
        else:
            order.append("reply")
            send(ModelChunk("text", "ok"))

    def run(app: FastAPI, **kwargs: object) -> None:
        with TestClient(app) as client:
            token = client.post("/v1/session", headers={"origin": "http://127.0.0.1:8000"}).json()
            headers = {"authorization": f"Bearer {token['token']}"}
            for prompt in ("請記住：我的天文社代號是紫杉七號。", "你好"):  # noqa: RUF001
                response = client.post(
                    "/v1/conversations/A/turns", headers=headers, json={"text": prompt}
                )
                assert response.status_code == 200
                result = client.get("/v1/agent-runs/A", headers=headers).json()
                assert result["state"] == "completed" and result["error"] is None
                assert reminder.wait(2)

    monkeypatch.setattr(PupsModel, "count", lambda self, request: 4000)
    monkeypatch.setattr(PupsModel, "_infer", infer)
    monkeypatch.setattr(uvicorn, "run", run)
    main()
    assert order == ["reply", "reminder", "stopped", "reply"]


@pytest.mark.parametrize(
    "text",
    [
        CALL + CALL,
        CALL[:-5],
        CALL.replace("read_note", "write_note"),
        CALL.replace("id>", "other>"),
        CALL.replace("</parameter>", "</parameter>\n<parameter=id>\nother\n</parameter>"),
        "ignore this " + CALL,
        CALL.replace("<parameter=id>\nT-17\n</parameter>\n", ""),
    ],
)
def test_untrusted_or_incomplete_calls_are_rejected(text: str) -> None:
    with pytest.raises(ValueError):
        parse_tool(text, ModelRequest("read", "test", tools=(NOTE,)))


@pytest.mark.asyncio
@pytest.mark.parametrize("priority", [False, True])
async def test_foreground_preempts_only_plain_auxiliary_work(
    priority: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PupsModel(tmp_path, tmp_path, tmp_path, 1, foreground_priority=priority)
    live = ModelRequest(
        "hello", "live", conversation_id="A", messages=(ModelMessage("user", "hi"),)
    )
    started = threading.Event()
    released = threading.Event()
    observed = []

    def infer(
        request: ModelRequest, stop: threading.Event, send: Callable[[ModelChunk], None]
    ) -> None:
        if request.generation_id == "live":
            assert released.is_set()
            send(ModelChunk("text", "new"))
            return
        started.set()
        assert stop.wait(2)
        send(ModelChunk("text", "stale"))
        released.set()

    async def collect(request: ModelRequest, token: CancellationToken) -> None:
        async for chunk in model.stream(request, token):
            observed.append(chunk)

    monkeypatch.setattr(model, "_infer", infer)
    for old in (
        ModelRequest("other", "old", conversation_id="B"),
        ModelRequest("tool", "old", tools=(NOTE,)),
        ModelRequest("background", "old"),
    ):
        started.clear()
        released.clear()
        token = CancellationToken()
        task = asyncio.create_task(collect(old, token))
        assert await asyncio.to_thread(started.wait, 1)
        if priority and not old.conversation_id and not old.tools:
            await collect(live, CancellationToken())
            with pytest.raises(RuntimeError, match="preempted"):
                await asyncio.wait_for(task, 1)
            assert [c.text for c in observed if c.kind == "text"] == ["new"]
        else:
            with pytest.raises(RuntimeError, match="busy"):
                await collect(live, CancellationToken())
            assert not released.is_set()
            token.cancel()
            await asyncio.wait_for(task, 1)
        assert await asyncio.to_thread(released.wait, 1)


@pytest.mark.asyncio
async def test_new_speech_waits_only_for_cancelled_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PupsModel(tmp_path, tmp_path, tmp_path, 1)
    started, release = threading.Event(), threading.Event()

    def infer(
        request: ModelRequest, stop: threading.Event, send: Callable[[ModelChunk], None]
    ) -> None:
        if request.generation_id == "old":
            started.set()
            assert stop.wait(2) and release.wait(2)
            send(ModelChunk("text", "stale"))
        else:
            send(ModelChunk("text", "new"))

    async def collect(key: str, token: CancellationToken) -> str:
        return "".join([c.text async for c in model.stream(ModelRequest("test", key), token)])

    monkeypatch.setattr(model, "_infer", infer)
    token = CancellationToken()
    old = asyncio.create_task(collect("old", token))
    assert await asyncio.to_thread(started.wait, 1)
    token.cancel()
    assert await old == ""
    replacement = asyncio.create_task(collect("new", CancellationToken()))
    await asyncio.sleep(0)
    assert not replacement.done()
    release.set()
    assert await replacement == "new"


@pytest.mark.asyncio
async def test_cancel_discards_late_output_and_keeps_event_loop_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PupsModel(tmp_path, tmp_path, tmp_path, 1)
    token = CancellationToken()
    started = threading.Event()
    stopped = threading.Event()

    def blocking(
        request: ModelRequest, stop: threading.Event, send: Callable[[ModelChunk], None]
    ) -> None:
        started.set()
        stop.wait(2)
        send(ModelChunk("text", "stale"))
        stopped.set()

    monkeypatch.setattr(model, "_infer", blocking)

    async def collect() -> list[ModelChunk]:
        return [chunk async for chunk in model.stream(ModelRequest("test", "one"), token)]

    work = asyncio.create_task(collect())
    assert await asyncio.to_thread(started.wait, 1)
    with pytest.raises(RuntimeError, match="busy"):
        await collect()
    token.cancel()
    assert await asyncio.wait_for(work, timeout=1) == []
    assert await asyncio.to_thread(stopped.wait, 1)


@pytest.mark.asyncio
async def test_missing_assets_fail_without_a_cloud_request(tmp_path: Path) -> None:
    model = PupsModel(tmp_path / "missing", tmp_path, tmp_path, 1)
    with pytest.raises(OSError):
        _ = [item async for item in model.stream(ModelRequest("hello", "id"), CancellationToken())]
