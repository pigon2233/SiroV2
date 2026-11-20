# ruff: noqa: RUF001
import asyncio
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.evolve import exam, friction, gaps
from siro.evolve.http import build_router
from siro.services.hands.client import HandsError

NOON = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
SINCE, UNTIL = NOON - timedelta(hours=12), NOON + timedelta(hours=12)


def _db(path: Path, owner: list[tuple[datetime, str]], replies: list[tuple[datetime, str]]) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE events (event_id TEXT PRIMARY KEY, type TEXT, envelope_json TEXT,"
        " received_at TEXT, trace_id TEXT)"
    )
    connection.execute("CREATE TABLE turns (turn_id TEXT PRIMARY KEY, ended_at TEXT)")
    connection.execute(
        "CREATE TABLE messages (message_id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT,"
        " role TEXT, text TEXT, sequence INTEGER)"
    )
    for index, (when, text) in enumerate(owner):
        envelope = json.dumps({"payload": {"text": text}})
        connection.execute(
            "INSERT INTO events VALUES (?, 'conversation.user_text.v1', ?, ?, 't')",
            (f"e{index}", envelope, when.isoformat()),
        )
    for index, (when, text) in enumerate(replies):
        connection.execute("INSERT INTO turns VALUES (?, ?)", (f"t{index}", when.isoformat()))
        connection.execute(
            "INSERT INTO messages (turn_id, role, text, sequence) VALUES (?, 'assistant', ?, 1)",
            (f"t{index}", text),
        )
    connection.commit()
    connection.close()


def test_friction_collects_every_kind_and_redacts(tmp_path: Path) -> None:
    key = "sk-" + "a1b2c3d4e5f6g7h8"
    _db(
        tmp_path / "siro.db",
        [
            (NOON, "今天天氣如何"),
            (NOON + timedelta(minutes=2), "不是，我是說明天，token=abc123"),
            (NOON + timedelta(minutes=3), "不是，我是說明天，token=abc123"),
            (NOON + timedelta(hours=2), "不是，我是說明天，token=abc123"),
            (NOON + timedelta(hours=30), "你沒有聽懂"),
        ],
        [(NOON, "這個我沒辦法直接做到"), (NOON, "好的，已經完成")],
    )
    row = lambda at, **extra: json.dumps({"at": at.isoformat(), **extra}) + "\n"  # noqa: E731
    (tmp_path / "hands-runs.jsonl").write_text(
        row(NOON, status="done", goal="a", say="ok")
        + row(NOON, status="stuck", goal=f"開啟 {key}", say="卡住"),
        encoding="utf-8",
    )
    (tmp_path / "tool_decisions.jsonl").write_text(
        row(NOON, choice="web", args_ok=False, text="x")
        + row(NOON, choice="error", text="y")
        + row(NOON, choice="web", args_ok=True, text="z"),
        encoding="utf-8",
    )
    events = friction.collect(tmp_path, tmp_path / "siro.db", SINCE, UNTIL)
    kinds = [e["kind"] for e in events]
    assert kinds.count("correction") == 3  # the next-day one is outside the window
    assert kinds.count("repeat") == 1  # only the 3-minute follow-up; the 2h one is too late
    assert kinds.count("cannot") == 1
    assert kinds.count("hands_fail") == 1
    assert kinds.count("tool_decision_fail") == 2
    assert all(len(e["detail"]) <= 200 for e in events)
    text = json.dumps(events, ensure_ascii=False)
    assert key not in text and "abc123" not in text


def test_friction_survives_missing_sources(tmp_path: Path) -> None:
    assert friction.collect(tmp_path, tmp_path / "none.db", SINCE, UNTIL) == []


def test_gaps_report_counts_examples_and_trend(tmp_path: Path) -> None:
    folder = gaps.evolve_dir(tmp_path)
    folder.mkdir()
    events = [{"at": "x", "kind": "cannot", "detail": f"d{i}", "source": "s"} for i in range(8)]
    (folder / "friction-2026-11-19.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
    )
    runs = [
        {"date": "2026-11-17", "score": 1.0, "tasks": []},
        {"date": "2026-11-18", "score": 0.333, "tasks": []},
        {"date": "2026-11-19", "score": 0.667, "tasks": [{"name": "a", "passed": False}]},
    ]
    (folder / "exam-history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8"
    )
    report = gaps.write(tmp_path, "2026-11-19")
    assert report["friction"]["cannot"]["count"] == 8
    assert len(report["friction"]["cannot"]["examples"]) == 5
    assert [t["score"] for t in report["score_trend"]] == [1.0, 0.333, 0.667]
    assert report["failing_exam_tasks"] == ["a"]
    assert gaps.latest(tmp_path) == report


class FakeHands:
    """A tiny desktop: windows, optional unsaved-changes dialog on alt+f4."""

    def __init__(self, idle: float = 0.0) -> None:
        self.windows: list[dict[str, Any]] = [
            {"hwnd": 1, "title": "*siro-test.txt - Notepad", "process": "notepad.exe"}
        ]
        self.text = {1: "owner text"}
        self.idle = idle
        self.focused = 0
        self.dialog_for: int | None = None
        self.log: list[tuple[str, dict[str, Any]]] = []

    def open(self, hwnd: int, title: str, process: str, text: str = "") -> None:
        self.windows.append({"hwnd": hwnd, "title": title, "process": process})
        self.text[hwnd] = text

    async def request(self, op: str, **fields: Any) -> dict[str, Any]:
        self.log.append((op, fields))
        if op == "windows":
            return {"windows": [dict(w) for w in self.windows]}
        if op == "idle":
            return {"idle_seconds": self.idle}
        if op == "focus":
            self.focused = fields["hwnd"]
            return {"foreground": True}
        if op == "tree":
            hwnd = fields.get("hwnd", self.focused or 1)
            elements = [{"id": 0, "role": "document", "name": "", "value": self.text.get(hwnd)}]
            if self.dialog_for == hwnd:
                elements.append(
                    {"id": 1, "role": "button", "name": "保存しない(N)", "actions": ["invoke"]}
                )
            return {"hwnd": hwnd, "elements": elements}
        if op == "key":
            assert fields["keys"] == "alt+f4"
            if self.focused == 1:
                raise AssertionError("must never close the owner's window")
            if self.text.get(self.focused) and self.dialog_for is None:
                self.dialog_for = self.focused  # unsaved text -> asks first
            else:
                self.windows = [w for w in self.windows if w["hwnd"] != self.focused]
            return {"done": "key"}
        if op == "invoke":
            self.windows = [w for w in self.windows if w["hwnd"] != self.dialog_for]
            self.dialog_for = None
            return {"done": "invoke"}
        raise HandsError(f"unexpected {op}")


def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_: float) -> None:
        return None

    monkeypatch.setattr("siro.evolve.exam.asyncio.sleep", instant)
    monkeypatch.setattr("siro.services.hands.agent.asyncio.sleep", instant)


def test_exam_scores_by_checks_not_by_model_claims_and_closes_only_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_wait(monkeypatch)
    fake = FakeHands()

    def act(goal: str) -> None:
        # The model "does" the notepad task; it lies about the other two.
        if "記事本" in goal:
            token = goal.split("SIRO 體檢 ")[1][:4]
            fake.open(2, "無標題 - Notepad", "notepad.exe", f"SIRO 體檢 {token}")
        elif "C 槽" in goal:
            fake.open(3, "本機 - File Explorer", "explorer.exe")

    async def decide(system: str, user: str, schema: Any, limit: int) -> str:
        goal = user.split("\n", 1)[0]
        if "第1步" in user:
            return json.dumps({"thought": "x", "action": "done", "say": "完成了"})
        act(goal)
        return json.dumps({"thought": "x", "action": "wait"})

    report = asyncio.run(exam.run_exam(fake, decide, tmp_path, today="2026-11-19"))
    by_name = {t["name"]: t for t in report["tasks"]}
    assert by_name["notepad_type"]["passed"] is True
    assert by_name["explorer_c"]["passed"] is False  # title lacks "C:" even though it said done
    assert by_name["browser_url"]["passed"] is False
    assert all(t["status"] == "done" for t in report["tasks"])
    assert report["score"] == pytest.approx(0.333, abs=0.001)
    assert [w["hwnd"] for w in fake.windows] == [1]  # exam windows gone, owner's untouched
    assert fake.text[1] == "owner text"
    assert gaps.exam_history(tmp_path)[-1]["date"] == "2026-11-19"


def test_gate_needs_idle_hour_and_once_per_day(tmp_path: Path) -> None:
    env = {"SIRO_EXAM_IDLE_MIN": "20", "SIRO_EXAM_HOURS": "2-6"}
    night = datetime(2026, 11, 20, 3, 0)
    day = datetime(2026, 11, 20, 14, 0)

    def gate(idle: float, now: datetime) -> bool:
        return asyncio.run(exam.gate_open(FakeHands(idle), tmp_path, now, env))

    assert gate(25 * 60, night) is True
    assert gate(5 * 60, night) is False  # owner is around
    assert gate(25 * 60, day) is False  # outside the night window
    gaps.evolve_dir(tmp_path).mkdir()
    (gaps.evolve_dir(tmp_path) / "exam-history.jsonl").write_text(
        json.dumps({"date": "2026-11-20", "score": 1.0}) + "\n", encoding="utf-8"
    )
    assert gate(25 * 60, night) is False  # already ran today
    assert exam.in_hours(datetime(2026, 11, 20, 23, 0), "22-6") is True


def test_routes_are_loopback_only_and_serve_data(tmp_path: Path) -> None:
    gaps.write(tmp_path, "2026-11-19")
    app = FastAPI()
    app.include_router(build_router(tmp_path, None, tmp_path / "none.exe", threading.Lock()))
    client = TestClient(app)
    assert client.get("/v1/evolve/gaps").json()["gaps"]["date"] == "2026-11-19"
    assert client.get("/v1/evolve/exam").json() == {"exams": []}
    assert client.post("/v1/evolve/exam/run").status_code == 503  # no model / hands binary
    outsider = TestClient(app, client=("10.0.0.5", 5000))
    assert outsider.get("/v1/evolve/gaps").status_code == 403
