# ruff: noqa: RUF001
"""Phase 1 integration tests for SIRO 2.1 silicon companion architecture."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from siro.agenda.core import Agenda
from siro.agenda.store import add_new, load, new_item, save
from siro.companion.flags import CompanionFlags, flags_from_env
from siro.companion.runtime import CompanionRuntime
from siro.contracts.events import (
    GoalTransitionEvent,
    GoalTransitionPayload,
    Priority,
    Privacy,
)
from siro.persistence.affect import SQLiteAffectRepository
from siro.persistence.relationships import SQLiteRelationshipRepository
from siro.persistence.sqlite import SQLiteStore
from siro.services.affect.coordinator import AffectCoordinator

TPE = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_runtime(
    tmp_path: Path,
    *,
    flags: CompanionFlags,
    quiet_start: str = "01:00",
    quiet_end: str = "08:00",
) -> CompanionRuntime:
    cfg_text = (REPO_ROOT / "config" / "companion.yaml").read_text(encoding="utf-8")
    cfg_text = cfg_text.replace('quiet_start: "01:00"', f'quiet_start: "{quiet_start}"')
    cfg_text = cfg_text.replace('quiet_end: "08:00"', f'quiet_end: "{quiet_end}"')
    cfg_path = tmp_path / "companion.yaml"
    cfg_path.write_text(cfg_text, encoding="utf-8")

    fep_path = tmp_path / "rules_fep.json"
    fep_path.write_text('{"clear_rules": [], "unclear_rules": []}\n', encoding="utf-8")

    return CompanionRuntime(
        flags=flags,
        config_path=cfg_path,
        stance_path=REPO_ROOT / "config" / "core_stance.yaml",
        fep_rules_path=fep_path,
        telemetry_log_path=tmp_path / "telemetry.jsonl",
    )


def test_default_flags_are_all_off() -> None:
    flags = flags_from_env({})
    assert not flags.any_enabled()
    rt = CompanionRuntime(flags=flags)
    assert not rt.core_stance_active
    assert not rt.heartbeat_guard_active
    assert not rt.cooldown_gate_active
    assert not rt.rhythm_active
    assert not rt.anti_sycophancy_active
    assert rt.core_stance_prompt_block() is None


def test_cross_midnight_quiet_hours(tmp_path: Path) -> None:
    rt = _make_runtime(
        tmp_path,
        flags=CompanionFlags(heartbeat_guard=True),
        quiet_start="23:00",
        quiet_end="07:00",
    )
    assert rt.is_quiet_hours(datetime(2026, 12, 15, 23, 30, tzinfo=TPE))
    assert rt.is_quiet_hours(datetime(2026, 12, 16, 4, 0, tzinfo=TPE))
    assert not rt.is_quiet_hours(datetime(2026, 12, 16, 7, 1, tzinfo=TPE))

    bg = rt.check_llm_budget(
        lane="background",
        now=datetime(2026, 12, 15, 23, 30, tzinfo=TPE),
        is_proactive_or_background=True,
    )
    assert not bg.allowed
    assert bg.reason == "quiet_hours"

    # Realtime user chat is allowed during quiet hours
    chat = rt.check_llm_budget(
        lane="realtime",
        now=datetime(2026, 12, 15, 23, 30, tzinfo=TPE),
        is_proactive_or_background=False,
    )
    assert chat.allowed


def test_80_20_budget_isolation_and_filter_rewrite_counts_toward_realtime(tmp_path: Path) -> None:
    rt = _make_runtime(
        tmp_path,
        flags=CompanionFlags(heartbeat_guard=True, anti_sycophancy=True),
    )
    now = datetime(2026, 12, 15, 14, 0, tzinfo=TPE)

    # Exhaust 20% background lane (6 of 30)
    for _ in range(6):
        res = rt.check_llm_budget(lane="background", now=now, is_proactive_or_background=True)
        assert res.allowed
    blocked = rt.check_llm_budget(lane="background", now=now, is_proactive_or_background=True)
    assert not blocked.allowed
    assert blocked.reason == "background_call_limit_exceeded"

    # Realtime lane (80% = 24) still works, and a sycophancy rewrite consumes realtime quota
    primary = rt.check_llm_budget(lane="realtime", now=now, is_proactive_or_background=False)
    assert primary.allowed
    assert primary.realtime_used == 1

    check = rt.inspect_reply("我完全理解您的感受，如果您還有任何需要，隨時告訴我！")
    assert check.flagged
    assert check.should_rewrite
    assert len(check.matched_patterns) >= 2

    rewrite = rt.check_llm_budget(lane="realtime", now=now, is_proactive_or_background=False)
    assert rewrite.allowed
    assert rewrite.realtime_used == 2


def test_cooldown_state_change_unlock_user_initiated_unlock_and_topic_expiry(
    tmp_path: Path,
) -> None:
    rt = _make_runtime(tmp_path, flags=CompanionFlags(cooldown_gate=True))
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=TPE)

    # Speak -> ignored in focused_work
    rt.record_proactive_opening(
        event_id="ev1",
        trigger_source="initiative",
        now=t0,
        topic_created_at=t0 - timedelta(minutes=5),
        user_system_state="focused_work",
    )
    assert rt.flush_ignored_if_expired(t0 + timedelta(minutes=16)) == "ignored"

    # Locked while still in focused_work
    d1 = rt.check_proactive_gate(
        now=t0 + timedelta(minutes=20),
        current_user_state="focused_work",
        topic_created_at=t0 + timedelta(minutes=15),
    )
    assert not d1.allowed
    assert d1.reason.startswith("state_locked")

    # State transition to idle_light unlocks immediately
    d2 = rt.check_proactive_gate(
        now=t0 + timedelta(minutes=25),
        current_user_state="idle_light",
        topic_created_at=t0 + timedelta(minutes=20),
    )
    assert d2.allowed

    # Annoyed locks idle_light; user_initiated unlocks it
    rt.record_proactive_opening(
        event_id="ev2",
        trigger_source="initiative",
        now=t0 + timedelta(minutes=30),
        topic_created_at=t0 + timedelta(minutes=25),
        user_system_state="idle_light",
    )
    outcome = rt.record_user_message(
        text="先安靜",
        now=t0 + timedelta(minutes=31),
        user_system_state="idle_light",
    )
    assert outcome == "annoyed"
    d3 = rt.check_proactive_gate(
        now=t0 + timedelta(minutes=35),
        current_user_state="idle_light",
        topic_created_at=t0 + timedelta(minutes=32),
    )
    assert not d3.allowed

    assert (
        rt.record_user_message(
            text="欸我回來了",
            now=t0 + timedelta(minutes=36),
            user_system_state="idle_light",
        )
        == "user_initiated"
    )
    d4 = rt.check_proactive_gate(
        now=t0 + timedelta(minutes=37),
        current_user_state="idle_light",
        topic_created_at=t0 + timedelta(minutes=36),
    )
    assert d4.allowed

    # Topic older than 60 minutes is dropped as topic_expired
    expired = rt.check_proactive_gate(
        now=t0 + timedelta(minutes=100),
        current_user_state="idle_light",
        topic_created_at=t0 + timedelta(minutes=30),
    )
    assert not expired.allowed
    assert expired.reason == "topic_expired"


def test_fep_three_evidence_promotion_and_thirty_day_half_life_demotion(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path, flags=CompanionFlags(fep=True))
    fep = rt.fep_store
    assert fep is not None

    t0 = datetime(2026, 11, 1, 10, 0, tzinfo=TPE)
    fep.add_hypothesis("h1", "owner prefers brief replies during coding", 0.50, t0.isoformat())

    # 1st and 2nd evidences must NOT promote
    assert fep.record_evidence("h1", True, (t0 + timedelta(days=1)).isoformat()) == "updated"
    assert fep.record_evidence("h1", True, (t0 + timedelta(days=2)).isoformat()) == "updated"
    assert fep.clear_rule_ids() == []
    assert fep.unclear_rule_ids() == ["h1"]

    # 3rd consistent evidence (confidence 0.95 >= 0.80, count 3 >= 3) promotes
    t3 = t0 + timedelta(days=3)
    assert fep.record_evidence("h1", True, t3.isoformat()) == "promoted"
    assert fep.clear_rule_ids() == ["h1"]
    assert fep.unclear_rule_ids() == []

    # 30 days later without verification -> half-life decay demotes back to unclear
    demoted = fep.apply_half_life_decay((t3 + timedelta(days=30)).isoformat())
    assert demoted == ["h1"]
    assert fep.clear_rule_ids() == []
    assert fep.unclear_rule_ids() == ["h1"]


def test_core_stance_is_invariant_across_resonance_and_suppresses_affect_coordinator(
    tmp_path: Path,
) -> None:
    rt = _make_runtime(tmp_path, flags=CompanionFlags(core_stance=True, anti_sycophancy=True))
    block_1 = rt.core_stance_prompt_block()
    block_2 = rt.core_stance_prompt_block()
    assert block_1 is not None
    assert block_1 == block_2
    assert "不說客服罐頭句" in block_1


@pytest.mark.asyncio
async def test_affect_coordinator_respects_core_stance_flag_on_and_off(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "siro.db")
    await store.initialize()
    await store.run_transaction(
        lambda connection: connection.execute(
            "INSERT INTO identities(identity_id, core_json, core_version, created_at) "
            "VALUES ('siro', '{}', 1, '2026-12-15T00:00:00+00:00')"
        )
    )
    affect_repo = SQLiteAffectRepository(store)
    rel_repo = SQLiteRelationshipRepository(store)

    t1 = datetime(2026, 12, 15, 14, 0, tzinfo=TPE)
    event = GoalTransitionEvent(
        type="goal.transition.v1",
        event_id=uuid4(),
        occurred_at=t1,
        received_at=t1,
        trace_id=str(uuid4()),
        sequence=1,
        source="test",
        session_id="s1",
        privacy=Privacy.LOCAL_ONLY,
        priority=Priority.INTERACTIVE,
        payload=GoalTransitionPayload(
            goal_id="g1", previous_state="active", state="completed", importance=0.9
        ),
    )

    # Flag ON -> affect repository is NOT written, returns neutral
    coord_on = AffectCoordinator(
        store,
        affect_repo,
        rel_repo,
        core_stance_enabled=lambda: True,
    )
    res_on = await coord_on.ingest(event)
    assert res_on.state.emotion == "neutral"
    assert res_on.state.reason == "core_stance_active"
    assert await affect_repo.state("siro", "s1") is None

    # Flag OFF -> legacy affect system runs normally and persists state
    t2 = datetime(2026, 12, 15, 14, 5, tzinfo=TPE)
    event2 = GoalTransitionEvent(
        type="goal.transition.v1",
        event_id=uuid4(),
        occurred_at=t2,
        received_at=t2,
        trace_id=str(uuid4()),
        sequence=2,
        source="test",
        session_id="s1",
        privacy=Privacy.LOCAL_ONLY,
        priority=Priority.INTERACTIVE,
        payload=GoalTransitionPayload(
            goal_id="g2", previous_state="active", state="completed", importance=0.9
        ),
    )
    coord_off = AffectCoordinator(
        store,
        affect_repo,
        rel_repo,
        core_stance_enabled=lambda: False,
    )
    res_off = await coord_off.ingest(event2)
    assert res_off.state.reason != "core_stance_active"
    persisted = await affect_repo.state("siro", "s1")
    assert persisted is not None


@pytest.mark.asyncio
async def test_agenda_integration_with_flags_off_vs_on_and_telemetry_cli(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 19, 30, tzinfo=TPE)
    spoken: list[str] = []

    async def fake_say(_prompt: str, fallback: str | None) -> str | None:
        line = fallback or "hello"
        spoken.append(line)
        return line

    # Flags OFF: legacy agenda works untouched
    data_off = tmp_path / "agenda_off"
    data_off.mkdir()
    st = load(data_off)
    add_new(st, [new_item("i1", "reminder", {"text": "喝水"}, 10, now, "test", now)])
    save(data_off, st)

    agenda_off = Agenda(
        data_off,
        say=fake_say,
        companion=CompanionRuntime(flags=CompanionFlags()),
    )
    r_off = await agenda_off.tick(now)
    assert r_off["spoke"] is not None

    # Flags ON: cooldown + telemetry write jsonl and Rust CLI summarizes it
    data_on = tmp_path / "agenda_on"
    data_on.mkdir()
    st2 = load(data_on)
    add_new(st2, [new_item("i2", "reminder", {"text": "伸個懶腰"}, 10, now, "test", now)])
    save(data_on, st2)

    rt_on = _make_runtime(
        tmp_path,
        flags=CompanionFlags(
            heartbeat_guard=True,
            cooldown_gate=True,
            rhythm=True,
            telemetry=True,
        ),
    )
    agenda_on = Agenda(
        data_on,
        say=fake_say,
        companion=rt_on,
        user_state_provider=lambda _t: "idle_light",
    )
    r_on = await agenda_on.tick(now)
    assert r_on["spoke"] is not None

    await agenda_on.owner_said("好喔謝謝你提醒", now=now + timedelta(minutes=2))
    assert rt_on.telemetry_log_path.exists()
    lines = rt_on.telemetry_log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["user_outcome"] == "welcome"
    assert row["user_system_state"] == "idle_light"

    # Run Rust CLI binary siro-telemetry-report
    bin_path = REPO_ROOT / "rust" / "siro-companion" / "target" / "debug" / "siro-telemetry-report"
    proc = subprocess.run(
        [
            str(bin_path),
            "--path",
            str(rt_on.telemetry_log_path),
            "--config",
            str(rt_on.config_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "僅供參考" in proc.stdout
    assert "idle_light" in proc.stdout


def test_missing_native_module_logs_error_and_falls_back_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _fail_load(*, warn_if_missing: bool = False) -> Any:
        if warn_if_missing:
            logging.getLogger("siro.companion.bridge").error(
                "SIRO 2.1 Rust extension 'siro_companion' is not installed"
            )
        return None

    monkeypatch.setattr("siro.companion.runtime.load_native", _fail_load)
    with caplog.at_level(logging.ERROR, logger="siro.companion.bridge"):
        rt = _make_runtime(
            tmp_path,
            flags=CompanionFlags(core_stance=True, heartbeat_guard=True, cooldown_gate=True),
        )
    assert any("siro_companion" in rec.message for rec in caplog.records)
    assert not rt.core_stance_active
    assert not rt.heartbeat_guard_active
    assert not rt.cooldown_gate_active
    assert rt.check_llm_budget(lane="realtime", now=datetime.now(TPE)).allowed
