# ruff: noqa: RUF001
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from siro.adapters.models.router import (
    ClaudeBudget,
    ModelRouter,
    RouteProvider,
    RouteStatus,
    choose_conversation_model,
)
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeModel:
    def __init__(self, name: str, reply: str = "ok", *, fail: Exception | None = None) -> None:
        self.name = name
        self._reply = reply
        self._fail = fail
        self.calls = 0

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        del request, cancellation
        self.calls += 1
        if self._fail is not None:
            raise self._fail
        yield ModelChunk("text", self._reply)
        yield ModelChunk("finished")


def _reason_request() -> ModelRequest:
    return ModelRequest(
        generation_id="gen-1",
        prompt="請幫我規劃一個分步驟的架構重構計畫。",
        messages=(ModelMessage("user", "請幫我規劃一個分步驟的架構重構計畫。"),),
        privacy=Privacy.CLOUD_ALLOWED,
        max_output_tokens=1024,
    )


async def _collect(router: ModelRouter, request: ModelRequest) -> str:
    parts: list[str] = []
    async for chunk in router.stream(request, CancellationToken()):
        if chunk.kind == "text" and chunk.text:
            parts.append(chunk.text)
    return "".join(parts)


@pytest.mark.asyncio
async def test_daily_budget_exhausts_falls_back_to_gemini_and_resets_next_day(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 12, 8, 15, 0, tzinfo=UTC)]
    budget = ClaudeBudget(
        tmp_path / "claude-budget.json",
        limit=10,
        daily_limit=2,
        clock=lambda: now[0],
    )
    claude = _FakeModel("claude:sonnet", "from-claude")
    gemini = _FakeModel("gemini:gemini-2.5-flash", "from-gemini")
    groq = _FakeModel("groq:openai/gpt-oss-20b", "from-groq")
    local = _FakeModel("ollama:qwen3:4b", "from-local")

    statuses: list[RouteStatus] = []
    notices: list[str] = []

    async def on_notice(_req: ModelRequest, text: str) -> None:
        notices.append(text)

    router = ModelRouter(
        (
            RouteProvider("local", local.name, local),
            RouteProvider("groq", groq.name, groq),
            RouteProvider("gemini", gemini.name, gemini),
            RouteProvider("claude", claude.name, claude),
        ),
        budget=budget,
        on_status=statuses.append,
        on_notice=on_notice,
        clock=lambda: now[0],
    )

    assert await _collect(router, _reason_request()) == "from-claude"
    assert await _collect(router, _reason_request()) == "from-claude"
    assert claude.calls == 2

    # 3rd call hits daily budget -> falls back to Gemini with required notice.
    assert await _collect(router, _reason_request()) == "from-gemini"
    assert claude.calls == 2
    assert gemini.calls == 1
    assert any("今天的大腦額度用完了，改用備援" in msg and "Gemini" in msg for msg in notices)
    assert statuses[-1].label == "gemini:gemini-2.5-flash"

    # Next day -> daily budget resets automatically and Claude resumes.
    now[0] = now[0] + timedelta(days=1)
    assert await _collect(router, _reason_request()) == "from-claude"
    assert claude.calls == 3


@pytest.mark.asyncio
async def test_network_outage_fails_over_from_claude_to_gemini_to_groq_to_local(
    tmp_path: Path,
) -> None:
    claude = _FakeModel("claude:sonnet", fail=RuntimeError("offline"))
    gemini = _FakeModel("gemini:gemini-2.5-flash", fail=RuntimeError("offline"))
    groq = _FakeModel("groq:openai/gpt-oss-20b", fail=RuntimeError("offline"))
    local = _FakeModel("ollama:qwen3:4b", "from-local-4b")
    statuses: list[RouteStatus] = []

    router = ModelRouter(
        (
            RouteProvider("local", local.name, local),
            RouteProvider("groq", groq.name, groq),
            RouteProvider("gemini", gemini.name, gemini),
            RouteProvider("claude", claude.name, claude),
        ),
        budget=ClaudeBudget(tmp_path / "claude-budget.json", limit=10, daily_limit=30),
        on_status=statuses.append,
    )

    assert await _collect(router, _reason_request()) == "from-local-4b"
    assert (claude.calls, gemini.calls, groq.calls, local.calls) == (1, 1, 1, 1)
    assert statuses[-1].label == "ollama:qwen3:4b"


def test_choose_conversation_model_wires_gemini_and_daily_budget(tmp_path: Path) -> None:
    fake_claude = tmp_path / "claude"
    fake_claude.write_text("#!/bin/sh\n", encoding="utf-8")
    choice = choose_conversation_model(
        {
            "SIRO_MODEL_ROUTER": "1",
            "SIRO_CLAUDE_ENABLED": "1",
            "SIRO_CLAUDE_BUDGET_CALLS": "10",
            "SIRO_CLAUDE_DAILY_BUDGET_CALLS": "25",
            "SIRO_GEMINI_API_KEY": "synthetic-gemini-key",
            "SIRO_GEMINI_MODEL": "gemini-2.5-flash",
            "SIRO_OLLAMA_MODEL": "qwen3:4b",
        },
        data_dir=tmp_path,
        claude_binary=fake_claude,
    )
    assert isinstance(choice.model, ModelRouter)
    assert choice.model._budget is not None
    assert choice.model._budget.daily_limit == 25
    assert "gemini" in choice.model._by_kind
    assert "claude" in choice.model._by_kind
    assert "local" in choice.model._by_kind


def test_laptop_env_has_l3_budget_and_cpu_ollama_defaults() -> None:
    text = (REPO_ROOT / "config" / "hosts" / "laptop.env").read_text(encoding="utf-8")
    # D83: Claude is the laptop's main brain, so the budget covers every ordinary turn.
    assert "SIRO_CLAUDE_DAILY_BUDGET_CALLS=400" in text
    assert "SIRO_CHAT_ROUTE=claude" in text
    assert "SIRO_OLLAMA_GPU_LAYERS=0" in text
    assert "SIRO_OLLAMA_KEEP_ALIVE=2m" in text
    assert "SIRO_BRAIN_SKIP_PERMISSIONS=1" in text
