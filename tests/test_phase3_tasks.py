"""Tests for Phase 3: tasks.db, restart --resume recovery, cron schedules, goal decomposition."""

from __future__ import annotations

import asyncio
import json
import stat
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.brain.runner import BrainRunner
from siro.brain.service import BrainService, build_router
from siro.brain.tasks_db import (
    TaskStore,
    cron_matches,
    parse_cron_expr,
    parse_subtasks,
)


def _fake_claude(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-claude"
    script.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


# ---- Cron parser & 7-day 08:00 schedule verification ----


def test_cron_parser_matches_daily_8am_across_7_days_and_rejects_invalid() -> None:
    start = datetime(2026, 12, 14, 8, 0)  # Monday
    for day in range(7):
        dt = start + timedelta(days=day)
        assert cron_matches("0 8 * * *", dt) is True
        assert cron_matches("0 8 * * *", dt.replace(minute=1)) is False
        assert cron_matches("0 8 * * *", dt.replace(hour=7)) is False

    # Step, range, list, Sunday=0 or 7
    assert cron_matches("*/15 9-17 * * 1-5", datetime(2026, 12, 16, 10, 30)) is True
    assert cron_matches("*/15 9-17 * * 1-5", datetime(2026, 12, 20, 10, 30)) is False  # Sunday
    assert cron_matches("0 9 * * 0", datetime(2026, 12, 20, 9, 0)) is True
    assert cron_matches("0 9 * * 7", datetime(2026, 12, 20, 9, 0)) is True

    for bad in ("0 8 * *", "60 8 * * *", "0 24 * * *", "0 8 * * 8", "*/0 * * * *", "5-2 * * * *"):
        with pytest.raises(ValueError):
            parse_cron_expr(bad)


def test_parse_subtasks_supports_json_fences_and_bullets() -> None:
    fenced = (
        '```json\n[{"goal": "分析紀錄", "level": "haiku"}, '
        '{"goal": "寫修正", "level": "opus"}]\n```'
    )
    assert parse_subtasks(fenced) == [("分析紀錄", "haiku"), ("寫修正", "opus")]

    bullets = "1. 檢查設定檔\n2. 跑測試確認\n"
    assert parse_subtasks(bullets) == [("檢查設定檔", "sonnet"), ("跑測試確認", "sonnet")]


# ---- SQLite TaskStore persistence across reopen ----


def test_task_store_persists_across_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "tasks.db"
    store1 = TaskStore(db_path)
    t = store1.create_task("整理昨天的系統紀錄", level="haiku")
    store1.mark_running(t.id)
    store1.update_session(t.id, "claude-sess-99")

    # Simulate restart by opening a fresh TaskStore instance on the same file
    store2 = TaskStore(db_path)
    loaded = store2.get_task(t.id)
    assert loaded is not None
    assert loaded.status == "running"
    assert loaded.attempts == 1
    assert loaded.session_id == "claude-sess-99"
    assert loaded.level == "haiku"

    recovered = store2.recover_interrupted_tasks()
    assert [r.id for r in recovered] == [t.id]
    assert recovered[0].status == "queued"
    assert recovered[0].session_id == "claude-sess-99"


# ---- Mid-task restart recovery with `claude --resume` ----


@pytest.mark.asyncio
async def test_service_recovers_interrupted_task_with_claude_resume(tmp_path: Path) -> None:
    argv_log = tmp_path / "argv.json"
    fake_cli = _fake_claude(
        tmp_path,
        f"""
import json, sys
from pathlib import Path
Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
sys.stdin.read()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "sess-mid-crash-42"}}))
payload = {{
    "type": "result",
    "result": "接續完成了原本做到一半的工作",
    "session_id": "sess-mid-crash-42",
    "is_error": False,
}}
print(json.dumps(payload))
""",
    )

    db_path = tmp_path / "tasks.db"
    # Pre-seed an interrupted "running" task from before restart
    pre_store = TaskStore(db_path)
    interrupted = pre_store.create_task("部署前檢查並產生摘要")
    pre_store.mark_running(interrupted.id)
    pre_store.update_session(interrupted.id, "sess-mid-crash-42")

    # Simulate restarted backend with a brand new BrainService & TaskStore
    store = TaskStore(db_path)
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    service = BrainService(runner, task_store=store)
    delivered: list[str] = []

    async def deliver(bubble: str, spoken: str, remembered: str) -> None:
        delivered.append(bubble)

    service.deliver = deliver
    recovered = service.recover_unfinished_tasks()
    assert len(recovered) == 1
    assert recovered[0].id == interrupted.id

    await asyncio.gather(*list(service._tasks))

    # Confirm `--resume sess-mid-crash-42` was passed to claude!
    recorded_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--resume" in recorded_argv
    assert recorded_argv[recorded_argv.index("--resume") + 1] == "sess-mid-crash-42"

    final = store.get_task(interrupted.id)
    assert final is not None
    assert final.status == "done"
    assert final.attempts == 2  # 1 before crash + 1 resumed
    assert "接續完成" in final.result
    assert delivered and "接續完成" in delivered[0]


# ---- Schedule registration & 7-day 08:00 execution without duplicates ----


@pytest.mark.asyncio
async def test_schedule_api_and_7_day_8am_execution(tmp_path: Path) -> None:
    fake_cli = _fake_claude(
        tmp_path,
        """
import json, sys
sys.stdin.read()
payload = {
    "type": "result",
    "result": "已整理昨日紀錄",
    "session_id": "sched-s1",
    "is_error": False,
}
print(json.dumps(payload))
""",
    )
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    service = BrainService(runner, task_store=store)

    app = FastAPI()
    app.include_router(build_router(service))
    client = TestClient(app)

    # Register "每天 8:00 整理昨天的紀錄"
    resp = client.post(
        "/v1/brain/schedule",
        json={"name": "daily-log-digest", "cron": "0 8 * * *", "goal": "整理昨天的紀錄"},
    )
    assert resp.status_code == 200
    sched_id = resp.json()["schedule"]["id"]

    # Invalid cron rejected with 400
    bad_resp = client.post(
        "/v1/brain/schedule",
        json={"name": "bad", "cron": "99 99 * * *", "goal": "nope"},
    )
    assert bad_resp.status_code == 400

    # Simulate 7 consecutive days at 08:00 (+ duplicate tick at same minute & non-matching 08:05)
    base_day = datetime(2026, 12, 17, 8, 0)
    for offset in range(7):
        t_8am = base_day + timedelta(days=offset)
        first = service.tick_schedules(t_8am)
        dup = service.tick_schedules(t_8am)
        other = service.tick_schedules(t_8am.replace(minute=5))
        assert len(first) == 1
        assert dup == []
        assert other == []
        await asyncio.gather(*list(service._tasks))

    scheduled_tasks = store.list_tasks(kind="scheduled", limit=20)
    assert len(scheduled_tasks) == 7
    assert all(t.status == "done" for t in scheduled_tasks)

    # Delete schedule cleanly
    del_resp = client.delete(f"/v1/brain/schedule/{sched_id}")
    assert del_resp.status_code == 200
    assert client.get("/v1/brain/schedule").json()["schedules"] == []


# ---- Big goal automatic decomposition + parent roll-up + daily progress report ----


@pytest.mark.asyncio
async def test_big_goal_decomposition_executes_subtasks_and_rolls_up_parent(tmp_path: Path) -> None:
    counter_file = tmp_path / "call_count.txt"
    fake_cli = _fake_claude(
        tmp_path,
        f"""
import json, sys
from pathlib import Path
p = Path({str(counter_file)!r})
n = int(p.read_text()) if p.exists() else 0
n += 1
p.write_text(str(n))
sys.stdin.read()
if n == 1:
    out = json.dumps([
        {{"goal": "盤點現有日誌格式", "level": "haiku"}},
        {{"goal": "實作統計腳本", "level": "sonnet"}},
        {{"goal": "跑測試確認無誤", "level": "haiku"}},
    ], ensure_ascii=False)
else:
    out = f"子任務 #{{n - 1}} 已完成並驗證"
payload = {{"type": "result", "result": out, "session_id": f"goal-s-{{n}}", "is_error": False}}
print(json.dumps(payload))
""",
    )
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake_cli)
    runner.root.mkdir(parents=True, exist_ok=True)
    service = BrainService(runner, task_store=store)
    delivered: list[str] = []

    async def deliver(bubble: str, spoken: str, remembered: str) -> None:
        delivered.append(bubble)

    service.deliver = deliver

    parent = service.submit_goal("建立每日系統健康統計報表")
    await asyncio.gather(*list(service._tasks))

    final_parent = store.get_task(parent.id)
    assert final_parent is not None
    assert final_parent.status == "done"

    subtasks = store.list_subtasks(parent.id)
    assert len(subtasks) == 3
    assert [s.status for s in subtasks] == ["done", "done", "done"]
    assert [s.level for s in subtasks] == ["haiku", "sonnet", "haiku"]

    report = store.build_daily_progress_report()
    assert "每日目標進度回報" in report
    assert "3/3 完成" in report
    assert delivered and "大目標已完成" in delivered[-1]


def test_task_store_does_not_leak_connections(tmp_path: Path) -> None:
    import gc
    import os

    store = TaskStore(tmp_path / "tasks.db")
    gc.disable()  # the leak was hidden until the collector happened to run
    try:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(50):
            store.list_tasks()
            store.usage_summary()
        assert len(os.listdir("/proc/self/fd")) <= before
    finally:
        gc.enable()
