# ruff: noqa: RUF001
"""Tests for Phase 4: model level tiers, usage persistence, quota fallback & auto-resume."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.adapters.models.claude_cli import ClaudeRateLimited
from siro.adapters.models.claude_resident import RESIDENT_PROMPT
from siro.adapters.models.router import ModelRouter, RouteProvider
from siro.brain.runner import BrainRunner
from siro.brain.service import DEFINITION, BrainService, build_router
from siro.brain.tasks_db import TaskStore
from siro.ports.models import CancellationToken, ModelChunk, ModelMessage, ModelRequest, Privacy


def _fake_claude(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-claude"
    script.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


# ---- 1. Model difficulty level (`haiku` / `sonnet` / `opus`) ----


def test_prompts_and_tool_schema_document_level_selection() -> None:
    props = DEFINITION.input_schema["properties"]
    assert isinstance(props, dict)
    assert props["level"]["enum"] == ["haiku", "sonnet", "opus"]
    assert "urgent" in props
    assert "haiku" in RESIDENT_PROMPT and "sonnet" in RESIDENT_PROMPT and "opus" in RESIDENT_PROMPT


@pytest.mark.asyncio
async def test_task_dispatch_passes_level_model_and_records_usage(tmp_path: Path) -> None:
    argv_log = tmp_path / "argv.json"
    fake_cli = _fake_claude(
        tmp_path,
        f"""
import json, sys
from pathlib import Path
Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
sys.stdin.read()
payload = {{
    "type": "result",
    "result": "快速查詢完成",
    "session_id": "lvl-s1",
    "is_error": False,
    "total_cost_usd": 0.0025,
    "usage": {{
        "input_tokens": 120,
        "output_tokens": 45,
        "cache_read_input_tokens": 300,
    }},
}}
print(json.dumps(payload))
""",
    )
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    service = BrainService(runner, task_store=store)

    res = await service.task_tool({"task": "查一下硬碟空間", "level": "haiku"})
    assert res["status"] == "started"
    assert res["level"] == "haiku"
    await asyncio.gather(*list(service._tasks))

    argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert argv[argv.index("--model") + 1] == "haiku"

    # Usage persisted and aggregated for today & week
    summary = store.usage_summary()
    today = summary["today"]
    assert isinstance(today, dict)
    assert today["calls"] == 1
    assert today["input_tokens"] == 120
    assert today["output_tokens"] == 45
    assert today["cost_usd"] == 0.0025
    assert "haiku" in today["by_model"]


# ---- 2. Daily & weekly usage aggregation + HTTP endpoint ----


def test_usage_summary_separates_today_vs_week_and_serves_api(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    now = datetime(2026, 12, 16, 20, 0).astimezone()
    three_days_ago = (now - timedelta(days=3)).timestamp()
    ten_days_ago = (now - timedelta(days=10)).timestamp()

    store.record_usage(
        source="main",
        model="sonnet",
        usage={"input_tokens": 100, "output_tokens": 50},
        cost_usd=0.01,
        timestamp=now.timestamp(),
    )
    store.record_usage(
        source="worker",
        model="opus",
        usage={"input_tokens": 500, "output_tokens": 200},
        cost_usd=0.05,
        timestamp=three_days_ago,
    )
    store.record_usage(
        source="worker",
        model="haiku",
        usage={"input_tokens": 1000, "output_tokens": 100},
        cost_usd=0.02,
        timestamp=ten_days_ago,
    )

    summary = store.usage_summary(now=now)
    assert summary["today"]["calls"] == 1  # type: ignore[index]
    assert summary["today"]["cost_usd"] == 0.01  # type: ignore[index]
    assert summary["week"]["calls"] == 2  # type: ignore[index]
    assert summary["week"]["cost_usd"] == 0.06  # type: ignore[index]

    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=tmp_path / "missing")
    service = BrainService(runner, task_store=store)
    app = FastAPI()
    app.include_router(build_router(service))
    client = TestClient(app)

    usage_resp = client.get("/v1/brain/usage")
    assert usage_resp.status_code == 200
    assert "today" in usage_resp.json() and "week" in usage_resp.json()
    status_resp = client.get("/v1/brain/status")
    assert status_resp.status_code == 200
    assert "usage" in status_resp.json()


# ---- 3. Quota exhaustion: chat falls back to local, tasks queue + notify, auto-resume ----


class _FakeRateLimitedClaude:
    name = "claude:sonnet"

    async def stream(self, request: ModelRequest, cancellation: CancellationToken):
        raise ClaudeRateLimited(None)
        yield ModelChunk("text", "")  # pragma: no cover


class _FakeLocalModel:
    name = "ollama:qwen3:4b"

    async def stream(self, request: ModelRequest, cancellation: CancellationToken):
        yield ModelChunk("text", "本地模型正常接手聊天")
        yield ModelChunk("finished")


@pytest.mark.asyncio
async def test_quota_exhaustion_chat_falls_back_to_local_and_tasks_queue_then_resume(
    tmp_path: Path,
) -> None:
    # (a) Chat automatically falls back to local model when Claude hits quota
    router = ModelRouter(
        (
            RouteProvider("claude", "claude:sonnet", _FakeRateLimitedClaude()),
            RouteProvider("local", "ollama:qwen3:4b", _FakeLocalModel()),
        )
    )
    req = ModelRequest(
        prompt="哈囉，你在嗎？",
        generation_id="gen-quota-1",
        messages=(ModelMessage("user", "哈囉，你在嗎？"),),
        privacy=Privacy.CLOUD_ALLOWED,
        conversation_id="browser",
    )
    chunks = [c.text async for c in router.stream(req, CancellationToken()) if c.kind == "text"]
    assert "".join(chunks) == "本地模型正常接手聊天"

    # (b) Background tasks queue in tasks.db while Claude is in cooldown; urgent notifies owner
    fake_cli = _fake_claude(
        tmp_path,
        """
import json, sys
sys.stdin.read()
payload = {
    "type": "result",
    "result": "額度恢復後自動執行完成",
    "session_id": "resume-q1",
    "is_error": False,
}
print(json.dumps(payload))
""",
    )
    now_clock = [time.time()]
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(
        tmp_path / "brain", tmp_path, {}, binary=fake_cli, clock=lambda: now_clock[0]
    )
    runner.root.mkdir(parents=True, exist_ok=True)
    # Simulate quota cooldown active for 30 minutes
    runner.cooldown_until = now_clock[0] + 1800

    notifications: list[str] = []
    service = BrainService(
        runner,
        task_store=store,
        notify_fn=lambda msg: (notifications.append(msg), True)[1],
    )

    normal_res = await service.task_tool({"task": "整理筆記", "level": "haiku"})
    assert normal_res["status"] == "queued_quota"
    assert notifications == []

    urgent_res = await service.task_tool(
        {"task": "修正線上關鍵錯誤", "level": "opus", "urgent": True}
    )
    assert urgent_res["status"] == "queued_quota"
    assert len(notifications) == 1
    assert "額度排隊通知" in notifications[0]

    # (c) Quota resets -> drain_queued_tasks automatically picks up & finishes both tasks!
    runner.cooldown_until = now_clock[0] - 1
    resumed = service.drain_queued_tasks()
    assert len(resumed) == 2
    # Urgent opus task prioritized first!
    assert resumed[0].urgent is True
    await asyncio.gather(*list(service._tasks))

    done_tasks = store.list_tasks(status="done")
    assert len(done_tasks) == 2
    assert all("自動執行完成" in t.result for t in done_tasks)


def test_resident_claude_records_per_turn_cost_delta_not_cumulative_sum(tmp_path: Path) -> None:
    """Audit fix #5: resident session's cumulative total_cost_usd must not be double-counted."""
    from siro.adapters.models.claude_resident import ResidentClaudeModel
    from siro.brain.tasks_db import set_global_task_store

    store = TaskStore(tmp_path / "tasks.db")
    set_global_task_store(store)
    try:
        model = ResidentClaudeModel(
            model="sonnet",
            binary=tmp_path / "claude",
            workspace=tmp_path,
            state_path=tmp_path / "state.json",
            environment={},
            fallback=_FakeLocalModel(),
        )
        # Claude Code resident stream-json emits cumulative total_cost_usd across 3 turns
        model._record(
            {
                "is_error": False,
                "subtype": "success",
                "total_cost_usd": 12.5,
                "usage": {"input_tokens": 100},
            },
            0.0,
            0,
        )
        model._record(
            {
                "is_error": False,
                "subtype": "success",
                "total_cost_usd": 12.9,
                "usage": {"input_tokens": 50},
            },
            0.0,
            0,
        )
        model._record(
            {
                "is_error": False,
                "subtype": "success",
                "total_cost_usd": 13.1,
                "usage": {"input_tokens": 50},
            },
            0.0,
            0,
        )
        summary = store.usage_summary()
        assert summary["today"]["calls"] == 3  # type: ignore[index]
        # True cost is 12.5 + 0.4 + 0.2 = 13.1 (NOT 12.5 + 12.9 + 13.1 = 38.5!)
        assert abs(float(summary["today"]["cost_usd"]) - 13.1) < 0.001  # type: ignore[index]
    finally:
        set_global_task_store(None)
