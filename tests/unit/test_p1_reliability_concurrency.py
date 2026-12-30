"""Regression coverage for foreground state, Claude budget, scheduler, gestures, ESP32."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from siro.adapters.body.web import MinimalWebBodyAdapter, WebSocketBodyTransport
from siro.adapters.models.claude_cli import ClaudeRateLimited
from siro.adapters.models.mock import MockModel
from siro.adapters.models.router import (
    ClaudeBudget,
    ModelRouter,
    RouteProvider,
    install_claude_budget,
    reset_shared_claude_budgets,
    shared_claude_budget,
)
from siro.brain.runner import BrainRunner
from siro.brain.service import BrainService
from siro.brain.tasks_db import TaskStore
from siro.core.conversation import TurnState
from siro.ports.models import CancellationToken, ModelChunk, ModelRequest, Privacy
from siro.presence.gestures import GestureController, GestureTrigger
from siro.services.presentation.gateway import (
    Esp32ReactionGate,
    GatewayHub,
    create_app,
    schedule_gesture_broadcast,
)
from siro.services.presentation.integrated import IntegratedCompanion
from siro.services.tools.claude import ClaudeUnavailable, ask_claude


@pytest.fixture(autouse=True)
def _reset_budget() -> None:
    reset_shared_claude_budgets()
    yield
    reset_shared_claude_budgets()


def _companion(tmp_path: Path, model: object | None = None) -> IntegratedCompanion:
    return IntegratedCompanion(
        tmp_path,
        model or MockModel(("我在這裡。",)),
        GatewayHub(),
        MinimalWebBodyAdapter(WebSocketBodyTransport()),
        privacy=Privacy.LOCAL_ONLY,
    )


@pytest.mark.asyncio
async def test_foreground_resets_when_assistant_started_emit_fails(tmp_path: Path) -> None:
    controller = _companion(tmp_path)
    original = controller._broadcast_stream

    async def boom(stream_id: str, message: dict[str, object], *, urgent: bool = False) -> None:
        if message.get("type") == "assistant_started":
            raise RuntimeError("emit failed")
        await original(stream_id, message, urgent=urgent)

    controller._broadcast_stream = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="emit failed"):
        await controller.respond("browser", "你好")
    assert controller.foreground_active is False
    assert "browser" not in controller._active_sessions


class SlowModel:
    name = "slow"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        del request, cancellation
        self.calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.started.set()
        await self.release.wait()
        self.in_flight -= 1
        yield ModelChunk("text", f"回覆{self.calls}")
        yield ModelChunk("finished")


@pytest.mark.asyncio
async def test_same_session_requests_are_serialized(tmp_path: Path) -> None:
    model = SlowModel()
    controller = _companion(tmp_path, model)
    first = asyncio.create_task(controller.respond("browser", "第一句"))
    await model.started.wait()
    second = asyncio.create_task(controller.respond("browser", "第二句"))
    await asyncio.sleep(0.05)
    assert model.max_in_flight == 1
    model.release.set()
    await asyncio.gather(first, second)
    assert model.calls == 2
    assert model.max_in_flight == 1
    assert controller.foreground_active is False
    assert controller._run_ids == {}


@pytest.mark.asyncio
async def test_finish_candidate_clears_run_id_when_cleanup_raises(tmp_path: Path) -> None:
    controller = _companion(tmp_path)
    await controller._ensure_core()
    controller._runtime_profile = "candidate"
    controller._run_ids["browser"] = "run-1"
    controller._event_streams["run-1"] = "stream-1"

    async def broken_finish(run_id: str) -> None:
        del run_id
        raise RuntimeError("journal failed")

    assert controller._agent_runs is not None
    controller._agent_runs.finish_journal = broken_finish  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="journal failed"):
        await controller._finish_candidate("run-1", "browser", TurnState.FAILED, "boom")
    assert "browser" not in controller._run_ids
    assert controller.foreground_active is False


class Script:
    def __init__(self, label: str, error: Exception | None = None) -> None:
        self.name = label
        self.error = error
        self.calls = 0

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        del request, cancellation
        self.calls += 1
        if self.error is not None:
            raise self.error
        yield ModelChunk("text", self.name)
        yield ModelChunk("finished")


class PartialRateLimit:
    name = "partial-claude"

    def __init__(self) -> None:
        self.calls = 0

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        del request, cancellation
        self.calls += 1
        yield ModelChunk("text", "已經開始")
        raise ClaudeRateLimited()


def _collect(router: ModelRouter, text: str) -> list[ModelChunk]:
    async def run() -> list[ModelChunk]:
        chunks: list[ModelChunk] = []
        request = ModelRequest(text, "gen-1", Privacy.CLOUD_ALLOWED, max_output_tokens=1536)
        async for chunk in router.stream(request, CancellationToken()):
            chunks.append(chunk)
        return chunks

    return asyncio.run(run())


def test_claude_only_non_reason_request_charges_budget(tmp_path: Path) -> None:
    budget = ClaudeBudget(tmp_path / "budget.json", limit=1)
    claude = Script("claude")
    router = ModelRouter((RouteProvider("claude", "claude:haiku", claude),), budget=budget)
    chunks = _collect(router, "你好")
    assert chunks[-2].text == "claude"
    assert budget.peek().remaining == 0
    second = _collect(router, "再問一次")
    assert claude.calls == 1
    assert any("次數已用完" in chunk.text for chunk in second)


def test_rate_limit_is_recorded_after_partial_output_and_on_last_provider(tmp_path: Path) -> None:
    start = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    budget = ClaudeBudget(tmp_path / "rate.json", limit=5, clock=lambda: start)
    partial = PartialRateLimit()
    router = ModelRouter(
        (RouteProvider("claude", "claude:haiku", partial),),
        budget=budget,
        cooldown=timedelta(minutes=15),
        clock=lambda: start,
    )
    with pytest.raises(ClaudeRateLimited):
        _collect(router, "幫我寫程式")
    view = budget.peek()
    assert view.allowed is False
    assert view.reason == "rate_limit"


@pytest.mark.asyncio
async def test_ask_claude_and_brain_runner_share_budget(tmp_path: Path) -> None:
    budget = shared_claude_budget(tmp_path / "claude-budget.json", limit=1)
    install_claude_budget(budget)
    fake = tmp_path / "claude"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':False,"
        "'result':'OK','session_id':'s','num_turns':1}))\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    async def run(argv: tuple[str, ...], **options: object) -> dict[str, object]:
        del argv, options
        return {"returncode": 0, "stdout": json.dumps({"is_error": False, "result": "晴"})}

    first = await ask_claude({"task": "查天氣"}, binary=fake, run=run)
    assert first["answer"] == "晴"
    assert budget.peek().remaining == 0
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=fake)
    runner.root.mkdir()
    assert runner.available() is False
    with pytest.raises(ClaudeUnavailable, match="budget"):
        await ask_claude({"task": "再查一次"}, binary=fake, run=run)


@pytest.mark.asyncio
async def test_ask_claude_does_not_charge_budget_from_data_dir_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path))
    fake = tmp_path / "claude"
    fake.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    fake.chmod(0o755)

    async def run(argv: tuple[str, ...], **options: object) -> dict[str, object]:
        del argv, options
        return {"returncode": 0, "stdout": json.dumps({"is_error": False, "result": "晴"})}

    for _ in range(12):
        result = await ask_claude({"task": "查天氣"}, binary=fake, run=run)
        assert result["answer"] == "晴"
    assert not (tmp_path / "claude-budget.json").exists()


@pytest.mark.asyncio
async def test_health_stays_responsive_during_slow_notify(tmp_path: Path) -> None:
    started = threading.Event()

    def slow_notify(message: str) -> bool:
        del message
        started.set()
        time.sleep(1.5)
        return True

    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=tmp_path / "missing")
    service = BrainService(runner, task_store=store, notify_fn=slow_notify)
    notify_task = asyncio.create_task(service._notify_owner("slow"))
    await asyncio.to_thread(started.wait, 1.0)
    app = create_app()
    began = time.perf_counter()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8000",
    ) as client:
        response = await client.get("/health/live")
    elapsed = time.perf_counter() - began
    assert response.status_code == 200
    assert elapsed < 0.5
    await notify_task


@pytest.mark.asyncio
async def test_scheduler_fires_a_minute_crossed_during_delay(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    store.create_schedule("minute", "* * * * *", "ping", level="haiku")
    runner = BrainRunner(tmp_path / "brain", tmp_path, {}, binary=tmp_path / "missing")
    service = BrainService(runner, task_store=store)
    first = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    await service.run_scheduler_tick(first)
    later = datetime(2026, 12, 30, 10, 2, tzinfo=UTC)
    await service.run_scheduler_tick(later)
    tasks = store.list_tasks()
    minutes = sorted({task.goal for task in tasks})
    assert any("ping" in goal for goal in minutes)
    assert len(tasks) == 3


def test_gesture_stop_does_not_drop_a_live_thread() -> None:
    release = threading.Event()
    started = threading.Event()

    def hang() -> None:
        started.set()
        release.wait(30)

    controller = GestureController(devices_fn=lambda: [])
    thread = threading.Thread(target=hang, name="hang-gesture")
    thread.start()
    started.wait(1)
    controller._thread = thread
    controller._enabled = True
    controller.stop()
    assert thread.is_alive()
    assert controller._thread is thread
    status = controller.start()
    # A timed-out stop leaves the old thread alive with the stop flag set.
    # start() must not pretend recognition resumed on that dying thread.
    assert controller._thread is thread
    assert status.enabled is False
    release.set()
    thread.join(1)


@pytest.mark.asyncio
async def test_gesture_broadcast_from_background_thread() -> None:
    hub = GatewayHub()
    seen: list[dict[str, object]] = []

    async def capture(message: dict[str, object], *, urgent: bool = False) -> None:
        del urgent
        seen.append(message)

    hub.broadcast = capture  # type: ignore[method-assign]
    loop = asyncio.get_running_loop()
    trigger = GestureTrigger("Open_Palm", "toggle_mute", "pause", 0.9, 1.0)

    def from_thread() -> None:
        schedule_gesture_broadcast(loop, hub, trigger)

    await asyncio.to_thread(from_thread)
    for _ in range(20):
        if seen:
            break
        await asyncio.sleep(0.01)
    assert seen and seen[0]["type"] == "gesture_action"


@pytest.mark.asyncio
async def test_esp32_reaction_gate_returns_before_slow_reaction() -> None:
    gate = Esp32ReactionGate()
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow() -> None:
        started.set()
        await asyncio.sleep(0.4)
        finished.set()

    now = datetime.now(UTC)
    payload = b'{"device":"siro-node-01","event":"button_pressed"}'
    began = time.perf_counter()
    assert gate.is_duplicate(payload, now) is False
    gate.schedule(slow())
    elapsed = time.perf_counter() - began
    assert elapsed < 0.2
    await started.wait()
    assert finished.is_set() is False
    assert gate.is_duplicate(payload, now) is True
    await finished.wait()
    await gate.close()


@pytest.mark.asyncio
async def test_lifespan_cancels_warmup_before_closing_tts() -> None:
    order: list[str] = []

    class FakeTTS:
        async def warm(self) -> None:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                order.append("warmup-cancelled")
                raise

        async def close(self) -> None:
            order.append("tts-closed")

    app = create_app(text_to_speech=FakeTTS())
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.05)
    assert order[:2] == ["warmup-cancelled", "tts-closed"]
