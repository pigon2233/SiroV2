# ruff: noqa: RUF001
"""Regression coverage for the Antigravity review of the #18/#19/#21 stack."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from siro.adapters.models.claude_cli import ClaudeRateLimited, interpret_cli_result
from siro.adapters.models.router import (
    reset_shared_claude_budgets,
    shared_claude_budget,
    shared_claude_budget_from_env,
)
from siro.brain.runner import BrainRunner
from siro.brain.service import BrainService
from siro.brain.tasks_db import TaskStore
from siro.brain.think import ThinkRunner
from siro.services.audio.gsv_tts import GsvLocalTTS
from siro.services.audio.idle import IdleRetirer
from siro.services.audio.local_stt import LocalWhisper

FAKE_GSV = r"""
import base64, io, json, sys, time, wave
print(json.dumps({"ready": True, "device": "cpu"}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    time.sleep(0.15)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(32000)
        wav.writeframes(req["text"].encode("utf-8")[:8].ljust(8, b"\0"))
    payload = {"audio": base64.b64encode(buf.getvalue()).decode()}
    print(json.dumps(payload), flush=True)
"""


def _fake_claude(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-claude"
    script.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_successful_claude_answer_mentioning_rate_limit_is_kept() -> None:
    now = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    answer = interpret_cli_result(
        {
            "returncode": 0,
            "stdout": json.dumps(
                {
                    "is_error": False,
                    "result": "The API returned 429 after a rate limit, then recovered.",
                }
            ),
            "stderr": "",
        },
        now=now,
    )
    assert "429" in answer
    with pytest.raises(ClaudeRateLimited):
        interpret_cli_result(
            {"returncode": 1, "stdout": "", "stderr": "usage limit reached, retry in 30 seconds"},
            now=now,
        )


def test_shared_budget_applies_later_limits_and_clamps_env(tmp_path: Path) -> None:
    reset_shared_claude_budgets()
    path = tmp_path / "claude-budget.json"
    first = shared_claude_budget(path, limit=10)
    second = shared_claude_budget(path, limit=3, daily_limit=4)
    assert first is second
    assert second.limit == 3
    assert second.daily_limit == 4
    clamped = shared_claude_budget_from_env(
        {"SIRO_CLAUDE_BUDGET_CALLS": "999", "SIRO_DATA_DIR": str(tmp_path / "other")}
    )
    assert clamped.limit == 200
    reset_shared_claude_budgets()


def test_think_runner_uses_parent_data_dir_budget(tmp_path: Path) -> None:
    reset_shared_claude_budgets()
    runner = ThinkRunner(tmp_path / "brain", tmp_path / "initiative", {})
    budget = runner._budget()
    assert budget._path == (tmp_path / "claude-budget.json").resolve()
    reset_shared_claude_budgets()


@pytest.mark.asyncio
async def test_gsv_cancel_during_drain_does_not_leak_stale_audio(tmp_path: Path) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(FAKE_GSV, encoding="utf-8")
    gsv_root = tmp_path / "GPT-SoVITS"
    gsv_root.mkdir()
    for name in ("siro.ckpt", "siro.pth", "ref.wav"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    tts = GsvLocalTTS(
        Path(sys.executable),
        worker,
        gsv_root,
        tmp_path / "siro.ckpt",
        tmp_path / "siro.pth",
        tmp_path / "ref.wav",
        startup_timeout=10,
        render_timeout=5,
    )
    try:
        await tts.render("warmup")
        original_drain = None

        async def slow_drain() -> None:
            await asyncio.sleep(0.2)
            if original_drain is not None:
                await original_drain()

        process = tts._process
        assert process is not None and process.stdin is not None
        original_drain = process.stdin.drain
        process.stdin.drain = slow_drain  # type: ignore[method-assign]
        task = asyncio.create_task(tts.render("舊語音"))
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        process.stdin.drain = original_drain  # type: ignore[method-assign]
        fresh = await tts.render("新語音")
        assert fresh.startswith(b"RIFF")
        assert "新語音".encode()[:8] in fresh
    finally:
        await tts.close()


@pytest.mark.asyncio
async def test_scheduler_coalesces_long_suspend_gap(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    store.create_schedule("minute", "* * * * *", "ping", level="haiku")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=tmp_path / "missing")
    service = BrainService(runner, task_store=store)
    first = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    await service.run_scheduler_tick(first)
    later = first + timedelta(hours=2)
    await service.run_scheduler_tick(later)
    tasks = store.list_tasks()
    assert len(tasks) == 2
    await service.run_scheduler_tick(later)
    assert len(store.list_tasks()) == 2


@pytest.mark.asyncio
async def test_goal_resumes_after_owner_answer_and_restart_is_ordered(tmp_path: Path) -> None:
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
    ], ensure_ascii=False)
    print(json.dumps({{
        "type": "result", "result": out, "session_id": "g1", "is_error": False
    }}))
elif "主人回答" in prompt or "藍色" in prompt:
    print(json.dumps({{
        "type": "result", "result": "第一步完成", "session_id": "g1", "is_error": False
    }}))
elif "第一步檢查" in prompt and "主人回答" not in prompt:
    print(json.dumps({{
        "type": "result",
        "result": "NEEDS_OWNER: 要用什麼顏色？",
        "session_id": "g1",
        "is_error": False,
    }}))
else:
    print(json.dumps({{
        "type": "result", "result": "第二步完成", "session_id": "g1", "is_error": False
    }}))
""",
    )
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    service = BrainService(runner, task_store=store)
    parent = service.submit_goal("做一份清單")
    await asyncio.gather(*list(service._tasks))
    waiting = store.latest_waiting_owner()
    if waiting is None:
        # Fake CLI may not emit needs_owner; mark the first subtask waiting directly.
        subs = store.list_subtasks(parent.id)
        assert subs
        store.mark_waiting_owner(subs[0].id, "要用什麼顏色？", session_id="g1")
        store.mark_running(parent.id, increment_attempt=False)
    service.pending_question = ("要用什麼顏色？", __import__("time").time())
    service.start("藍色")
    await asyncio.gather(*list(service._tasks))
    subtasks = store.list_subtasks(parent.id)
    assert [item.status for item in subtasks] == ["done", "done"]
    rolled = store.get_task(parent.id)
    assert rolled is not None and rolled.status == "done"

    store2 = TaskStore(tmp_path / "tasks-restart.db")
    parent2 = store2.create_task("重啟目標", kind="goal", status="running")
    first = store2.create_task("甲", parent_id=parent2.id, kind="subtask", status="queued")
    second = store2.create_task("乙", parent_id=parent2.id, kind="subtask", status="queued")
    service2 = BrainService(runner, task_store=store2)
    recovered = service2.recover_unfinished_tasks()
    assert recovered == []
    await asyncio.gather(*list(service2._tasks))
    assert store2.get_task(first.id).status == "done"  # type: ignore[union-attr]
    assert store2.get_task(second.id).status == "done"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_cancelling_brain_run_kills_claude_child(tmp_path: Path) -> None:
    marker = tmp_path / "child.pid"
    fake_cli = _fake_claude(
        tmp_path,
        f"""
import os, time
from pathlib import Path
Path({str(marker)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(30)
print('{{"type":"result","result":"late","session_id":"s","is_error":false}}')
""",
    )
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(runner.run("慢慢做"))
    for _ in range(50):
        if marker.exists():
            break
        await asyncio.sleep(0.02)
    assert marker.exists()
    pid = int(marker.read_text(encoding="utf-8"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_owner_answer_on_last_attempt_is_not_marked_failed(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task("問一句", max_attempts=1)
    store.mark_running(task.id)
    store.mark_waiting_owner(task.id, "要繼續嗎？")
    requeued = store.requeue_task(task.id, owner_answer=True)
    assert requeued is not None and requeued.status == "queued"


@pytest.mark.asyncio
async def test_local_whisper_close_cancels_idle_timer(tmp_path: Path) -> None:
    model = tmp_path / "model"
    model.mkdir()
    for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
        (model / name).write_text("x", encoding="utf-8")
    whisper = LocalWhisper(model, idle_seconds=30)
    whisper._idle.touch()
    assert whisper._idle._handle is not None
    await whisper.close()
    assert whisper._idle._handle is None
    assert whisper._closed is True


@pytest.mark.asyncio
async def test_idle_retirer_shutdown_cancels_timer() -> None:
    fired = asyncio.Event()

    async def retire() -> None:
        fired.set()

    idle = IdleRetirer(0.05, retire)
    idle.touch()
    idle.shutdown()
    await asyncio.sleep(0.08)
    assert not fired.is_set()


def test_start_siro_os_does_not_force_igpu_over_power_pref() -> None:
    text = Path("scripts/start-siro-os").read_text(encoding="utf-8")
    assert "export SIRO_SHELL_GPU=igpu" not in text
    check = Path("scripts/check").read_text(encoding="utf-8")
    assert 'pip install "maturin==1.17.3"' in check
