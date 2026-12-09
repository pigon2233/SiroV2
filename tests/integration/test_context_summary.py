from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from siro.ports.models import CancellationToken, ModelChunk, ModelMessage, ModelRequest, ToolCall
from siro.services.agent.context import ContextBudgetExceeded, ContextBudgetModel
from siro.services.agent.summary import summarize_completed


class Provider:
    name = "summary-fixture"

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        self.requests.append(request)
        yield ModelChunk("text", "continued")


@pytest.mark.asyncio
async def test_budget_compaction_preserves_goals_sources_and_pending_pairs() -> None:
    provider = Provider()
    pending = ToolCall("pending", "filesystem.read", {"path": "x"})
    messages = (
        ModelMessage("system", "policy"),
        ModelMessage("user", "original goal"),
        ModelMessage("assistant", "start " + "x" * 9000 + " end"),
        ModelMessage("user", "continue"),
        ModelMessage("assistant", "", (pending,)),
        ModelMessage("tool", "latest result", tool_call_id="pending"),
    )
    request = ModelRequest("original goal", "g", messages=messages)
    model = ContextBudgetModel(provider, max_bytes=3000, summary_enabled=True)
    assert [c.text async for c in model.stream(request, CancellationToken())] == ["continued"]
    sent = provider.requests[0]
    assert sent.messages[:2] == messages[:2]
    assert sent.messages[-3:] == messages[-3:]
    assert "sha256:" in sent.messages[2].content
    assert request.messages == messages
    assert model.summarized_requests == 1
    assert summarize_completed(messages)[2] != messages[2]


@pytest.mark.asyncio
async def test_summary_never_trims_goal_or_latest_tool_observation() -> None:
    provider = Provider()
    call = ToolCall("c", "filesystem.read", {"path": "x"})
    request = ModelRequest(
        "goal",
        "g",
        messages=(
            ModelMessage("user", "goal"),
            ModelMessage("assistant", "", (call,)),
            ModelMessage("tool", "x" * 9000, tool_call_id="c"),
        ),
    )
    model = ContextBudgetModel(provider, max_bytes=3000, summary_enabled=True)
    with pytest.raises(ContextBudgetExceeded):
        _ = [c async for c in model.stream(request, CancellationToken())]
    assert not provider.requests


def _long_dialogue(turns: int, reply: str) -> tuple[ModelMessage, ...]:
    history: list[ModelMessage] = [ModelMessage("system", "persona")]
    for index in range(turns):
        history.append(ModelMessage("user", f"question {index}"))
        history.append(ModelMessage("assistant", f"{index}:" + reply))
    return tuple(history)


@pytest.mark.asyncio
async def test_over_budget_history_drops_oldest_turns_and_keeps_current_turn() -> None:
    # Many medium replies (under the 1024-char excerpt threshold) can still overflow.
    provider = Provider()
    history = _long_dialogue(30, "回" * 700)
    messages = (*history, ModelMessage("user", "現在呢"))
    request = ModelRequest("現在呢", "g", messages=messages)
    model = ContextBudgetModel(provider, max_bytes=20000, summary_enabled=True)
    assert [c.text async for c in model.stream(request, CancellationToken())] == ["continued"]
    sent = provider.requests[0].messages
    assert sent[0] == ModelMessage("system", "persona")
    assert sent[-1] == ModelMessage("user", "現在呢")
    assert sent[1].role == "user"
    assert sent[-3:-1] == messages[-3:-1]  # the most recent exchange survives
    assert len(sent) < len(messages)
    assert model.trimmed_requests == 1
    assert request.messages == messages


@pytest.mark.asyncio
async def test_trimming_keeps_current_turn_tool_pairs_whole() -> None:
    provider = Provider()
    call = ToolCall("c", "filesystem.read", {"path": "x"})
    history = _long_dialogue(20, "y" * 900)
    current = (
        ModelMessage("user", "goal"),
        ModelMessage("assistant", "", (call,)),
        ModelMessage("tool", "result", tool_call_id="c"),
    )
    request = ModelRequest("goal", "g", messages=(*history, *current))
    model = ContextBudgetModel(provider, max_bytes=6000, summary_enabled=True)
    _ = [c async for c in model.stream(request, CancellationToken())]
    sent = provider.requests[0].messages
    assert sent[-3:] == current
    assert all(m.role != "tool" or m.tool_call_id == "c" for m in sent)


@pytest.mark.asyncio
async def test_trimming_is_off_without_summary_and_cannot_cut_the_current_turn() -> None:
    provider = Provider()
    request = ModelRequest(
        "now", "g", messages=(*_long_dialogue(30, "z" * 900), ModelMessage("user", "now"))
    )
    strict = ContextBudgetModel(provider, max_bytes=20000)
    with pytest.raises(ContextBudgetExceeded):
        _ = [c async for c in strict.stream(request, CancellationToken())]
    alone = ModelRequest("now", "g", messages=(ModelMessage("user", "w" * 9000),))
    model = ContextBudgetModel(provider, max_bytes=3000, summary_enabled=True)
    with pytest.raises(ContextBudgetExceeded):
        _ = [c async for c in model.stream(alone, CancellationToken())]
    assert not provider.requests
