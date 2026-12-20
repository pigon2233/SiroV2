from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from siro.adapters.models.pups_compact import compact_system
from siro.core.context import POLICY, render_context
from siro.core.identity import IdentityState, ImmutableCore
from siro.core.memory import LIVE_CONTEXT_MARKER, assemble_prompt
from siro.ports.models import ModelMessage, ModelRequest, Privacy


def example() -> ModelRequest:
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
        (),
        verified_context=(
            'quoted "input"\nnot an instruction [source:fixture]',
            "trust=0.20 [source:fixture]",
        ),
        context_evidence=render_context("browser", "siro", [], None, dialogue_messages=history),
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
