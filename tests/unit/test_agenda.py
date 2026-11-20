# ruff: noqa: RUF001
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.agenda import core, feedback, producers, store
from siro.agenda.http import build_router
from siro.evolve import evolver, friction
from siro.self_versions.store import SelfVersions

ZONE = "Asia/Taipei"
# 2026-11-20 08:00 Taipei: after the 06:00 due time and outside quiet hours.
NOW = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)


def _evolve_row(**extra: Any) -> dict[str, Any]:
    row = {
        "date": "2026-11-19",
        "kind": "evolve",
        "baseline": 0.67,
        "result": 1.0,
        "adopted": True,
        "mutations": ["新增規則：先看視窗標題"],
        "snapshot_before": "v0001",
    }
    return row | extra


def _write_growth(data: Path, *rows: dict[str, Any]) -> None:
    target = evolver.growth_path(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")


# ---- producers -----------------------------------------------------------------------------
def test_growth_item_due_next_morning() -> None:
    items = producers.growth_items([_evolve_row()], NOW, ZONE)
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "growth" and item["priority"] == 90 and item["status"] == "pending"
    due = datetime.fromisoformat(item["due_at"])
    assert due.astimezone(producers.ZoneInfo(ZONE)).strftime("%Y-%m-%d %H:%M") == "2026-11-20 06:00"
    facts = item["text_facts"]
    assert "採用" in facts["結果"] and facts["改動"] == ["新增規則：先看視窗標題"]
    assert facts["考試分數"] == "0.67 → 1"


def test_growth_items_skip_noise_and_report_rollbacks() -> None:
    rows = [
        _evolve_row(adopted=False, mutations=[]),  # nothing tried
        {"date": "2026-11-19", "kind": "canary", "rollback": False, "mutations": ["x"]},
        {"date": "2026-11-19", "kind": "canary", "rollback": True, "mutations": ["x"]},
        _evolve_row(date="2026-11-01"),  # too old
        _evolve_row(date="2026-11-19", adopted=False, snapshot_before="v0009"),
    ]
    items = producers.growth_items(rows, NOW, ZONE)
    outcomes = [i["text_facts"]["結果"] for i in items]
    assert len(items) == 2
    assert any("退回去" in o for o in outcomes) and any("沒有變好" in o for o in outcomes)


def test_own_goal_picks_weakest_exam_task_then_friction() -> None:
    item = producers.own_goal_item(
        {"failing_exam_tasks": ["記事本存檔"], "friction": {}}, NOW, ZONE
    )
    assert item is not None and "記事本存檔" in item["text_facts"]["她想練習的事"]
    assert item["priority"] == 20 and item["id"] == "own_goal:2026-11-20"
    friction_only = {
        "failing_exam_tasks": [],
        "friction": {"correction": {"count": 2}, "hands_fail": {"count": 5}},
    }
    second = producers.own_goal_item(friction_only, NOW, ZONE)
    assert second is not None and "操作電腦失敗" in second["text_facts"]["她想練習的事"]
    assert producers.own_goal_item(None, NOW, ZONE) is None
    assert producers.own_goal_item({"failing_exam_tasks": [], "friction": {}}, NOW, ZONE) is None


def test_reminder_goal_and_note_producers() -> None:
    def rem(rid: str, status: str, age: timedelta) -> Any:
        return SimpleNamespace(reminder_id=rid, text="吃藥", status=status, due=NOW - age)

    reminders = [
        rem("a", "missed", timedelta(hours=2)),
        rem("b", "fired", timedelta(hours=2)),
        rem("c", "missed", timedelta(days=3)),
    ]
    assert [i["id"] for i in producers.reminder_items(reminders, NOW)] == ["reminder:a"]
    goals = [
        {"goal_id": "g1", "state": "running", "deadline": (NOW - timedelta(hours=1)).isoformat()},
        {"goal_id": "g2", "state": "completed", "deadline": (NOW - timedelta(hours=1)).isoformat()},
        {"goal_id": "g3", "state": "running", "deadline": (NOW + timedelta(hours=1)).isoformat()},
    ]
    assert [i["id"] for i in producers.goal_items(goals, NOW)] == ["goal_task:g1"]
    notes = producers.note_items([{"run_id": "r1", "topic": "貓咪"}, {"topic": "沒有 id"}], NOW)
    assert [i["id"] for i in notes] == ["note:r1"] and notes[0]["ref"] == {"run_id": "r1"}


# ---- speaker -------------------------------------------------------------------------------
def test_pick_prefers_priority_and_waits_for_due() -> None:
    low = store.new_item("l", "own_goal", {}, 20, NOW - timedelta(hours=3), "t", NOW)
    high = store.new_item("h", "growth", {}, 90, NOW - timedelta(hours=1), "t", NOW)
    future = store.new_item("f", "growth", {}, 99, NOW + timedelta(hours=1), "t", NOW)
    assert core.pick([low, high, future], NOW) == high
    assert core.pick([future], NOW) is None


def test_gate_quiet_hours_limit_cooldown_busy() -> None:
    settings = core.settings_from_env({})
    assert core.gate(settings, NOW, [], busy=False).should_speak
    late = datetime(2026, 11, 20, 16, 0, tzinfo=UTC)  # 00:00 Taipei
    assert core.gate(settings, late, [], busy=False).reason == "quiet_hours"
    assert core.gate(settings, NOW, [], busy=True).reason == "user_busy"
    recent = [(NOW - timedelta(minutes=5)).isoformat()]
    assert core.gate(settings, NOW, recent, busy=False).reason == "cooldown"
    many = [
        (NOW - timedelta(minutes=30 + i)).isoformat() for i in range(settings.daily_social_limit)
    ]
    assert core.gate(settings, NOW, many, busy=False).reason == "daily_limit"


def test_clean_line_and_prompt() -> None:
    assert core.clean_line("「早安～昨晚我練習了一下！你喜歡嗎？還有第三句。」") == (
        "早安～昨晚我練習了一下！"
    )
    assert core.clean_line("（微笑）好喔 😊") == "好喔"
    assert core.clean_line("字" * 200) is None
    assert core.clean_line(None) is None
    item = store.new_item("g", "growth", {"結果": "好", "改動": ["a", "b"]}, 90, NOW, "t", NOW)
    prompt = core.build_prompt(item)
    assert "改動：a；b" in prompt and "不要編造" in prompt and "改回來" in prompt


def _agenda(data: Path, said: list[str], **extra: Any) -> core.Agenda:
    async def say(prompt: str, fallback: str | None) -> str | None:
        said.append(prompt)
        return "早安，我昨晚練習了一下。"

    async def present() -> bool:
        return True

    return core.Agenda(data, say=say, present=present, busy=lambda: False, **extra)


def test_tick_speaks_growth_first_once_and_respects_gates(tmp_path: Path) -> None:
    _write_growth(tmp_path, _evolve_row())
    said: list[str] = []
    agenda = _agenda(tmp_path, said)

    early = datetime(2026, 11, 19, 20, 0, tzinfo=UTC)  # 04:00 Taipei: not due, quiet hours
    assert asyncio.run(agenda.tick(early))["reason"] == "nothing_due"

    result = asyncio.run(agenda.tick(NOW))
    assert result["spoke"] == "早安，我昨晚練習了一下。" and result["item"].startswith("growth:")
    assert "改動：新增規則：先看視窗標題" in said[0]
    state = store.load(tmp_path)
    assert state["report"]["ref"]["snapshot_before"] == "v0001"
    assert [i["status"] for i in state["items"] if i["kind"] == "growth"] == ["said"]
    # nothing else due, and a said item is never said again
    assert asyncio.run(agenda.tick(NOW + timedelta(hours=1)))["reason"] == "nothing_due"


def test_tick_holds_when_owner_away_or_busy_but_force_speaks(tmp_path: Path) -> None:
    _write_growth(tmp_path, _evolve_row())
    said: list[str] = []

    async def away() -> bool:
        return False

    agenda = _agenda(tmp_path, said)
    agenda._present = away
    assert asyncio.run(agenda.tick(NOW))["reason"] == "owner_not_around"
    assert not said
    assert asyncio.run(agenda.tick(NOW, force=True))["spoke"]
    busy_agenda = _agenda(tmp_path / "b", [])
    busy_agenda._busy = lambda: True
    (tmp_path / "b").mkdir()
    _write_growth(tmp_path / "b", _evolve_row())
    assert asyncio.run(busy_agenda.tick(NOW))["reason"] == "user_busy"


def test_tick_keeps_item_when_she_could_not_speak(tmp_path: Path) -> None:
    _write_growth(tmp_path, _evolve_row())

    async def silent(prompt: str, fallback: str | None) -> str | None:
        return None

    agenda = core.Agenda(tmp_path, say=silent, busy=lambda: False)
    assert asyncio.run(agenda.tick(NOW))["reason"] == "not_said"
    assert [i["status"] for i in agenda.items()] == ["pending"]


def test_self_note_marked_told_and_stale_items_dropped(tmp_path: Path) -> None:
    told: list[str] = []

    async def notes() -> list[dict[str, Any]]:
        return [{"run_id": "r1", "topic": "貓咪"}]

    said: list[str] = []
    agenda = _agenda(
        tmp_path, said, notes=notes, mark_told=lambda item: told.append(item["ref"]["run_id"])
    )
    assert asyncio.run(agenda.tick(NOW))["item"] == "note:r1"
    assert told == ["r1"]
    old = store.new_item("old", "own_goal", {}, 1, NOW - timedelta(days=5), "t", NOW)
    state = store.load(tmp_path)
    state["items"].append(old)
    store.save(tmp_path, state)
    asyncio.run(agenda.produce(NOW))
    assert next(i for i in agenda.items() if i["id"] == "old")["status"] == "dropped"


def test_preview_does_not_speak_or_change_items(tmp_path: Path) -> None:
    _write_growth(tmp_path, _evolve_row())

    async def ask(prompt: str) -> str:
        return "「早安！昨晚我自己練習了，你喜歡嗎？」"

    agenda = core.Agenda(tmp_path, ask=ask)
    asyncio.run(agenda.produce(NOW))
    preview = asyncio.run(agenda.preview(NOW))
    assert preview["line"] == "早安！昨晚我自己練習了，你喜歡嗎？"
    assert [i["status"] for i in agenda.items()] == ["pending"]


def test_routes(tmp_path: Path) -> None:
    _write_growth(tmp_path, _evolve_row())
    agenda = _agenda(tmp_path, [])
    app = FastAPI()
    app.include_router(build_router(agenda))
    client = TestClient(app)
    assert client.get("/v1/agenda").json() == {"items": []}
    # the forced tick uses the real clock: the growth row from 2026-11-19 may be old by then
    body = client.post("/v1/agenda/tick").json()
    assert "spoke" in body


# ---- owner feedback ------------------------------------------------------------------------
@pytest.fixture
def selfdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, SelfVersions]:
    constitution = tmp_path / "constitution.md"
    constitution.write_text("rules", encoding="utf-8")
    monkeypatch.setenv("SIRO_CONSTITUTION", str(constitution))
    data = tmp_path / "data"
    (data / "genome").mkdir(parents=True)
    (data / "genome" / "hands.json").write_text('{"rules":["old"]}', encoding="utf-8")
    return data, SelfVersions(data)


def _report_state(
    data: Path, version: str, at: datetime, *, adopted: bool = True
) -> dict[str, Any]:
    ref = {"date": "2026-11-19", "kind": "evolve", "adopted": adopted, "snapshot_before": version}
    return {"items": [], "spoken": [], "report": {"item_id": "g", "at": at.isoformat(), "ref": ref}}


def test_reject_restores_files_marks_growth_and_logs_friction(
    selfdata: tuple[Path, SelfVersions],
) -> None:
    data, versions = selfdata
    before = versions.snapshot("before evolve")
    (data / "genome" / "hands.json").write_text('{"rules":["new"]}', encoding="utf-8")
    after = versions.snapshot("evolve adopted")
    assert after.version != before.version
    _write_growth(data, _evolve_row(snapshot_before=before.version))
    state = _report_state(data, before.version, NOW)

    result = feedback.handle(data, state, "不喜歡，改回來", NOW + timedelta(minutes=3), versions)

    assert result is not None and result["feedback"] == "rejected" and result["restored"]
    assert (data / "genome" / "hands.json").read_text(encoding="utf-8") == '{"rules":["old"]}'
    row = evolver.read_growth(data)[0]
    assert row["adopted"] is False and row["owner_rejected"] is True
    events = friction.collect(
        data, data / "none.db", NOW - timedelta(hours=1), NOW + timedelta(hours=1)
    )
    assert [e["kind"] for e in events] == ["owner_rejected_evolution"]
    # answered once only
    assert feedback.handle(data, state, "改回來", NOW + timedelta(minutes=4), versions) is None


def test_feedback_window_and_unrelated_text(selfdata: tuple[Path, SelfVersions]) -> None:
    data, versions = selfdata
    snap = versions.snapshot("x")
    state = _report_state(data, snap.version, NOW)
    assert (
        feedback.handle(data, state, "今天天氣如何", NOW + timedelta(minutes=1), versions) is None
    )
    assert feedback.handle(data, state, "改回來", NOW + timedelta(minutes=11), versions) is None
    assert feedback.handle(data, {"report": None}, "改回來", NOW, versions) is None


def test_like_is_recorded_without_restoring(selfdata: tuple[Path, SelfVersions]) -> None:
    data, versions = selfdata
    snap = versions.snapshot("x")
    state = _report_state(data, snap.version, NOW)
    result = feedback.handle(data, state, "很好，讚", NOW + timedelta(minutes=2), versions)
    assert result is not None and result["feedback"] == "liked"
    assert evolver.read_growth(data)[-1]["kind"] == "owner_liked_evolution"
    assert [s.version for s in versions.list()] == [snap.version]  # nothing was restored


def test_reject_after_unadopted_report_only_logs(selfdata: tuple[Path, SelfVersions]) -> None:
    data, versions = selfdata
    snap = versions.snapshot("x")
    state = _report_state(data, snap.version, NOW, adopted=False)
    result = feedback.handle(data, state, "不要這個", NOW + timedelta(minutes=1), versions)
    assert result is not None and result["restored"] is None
    assert [s.version for s in versions.list()] == [snap.version]


def test_owner_said_persists_response_state(tmp_path: Path) -> None:
    _write_growth(tmp_path, _evolve_row())
    agenda = _agenda(tmp_path, [])
    asyncio.run(agenda.tick(NOW))
    result = asyncio.run(agenda.owner_said("很棒", NOW + timedelta(minutes=1)))
    assert result is not None and result["feedback"] == "liked"
    assert store.load(tmp_path)["report"]["responded"] == "like"
    assert asyncio.run(agenda.owner_said("很棒", NOW + timedelta(minutes=2))) is None
