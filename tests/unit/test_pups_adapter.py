"""Adapter boundaries, no model files, network or actual tool execution."""

import asyncio
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.adapters.models.pups import PupsModel, parse_tool
from siro.adapters.models.router import choose_conversation_model
from siro.ports.models import CancellationToken, ModelChunk, ModelRequest, Privacy, ToolDefinition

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
    assert choice.privacy is Privacy.LOCAL_ONLY
    assert choice.cloud_model is None and not choice.routed
    del env["SIRO_PUPS_CPU_LIBRARY"]
    with pytest.raises(ValueError, match="SIRO_PUPS_CPU_LIBRARY"):
        choose_conversation_model(env, data_dir=tmp_path)


def test_tool_output_is_a_proposal_only() -> None:
    call = parse_tool(CALL, ModelRequest("read", "test", tools=(NOTE,)))
    assert call.name == "read_note"
    assert call.arguments == {"id": "T-17"}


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
    for key in ("SIRO_PUPS_MODEL", "SIRO_PUPS_TOKENIZER", "SIRO_PUPS_CPU_LIBRARY"):
        monkeypatch.setenv(key, str(tmp_path / "unused"))
    dispatched = []

    def infer(
        self: PupsModel,
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None],
    ) -> None:
        dispatched.append(request.privacy)
        send(ModelChunk("text", "synthetic"))

    def run(app: object, **kwargs: object) -> None:
        with TestClient(cast(FastAPI, app)) as client:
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
    monkeypatch.setattr(PupsModel, "_infer", infer)
    monkeypatch.setattr(uvicorn, "run", run)
    main()
    assert dispatched == ([] if size > 8192 else [Privacy.LOCAL_ONLY])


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
