from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from siro.brain.heartbeat import RETRY_SECONDS, STATE_FILE, BrainHeartbeat
from siro.brain.runner import BrainResult

TZ = timezone(timedelta(hours=8))


class FakeRunner:
    def __init__(self, result: BrainResult | Exception | None = None) -> None:
        self.busy = False
        self.is_available = True
        self.result = result or BrainResult("done", "OK 整理完了")
        self.prompts: list[str] = []

    def available(self) -> bool:
        return self.is_available

    async def run(self, task: str, *, timeout: float | None = None) -> BrainResult:
        self.prompts.append(task)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def at(hour: int, day: int = 10, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def beat(tmp_path: Path, runner: FakeRunner, clock: Clock, hour: int = 3) -> BrainHeartbeat:
    return BrainHeartbeat(runner, tmp_path, hour=hour, now=clock)


def test_disabled_unless_flag_is_set(tmp_path: Path) -> None:
    runner = FakeRunner()
    assert BrainHeartbeat.from_env(runner, tmp_path, {}) is None
    assert BrainHeartbeat.from_env(runner, tmp_path, {"SIRO_BRAIN_HEARTBEAT": "0"}) is None
    on = {"SIRO_BRAIN_HEARTBEAT": "1", "SIRO_BRAIN_HEARTBEAT_HOUR": "5"}
    configured = BrainHeartbeat.from_env(runner, tmp_path, on)
    assert configured is not None and configured.hour == 5
    with pytest.raises(ValueError):
        BrainHeartbeat.from_env(runner, tmp_path, {**on, "SIRO_BRAIN_HEARTBEAT_HOUR": "x"})
    with pytest.raises(ValueError):
        BrainHeartbeat.from_env(runner, tmp_path, {**on, "SIRO_BRAIN_HEARTBEAT_HOUR": "24"})


@pytest.mark.asyncio
async def test_runs_once_per_day_after_the_hour(tmp_path: Path) -> None:
    runner, clock = FakeRunner(), Clock(at(2, minute=59))
    heartbeat = beat(tmp_path, runner, clock)
    assert await heartbeat.tick() == "idle"  # before the hour: nothing runs
    assert runner.prompts == []
    clock.moment = at(3, minute=1)
    assert await heartbeat.tick() == "done"
    assert len(runner.prompts) == 1 and "HEARTBEAT.md" in runner.prompts[0]
    assert "memory/2026-12-10.md" in runner.prompts[0]
    clock.moment = at(15)
    await heartbeat.tick()
    assert len(runner.prompts) == 1  # same day: not again
    record = json.loads((tmp_path / STATE_FILE).read_text(encoding="utf-8"))
    assert record["done_date"] == "2026-12-10" and record["summary"] == "OK 整理完了"
    clock.moment = at(3, day=11, minute=5)
    assert await heartbeat.tick() == "done"
    assert len(runner.prompts) == 2  # next day: again


@pytest.mark.asyncio
async def test_survives_restart_without_rerunning(tmp_path: Path) -> None:
    clock = Clock(at(4))
    first, second = FakeRunner(), FakeRunner()
    assert await beat(tmp_path, first, clock).tick() == "done"
    assert await beat(tmp_path, second, clock).tick() == "idle"
    assert second.prompts == []


@pytest.mark.asyncio
async def test_busy_or_unavailable_brain_is_not_an_attempt(tmp_path: Path) -> None:
    runner, clock = FakeRunner(), Clock(at(4))
    heartbeat = beat(tmp_path, runner, clock)
    runner.busy = True
    assert await heartbeat.tick() == "skipped"
    runner.busy, runner.is_available = False, False
    assert await heartbeat.tick() == "skipped"
    assert runner.prompts == [] and not (tmp_path / STATE_FILE).exists()
    runner.is_available = True
    assert await heartbeat.tick() == "done"  # picked up on the next check, not lost


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result", [BrainResult("error", detail="boom"), RuntimeError("crash"), BrainResult("limit")]
)
async def test_failure_is_retried_later_not_in_a_loop(
    tmp_path: Path, result: BrainResult | Exception
) -> None:
    runner, clock = FakeRunner(result), Clock(at(4))
    heartbeat = beat(tmp_path, runner, clock)
    assert await heartbeat.tick() == "failed"
    clock.moment = at(4) + timedelta(seconds=RETRY_SECONDS - 60)
    await heartbeat.tick()
    assert len(runner.prompts) == 1  # still inside the retry window
    runner.result = BrainResult("done", "OK")
    clock.moment = at(4) + timedelta(seconds=RETRY_SECONDS + 60)
    assert await heartbeat.tick() == "done"
    assert len(runner.prompts) == 2
    record = json.loads((tmp_path / STATE_FILE).read_text(encoding="utf-8"))
    assert "done_date" in record


@pytest.mark.asyncio
async def test_corrupt_state_file_does_not_block(tmp_path: Path) -> None:
    (tmp_path / STATE_FILE).write_text("[not json", encoding="utf-8")
    runner = FakeRunner()
    assert await beat(tmp_path, runner, Clock(at(4))).tick() == "done"
    (tmp_path / STATE_FILE).write_text('["list"]', encoding="utf-8")
    assert BrainHeartbeat(runner, tmp_path, now=Clock(at(4, day=11))).due()
