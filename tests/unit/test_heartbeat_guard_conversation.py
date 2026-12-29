"""Heartbeat guard must not cap normal conversation or drain quota on idle ticks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from siro.adapters.body.web import MinimalWebBodyAdapter, WebSocketBodyTransport
from siro.adapters.models.mock import MockModel
from siro.agenda import initiative
from siro.agenda.core import Agenda
from siro.companion.flags import CompanionFlags
from siro.companion.runtime import CompanionRuntime, reset_shared_runtime, shared_runtime
from siro.config import ProactivitySettings
from siro.ports.models import Privacy
from siro.services.presentation.gateway_hub import GatewayHub
from siro.services.presentation.integrated import IntegratedCompanion

TPE = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeGuard:
    def __init__(self) -> None:
        self.realtime_used = 0
        self.background_used = 0
        self.realtime_limit = 24
        self.background_limit = 6

    def check_and_consume(
        self,
        lane: str,
        now_rfc3339: str,
        estimated_tokens: int = 0,
        is_proactive_or_background: bool = False,
    ) -> tuple[bool, str, int, int, int, int]:
        del now_rfc3339, estimated_tokens, is_proactive_or_background
        if lane == "realtime":
            if self.realtime_used >= self.realtime_limit:
                return (
                    False,
                    "realtime_call_limit_exceeded",
                    self.realtime_used,
                    self.realtime_limit,
                    self.background_used,
                    self.background_limit,
                )
            self.realtime_used += 1
            return (
                True,
                "allowed",
                self.realtime_used,
                self.realtime_limit,
                self.background_used,
                self.background_limit,
            )
        if self.background_used >= self.background_limit:
            return (
                False,
                "background_call_limit_exceeded",
                self.realtime_used,
                self.realtime_limit,
                self.background_used,
                self.background_limit,
            )
        self.background_used += 1
        return (
            True,
            "allowed",
            self.realtime_used,
            self.realtime_limit,
            self.background_used,
            self.background_limit,
        )

    def is_quiet_hours(self, now_rfc3339: str) -> bool:
        del now_rfc3339
        return False

    def snapshot(self) -> tuple[int, int, int, int, int, int]:
        return (
            self.realtime_used,
            self.realtime_limit,
            self.background_used,
            self.background_limit,
            0,
            0,
        )


class FakeNative:
    class HeartbeatGuard:
        guard = FakeGuard()

        @staticmethod
        def from_config_file(path: str) -> FakeGuard:
            del path
            return FakeNative.HeartbeatGuard.guard


def _runtime(tmp_path: Path) -> CompanionRuntime:
    FakeNative.HeartbeatGuard.guard = FakeGuard()
    cfg = tmp_path / "companion.yaml"
    cfg.write_text((REPO_ROOT / "config" / "companion.yaml").read_text(encoding="utf-8"))
    return CompanionRuntime(
        flags=CompanionFlags(heartbeat_guard=True),
        config_path=cfg,
        stance_path=REPO_ROOT / "config" / "core_stance.yaml",
        fep_rules_path=tmp_path / "missing-fep.json",
        telemetry_log_path=tmp_path / "telemetry.jsonl",
        native_module=FakeNative,
    )


@pytest.fixture(autouse=True)
def _reset_shared() -> None:
    reset_shared_runtime()
    yield
    reset_shared_runtime()


@pytest.mark.asyncio
async def test_fifty_normal_turns_succeed_with_heartbeat_guard_enabled(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    hub = GatewayHub()
    notices: list[str] = []
    original = hub.broadcast

    async def capture(message: dict[str, object], *, urgent: bool = False) -> None:
        if message.get("type") == "assistant_delta":
            notices.append(str(message.get("text") or ""))
        await original(message, urgent=urgent)

    hub.broadcast = capture  # type: ignore[method-assign]
    controller = IntegratedCompanion(
        tmp_path,
        MockModel(("我在這裡。",)),
        hub,
        MinimalWebBodyAdapter(WebSocketBodyTransport()),
        privacy=Privacy.LOCAL_ONLY,
        companion=runtime,
    )
    for index in range(50):
        await controller.respond("guard-session", f"第{index}句正常對話")
    assert runtime.heartbeat_guard_active
    assert FakeNative.HeartbeatGuard.guard.realtime_used == 0
    assert not any("陪伴對話額度" in text for text in notices)
    assert sum(1 for text in notices if "我在這裡" in text) == 50


def test_shared_runtime_is_reused_across_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIRO_COMPANION_HEARTBEAT_GUARD", raising=False)
    first = shared_runtime()
    second = shared_runtime()
    assert first is second


@pytest.mark.asyncio
async def test_agenda_tick_does_not_consume_background_quota_before_think_interval(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    asks: list[str] = []

    async def last_chat() -> datetime:
        return datetime(2026, 12, 15, 10, 0, tzinfo=TPE)

    class Brain:
        async def ask(self, prompt: str) -> str | None:
            asks.append(prompt)
            return None

    now = datetime(2026, 12, 15, 14, 0, tzinfo=TPE)
    thinker = initiative.Initiative(tmp_path, ask=Brain().ask, last_chat=last_chat)
    spoken: list[str] = []

    async def say(_prompt: str, fallback: str | None) -> str | None:
        spoken.append(fallback or "")
        return fallback

    agenda = Agenda(
        tmp_path,
        say=say,
        thinker=thinker,
        companion=runtime,
        clock=lambda: now,
        settings=ProactivitySettings(enabled=True, quiet_start="23:00", quiet_end="06:00"),
    )
    await agenda.tick(now)
    used_after_first = FakeNative.HeartbeatGuard.guard.background_used
    assert asks
    assert used_after_first >= 1
    await agenda.tick(now + timedelta(minutes=5))
    assert FakeNative.HeartbeatGuard.guard.background_used == used_after_first
    peek = runtime.peek_llm_budget(
        lane="background",
        now=now,
        is_proactive_or_background=True,
    )
    assert peek.background_used == used_after_first
