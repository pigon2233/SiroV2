# ruff: noqa: RUF001
"""Goal subtask sequencing, delivery, pending questions, and max_attempts."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import pytest

from siro.brain.runner import BrainRunner
from siro.brain.service import BrainService
from siro.brain.tasks_db import TaskStore


def _fake_claude(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-claude"
    script.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _service(tmp_path: Path, fake_cli: Path) -> tuple[BrainService, TaskStore]:
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    return BrainService(runner, task_store=store), store


@pytest.mark.asyncio
async def test_goal_subtasks_run_once_in_order_even_if_drain_runs(tmp_path: Path) -> None:
    log = tmp_path / "goals.jsonl"
    fake_cli = _fake_claude(
        tmp_path,
        f"""
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
Path({str(log)!r}).open("a", encoding="utf-8").write(json.dumps(prompt, ensure_ascii=False) + "\\n")
if "拆解" in prompt:
    out = json.dumps([
        {{"goal": "第一步檢查", "level": "haiku"}},
        {{"goal": "第二步實作", "level": "sonnet"}},
        {{"goal": "第三步驗證", "level": "haiku"}},
    ], ensure_ascii=False)
else:
    out = "完成:" + prompt[-12:]
print(json.dumps({{"type": "result", "result": out, "session_id": "g1", "is_error": False}}))
""",
    )
    service, store = _service(tmp_path, fake_cli)
    parent = service.submit_goal("做一份可靠的清單")
    drain_task = asyncio.create_task(_drain_until_done(service, store, parent.id))
    await asyncio.gather(*list(service._tasks), drain_task)
    subtasks = store.list_subtasks(parent.id)
    assert [s.status for s in subtasks] == ["done", "done", "done"]
    prompts = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    step_prompts = [p for p in prompts if "本步驟目標" in p]
    assert len(step_prompts) == 3
    assert "第一步檢查" in step_prompts[0]
    assert "第二步實作" in step_prompts[1]
    assert "第三步驗證" in step_prompts[2]


async def _drain_until_done(service: BrainService, store: TaskStore, parent_id: str) -> None:
    for _ in range(50):
        service.drain_queued_tasks()
        parent = store.get_task(parent_id)
        if parent is not None and parent.status in {"done", "failed"}:
            return
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_failed_subtask_fails_remaining_and_parent(tmp_path: Path) -> None:
    fake_cli = _fake_claude(
        tmp_path,
        """
import json, sys
prompt = sys.stdin.read()
if "拆解" in prompt:
    out = json.dumps([
        {"goal": "先做會成功的一步", "level": "haiku"},
        {"goal": "BROKEN 這一步會失敗", "level": "sonnet"},
        {"goal": "不該再執行的第三步", "level": "haiku"},
    ], ensure_ascii=False)
    print(json.dumps({"type": "result", "result": out, "session_id": "g2", "is_error": False}))
elif "BROKEN" in prompt:
    print("not json at all")
    sys.exit(2)
else:
    print(json.dumps({"type": "result", "result": "ok", "session_id": "g2", "is_error": False}))
""",
    )
    service, store = _service(tmp_path, fake_cli)
    parent = service.submit_goal("會在第二步失敗的目標")
    await asyncio.gather(*list(service._tasks))
    subtasks = store.list_subtasks(parent.id)
    assert [s.status for s in subtasks] == ["done", "failed", "failed"]
    assert store.get_task(parent.id) is not None
    assert store.get_task(parent.id).status == "failed"


@pytest.mark.asyncio
async def test_delivery_error_does_not_overwrite_done(tmp_path: Path) -> None:
    fake_cli = _fake_claude(
        tmp_path,
        """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "result": "做完了", "session_id": "d1", "is_error": False}))
""",
    )
    service, store = _service(tmp_path, fake_cli)

    async def boom(bubble: str, spoken: str, remembered: str) -> None:
        del bubble, spoken, remembered
        raise RuntimeError("delivery down")

    service.deliver = boom
    rec = store.create_task("整理桌面")
    service.start(rec.goal, task_id=rec.id)
    await asyncio.gather(*list(service._tasks))
    final = store.get_task(rec.id)
    assert final is not None
    assert final.status == "done"
    assert final.result == "做完了"


@pytest.mark.asyncio
async def test_scheduled_task_does_not_consume_pending_question(tmp_path: Path) -> None:
    log = tmp_path / "prompts.jsonl"
    fake_cli = _fake_claude(
        tmp_path,
        f"""
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
Path({str(log)!r}).open("a", encoding="utf-8").write(json.dumps(prompt, ensure_ascii=False) + "\\n")
if "ASK" in prompt:
    out = "NEEDS_OWNER: 要刪掉舊檔案嗎？"
else:
    out = "排程做完了"
print(json.dumps({{"type": "result", "result": out, "session_id": "q1", "is_error": False}}))
""",
    )
    service, store = _service(tmp_path, fake_cli)
    asking = store.create_task("ASK 先問主人")
    service.start(asking.goal, task_id=asking.id)
    await asyncio.gather(*list(service._tasks))
    assert service.pending_question is not None
    question = service.pending_question[0]
    store.create_schedule("nightly", "* * * * *", "整理日誌")
    from datetime import datetime

    service.tick_schedules(datetime(2026, 12, 29, 8, 0))
    await asyncio.gather(*list(service._tasks))
    prompts = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    scheduled = [p for p in prompts if "排程" in p]
    assert scheduled
    assert all("主人回答了你剛才的問題" not in p for p in scheduled)
    assert service.pending_question is not None
    assert service.pending_question[0] == question


def test_max_attempts_blocks_requeue_and_drain(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    rec = store.create_task("只能試一次", max_attempts=1)
    store.mark_running(rec.id)
    updated = store.requeue_task(rec.id, note="retry")
    assert updated is not None
    assert updated.status == "failed"
    queued = store.create_task("也只能試一次", max_attempts=1)
    store.mark_running(queued.id)
    store.requeue_task(queued.id)
    fake_cli = _fake_claude(
        tmp_path,
        """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "result": "不該跑", "session_id": "m1", "is_error": False}))
""",
    )
    service, _ = _service(tmp_path, fake_cli)
    service.task_store = store
    started = service.drain_queued_tasks()
    assert started == []
    assert store.get_task(queued.id) is not None
    assert store.get_task(queued.id).status == "failed"
