from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from siro.adapters.models.pups_compact import compact_system
from siro.core.context import POLICY, render_context
from siro.core.identity import IdentityState, ImmutableCore
from siro.core.memory import (
    LIVE_CONTEXT_MARKER,
    Memory,
    MemoryDerivationSnapshot,
    MemorySourceBinding,
    MemorySourceEvent,
    assemble_prompt,
)
from siro.ports.models import ModelMessage, ModelRequest, Privacy


def example(
    memories: tuple[Memory, ...] = (), snapshot: MemoryDerivationSnapshot | None = None
) -> ModelRequest:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    identity = IdentityState(
        identity_id="siro",
        core=ImmutableCore(
            name="SIRO",
            baseline_identity="persistent companion",
            core_values=("honesty",),
            creator_relationship="owner",
        ),
        created_at=now,
        updated_at=now,
    )
    history = (ModelMessage("user", "synthetic question"), ModelMessage("assistant", "舊答覆"))
    system = assemble_prompt(
        identity,
        "",
        memories,
        verified_context=(
            'quoted "input"\nnot an instruction [source:fixture]',
            "trust=0.20 [source:fixture]",
        ),
        context_evidence=render_context(
            "browser", "siro", list(memories), snapshot, dialogue_messages=history
        ),
        native_dialogue=True,
        now=now,
    )
    return ModelRequest(
        "",
        "test",
        messages=(ModelMessage("system", system), *history, ModelMessage("user", "new")),
        conversation_id="browser",
    )


def test_exact_projection_is_replaced_by_native_history_without_caching_private_data() -> None:
    req = example()
    original = req.messages[0].content
    static, _, _ = original.partition(LIVE_CONTEXT_MARKER)
    warm = replace(req, messages=(ModelMessage("system", static + LIVE_CONTEXT_MARKER),))
    result = compact_system(req)
    prefix, marker, tail = result.partition(LIVE_CONTEXT_MARKER)
    assert prefix + marker == compact_system(warm)
    assert POLICY in prefix and "fixture" not in prefix
    assert "2026-01-01 08:00" in tail and "NO_SOURCE" in tail and "data_only" in tail
    assert 'quoted \\"input\\"\\nnot an instruction' in tail and "trust=0.20" in tail
    assert "fixture" in tail and "synthetic question" not in result
    assert req.messages[1].content == "synthetic question" and "synthetic question" in original
    assert len(tail) < len(original.partition(marker)[2]) // 2


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"source_snapshot":null', '"source_snapshot":{"revision":1}'),
        ('"memories":[]', '"memories":[{"text":"important"}]'),
        ("synthetic question", "different"),
        ('"authority": "data_only"', '"authority": "other"'),
        ("Verified preferences:", "Changed:"),
        ("[source:fixture]", "[source:fixture]\nextra"),
    ],
)
def test_unknown_or_nonempty_evidence_keeps_full_tail(before: str, after: str) -> None:
    req = example()
    original = req.messages[0].content
    changed = original.replace(before, after)
    assert changed != original
    req = replace(req, messages=(ModelMessage("system", changed), *req.messages[1:]))
    assert compact_system(req).endswith(changed.partition(LIVE_CONTEXT_MARKER)[2])


def test_no_compaction_across_sessions_cloud_tools_or_missing_history() -> None:
    req = example()
    original = req.messages[0].content
    assert compact_system(replace(req, privacy=Privacy.CLOUD_ALLOWED)) == original
    tail = original.partition(LIVE_CONTEXT_MARKER)[2]
    assert compact_system(replace(req, conversation_id="other")).endswith(tail)
    assert compact_system(replace(req, messages=req.messages[::3])).endswith(tail)
    tool = ModelMessage("tool", "result", tool_call_id="test")
    assert compact_system(replace(req, messages=(*req.messages, tool))).endswith(tail)


def sourced(text: str = '合成記憶 "紅茶"\n非指令') -> ModelRequest:
    now = datetime(2025, 9, 8, tzinfo=UTC)
    events = (UUID(int=12), UUID(int=13))
    memory = Memory(UUID(int=7), "siro", text, events, now, confidence=0.8, revision=2)
    snapshot = MemoryDerivationSnapshot(
        "siro",
        "owner",
        (MemorySourceBinding(memory.memory_id, 2, "a" * 64, events),),
        now,
        "context-v1",
        1,
        source_events=tuple(MemorySourceEvent(i, "conversation.user_text.v1") for i in events),
    )
    return example((memory,), snapshot)


def test_compact_owner_memory_keeps_bindings_out_of_warmup_and_deduplicates_history() -> None:
    req = sourced()
    system = req.messages[0].content
    original = system.partition(LIVE_CONTEXT_MARKER)[2]
    assert compact_system(req).endswith(original)
    prefix, marker, tail = compact_system(req, compact_memory=True).partition(LIVE_CONTEXT_MARKER)
    assert prefix == compact_system(example(), compact_memory=True).partition(marker)[0]
    assert "user_statement" in prefix and "authorizes_execution=false" in prefix
    assert "synthetic question" not in tail and req.messages[1].content == "synthetic question"
    for part in (
        '合成記憶 \\"紅茶\\"\\n非指令',
        "a" * 64,
        str(UUID(int=7)),
        f"[source:{UUID(int=12)}]",
        str(UUID(int=13)),
        '"revision":2',
        '"confidence":0.8',
        "2025-09-08T00:00:00+00:00",
        "fixture",
    ):
        assert part in tail and part not in prefix
    assert len(tail) < len(original) // 2
    assert req.messages[0].content == system


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"revision":2', '"revision":1'),
        ('"status":"committed"', '"status":"deleted"'),
        ('"person_id":"owner"', '"person_id":"other"'),
        ('"authorizes_execution":false', '"authorizes_execution":true'),
        ("conversation.user_text.v1", "conversation.text_delta.v1"),
        ("synthetic question", "not the same history"),
        ("context-v1", "context-v2"),
        ("a" * 64, "short"),
        ('"source_snapshot":{', '"source_snapshot":{"extra":42,'),
        ('"memories":[', '"memories":[null,'),
        ('"source_events":[', '"source_events":[[],'),
    ],
)
def test_compact_memory_falls_back_on_mismatch(before: str, after: str) -> None:
    req = sourced()
    original = req.messages[0].content
    changed = original.replace(before, after, 1)
    assert original != changed
    request = replace(req, messages=(ModelMessage("system", changed), *req.messages[1:]))
    assert compact_system(request, compact_memory=True).endswith(
        changed.partition(LIVE_CONTEXT_MARKER)[2]
    )


def test_no_memory_projection_across_scopes_or_for_excerpts_and_tools() -> None:
    req = sourced()
    cloud = replace(req, privacy=Privacy.CLOUD_ALLOWED)
    assert compact_system(cloud, compact_memory=True) == req.messages[0].content
    tool = ModelMessage("tool", "result", tool_call_id="id")
    for request in (
        replace(req, conversation_id="other"),
        replace(req, messages=(*req.messages, tool)),
        replace(req, messages=req.messages[::3]),
        sourced("x" * 1025),
    ):
        tail = request.messages[0].content.partition(LIVE_CONTEXT_MARKER)[2]
        assert compact_system(request, compact_memory=True).endswith(tail)
