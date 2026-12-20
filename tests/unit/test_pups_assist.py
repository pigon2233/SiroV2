# ruff: noqa: RUF001 - full-width punctuation is part of the Mandarin routing contract.
from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import cast

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.adapters.models.claude_cli import ClaudeCliModel, ClaudeRateLimited, _default_runner
from siro.adapters.models.pups import PupsModel
from siro.adapters.models.pups_assist import PupsAssist
from siro.adapters.models.router import ClaudeBudget
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
    ToolDefinition,
)
from siro.services.agent.context import ContextBudgetExceeded


class Fake:
    name = "fake"

    def __init__(self, *, error: Exception | None = None, reply: str = "") -> None:
        self.calls: list[ModelRequest] = []
        self.error = error
        self.reply = reply

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        self.calls.append(request)
        if self.reply:
            yield ModelChunk("text", self.reply)
        if self.error:
            raise self.error
        yield ModelChunk("finished")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX subprocess cancellation")
async def test_cancel_reaps_cli_even_without_token_signal(tmp_path: Path) -> None:
    # Synthetic process, not the account's CLI. Its PID is written only in pytest's scratch dir.
    ready = tmp_path / "ready"
    child = asyncio.create_task(
        _default_runner(
            (
                sys.executable,
                "-c",
                "import os, signal, pathlib; pathlib.Path('ready').write_text(str(os.getpid()));"
                "signal.pause()",
            ),
            cwd=tmp_path,
            environment={},
            timeout=5,
            cancellation=CancellationToken(),
        )
    )
    try:
        async with asyncio.timeout(3):
            while not ready.exists() or not ready.read_text():
                await asyncio.sleep(0.005)
    finally:
        child.cancel()
        await asyncio.gather(child, return_exceptions=True)
    assert child.cancelled()
    with pytest.raises(ProcessLookupError):
        os.kill(int(ready.read_text()), 0)


def request(text: str, privacy: Privacy = Privacy.CLOUD_ALLOWED) -> ModelRequest:
    return ModelRequest(
        "private system",
        "generation",
        privacy,
        conversation_id="test",
        messages=(
            ModelMessage("system", "private system"),
            ModelMessage("assistant", "private history"),
            ModelMessage("user", text),
        ),
        tools=(ToolDefinition("private_tool", "private", {}),),
    )


def pair(
    tmp_path: Path, local: Fake, cloud: Fake, enabled: Callable[[], bool] = lambda: True
) -> PupsAssist:
    return PupsAssist(
        local,
        cloud,
        ClaudeBudget(tmp_path / "budget.json", limit=1),
        enabled=enabled,
        recoverable=(ContextBudgetExceeded,),
        wait_seconds=0.01,
    )


async def run(model: PupsAssist, req: ModelRequest) -> str:
    return "".join([c.text async for c in model.stream(req, CancellationToken())])


@pytest.mark.asyncio
async def test_explicit_assist_is_minimal_and_budget_is_persistent(tmp_path: Path) -> None:
    local, cloud = Fake(reply="local"), Fake(reply="cloud")
    req = request("請 Claude 協助：解釋資料庫索引")
    assert await run(pair(tmp_path, local, cloud), req) == "cloud"
    assert cloud.calls == [ModelRequest("解釋資料庫索引", "generation", Privacy.CLOUD_ALLOWED)]
    assert await run(pair(tmp_path, local, cloud), req) == "local"
    assert local.calls == [req]
    assert len(cloud.calls) == 1


@pytest.mark.asyncio
async def test_only_before_first_output_and_only_eligible_turns(tmp_path: Path) -> None:
    local, cloud = Fake(reply="local"), Fake(reply="cloud")
    model = pair(tmp_path, local, cloud)
    technical = request("請幫我重構 Python 函式")
    assert model.turn_privacy(technical.messages[-1].content, "speech") is Privacy.LOCAL_ONLY
    assert model.turn_privacy(technical.messages[-1].content, "text") is Privacy.CLOUD_ALLOWED
    for req in (
        technical,
        request("你好"),
        request("請 Claude 協助：我的密碼"),
        request("請 Claude 協助：禁止外送"),
        request("請 Claude 協助：解題", Privacy.LOCAL_ONLY),
        ModelRequest("請 Claude 協助：解題", "side", Privacy.CLOUD_ALLOWED),
        ModelRequest(
            "tool",
            "t",
            Privacy.CLOUD_ALLOWED,
            messages=(
                ModelMessage("user", "請 Claude 協助：解題"),
                ModelMessage("tool", "private", tool_call_id="x"),
            ),
            conversation_id="test",
        ),
    ):
        assert await run(model, req) == "local"
    local.error = ContextBudgetExceeded()
    with pytest.raises(ContextBudgetExceeded):
        await run(model, technical)
    assert not cloud.calls
    local.reply = ""
    assert await run(model, technical) == "cloud"
    assert cloud.calls[0].prompt == technical.messages[-1].content


@pytest.mark.asyncio
async def test_assist_disabled_and_rate_limited(tmp_path: Path) -> None:
    local, cloud = Fake(reply="local"), Fake(error=ClaudeRateLimited())
    req = request("Claude：說明排序")
    assert await run(pair(tmp_path, local, cloud, lambda: False), req) == "local"
    assert not cloud.calls
    assert await run(pair(tmp_path, local, cloud), req) == "local"
    assert len(cloud.calls) == 1
    assert ClaudeBudget(tmp_path / "budget.json").peek().reason == "rate_limit"


@pytest.mark.asyncio
async def test_slow_local_gets_closed_before_handoff_and_cloud_can_be_stopped(
    tmp_path: Path,
) -> None:
    closed = asyncio.Event()

    class Slow(Fake):
        async def stream(
            self, request: ModelRequest, cancellation: CancellationToken
        ) -> AsyncIterator[ModelChunk]:
            self.calls.append(request)
            try:
                await asyncio.Event().wait()
                yield ModelChunk("text", "late")
            finally:
                closed.set()

    model = pair(tmp_path, Slow(), Fake(reply="cloud"))
    assert await run(model, request("幫我重構這個函式")) == "cloud"
    assert closed.is_set()
    closed.clear()
    active = True
    cloud = Slow()
    model = pair(tmp_path / "second", Fake(reply="local"), cloud, lambda: active)
    task = asyncio.create_task(run(model, request("Claude：測試取消")))
    async with asyncio.timeout(2):
        while not cloud.calls:
            await asyncio.sleep(0.001)
        active = False
        await closed.wait()
        assert await task == ""


def test_candidate_gateway_routes_only_explicit_question_and_honors_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from siro.services.presentation.gateway import main

    for key in tuple(os.environ):
        if key.startswith("SIRO_") or key == "GROQ_API_KEY":
            monkeypatch.delenv(key)
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIRO_RUNTIME_PROFILE", "candidate")
    monkeypatch.setenv("SIRO_PUPS_ENABLED", "1")
    monkeypatch.setenv("SIRO_PUPS_CLAUDE_ASSIST", "1")
    for key in ("SIRO_PUPS_MODEL", "SIRO_PUPS_CPU_LIBRARY", "SIRO_PUPS_TOKENIZER"):
        monkeypatch.setenv(key, str(tmp_path / "unused"))
    monkeypatch.setattr("siro.services.tools.claude.claude_binary", lambda: Path("/bin/false"))
    monkeypatch.setattr(PupsModel, "count", lambda self, req: 3000)
    local, cloud = Fake(reply="local"), Fake(reply="cloud")
    monkeypatch.setattr(PupsModel, "stream", local.stream)
    monkeypatch.setattr(ClaudeCliModel, "stream", cloud.stream)

    def serve(app: object, **kwargs: object) -> None:
        with TestClient(cast(FastAPI, app)) as client:
            token = client.post("/v1/session", headers={"origin": "http://127.0.0.1:8000"}).json()[
                "token"
            ]
            headers = {"authorization": f"Bearer {token}"}
            for i, text in enumerate(["你好", "請 Claude 協助：解釋排序", "Claude：說明索引"]):
                if i == 2:
                    assert client.put(
                        "/v1/kill-switches/cloud", headers=headers, json={"enabled": False}
                    ).is_success
                assert client.post(
                    "/v1/conversations/browser/turns", headers=headers, json={"text": text}
                ).is_success
                assert (
                    client.get("/v1/agent-runs/browser", headers=headers).json()["state"]
                    == "completed"
                )

    monkeypatch.setattr(uvicorn, "run", serve)
    main()
    assert [r.prompt for r in cloud.calls] == ["解釋排序"]
    assert all(not r.messages and not r.tools for r in cloud.calls)
    assert [r.privacy for r in local.calls] == [Privacy.LOCAL_ONLY, Privacy.LOCAL_ONLY]
