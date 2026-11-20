# ruff: noqa: RUF001
"""Collect friction events: moments where SIRO let the owner down. Read-only on all sources."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from siro.evolve.gaps import read_jsonl

DETAIL_MAX = 200
REPEAT_RATIO = 0.8
REPEAT_WINDOW = timedelta(minutes=10)
CORRECTION = re.compile(
    "不是|不對|錯了|我是說|我說的是|聽不懂|你沒有|為什麼不|不是這樣|違う|そうじゃない"
)
REFUSAL = re.compile("做不到|沒辦法|無法|不能直接|沒有.{0,8}工具|できません")
_SECRET = re.compile(
    r"(?i)\b(?:sk|gsk|ghp|gho|xox[bp]|AIza)[-_A-Za-z0-9]{8,}"
    r"|(?:password|passwd|token|secret|api[_-]?key|密碼|金鑰)\s*[:=：]\s*\S+"
    r"|\b[A-Za-z0-9_\-]{32,}\b"
)


def redact(text: str) -> str:
    return _SECRET.sub("[redacted]", " ".join(text.split()))[:DETAIL_MAX]


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(UTC)  # a naive time is read as local time


def _event(at: datetime, kind: str, detail: str, source: str) -> dict[str, str]:
    return {
        "at": at.astimezone(UTC).isoformat(timespec="seconds"),
        "kind": kind,
        "detail": redact(detail),
        "source": source,
    }


def _conversation(db_path: Path, since: datetime, until: datetime) -> list[dict[str, str]]:
    if not db_path.is_file():
        return []
    try:
        connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        owner_rows = connection.execute(
            "SELECT received_at, json_extract(envelope_json, '$.payload.text') FROM events"
            " WHERE type = 'conversation.user_text.v1' ORDER BY received_at"
        ).fetchall()
        replies = connection.execute(
            "SELECT t.ended_at, m.text FROM messages m JOIN turns t ON t.turn_id = m.turn_id"
            " WHERE m.role = 'assistant' ORDER BY m.message_id"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    events: list[dict[str, str]] = []
    previous: tuple[datetime, str] | None = None
    for received, payload in owner_rows:
        when = _parse(received)
        text = payload.strip() if isinstance(payload, str) else ""
        if when is None or not text:
            continue
        if since <= when < until:
            if CORRECTION.search(text):
                events.append(_event(when, "correction", text, "conversation"))
            if (
                previous is not None
                and when - previous[0] <= REPEAT_WINDOW
                and SequenceMatcher(None, previous[1], text).ratio() >= REPEAT_RATIO
            ):
                events.append(_event(when, "repeat", text, "conversation"))
        previous = (when, text)
    for ended, text in replies:
        when = _parse(ended)
        if when is not None and since <= when < until and REFUSAL.search(str(text)):
            events.append(_event(when, "cannot", str(text), "conversation"))
    return events


def _hands(data_dir: Path, since: datetime, until: datetime) -> list[dict[str, str]]:
    events = []
    for row in read_jsonl(data_dir / "hands-runs.jsonl"):
        when = _parse(row.get("at"))
        if when is None or not since <= when < until or row.get("status") == "done":
            continue
        detail = f"[{row.get('status')}] {row.get('goal', '')} — {row.get('say', '')}"
        events.append(_event(when, "hands_fail", detail, "hands-runs"))
    return events


def _decisions(data_dir: Path, since: datetime, until: datetime) -> list[dict[str, str]]:
    events = []
    for row in read_jsonl(data_dir / "tool_decisions.jsonl"):
        when = _parse(row.get("at"))
        category = str(row.get("category") or row.get("choice") or "")
        if when is None or not since <= when < until:
            continue
        if category in {"error", "invalid"} or row.get("args_ok") is False:
            detail = f"[{category}] {row.get('text', '')} tool={row.get('tool')}"
            events.append(_event(when, "tool_decision_fail", detail, "tool_decisions"))
    return events


def _owner_feedback(data_dir: Path, since: datetime, until: datetime) -> list[dict[str, str]]:
    """The owner's verdicts on SIRO's own changes (written by the agenda's feedback hook)."""
    events = []
    for row in read_jsonl(data_dir / "evolve" / "owner-feedback.jsonl"):
        when = _parse(row.get("at"))
        if when is not None and since <= when < until:
            events.append(_event(when, str(row.get("kind")), str(row.get("detail")), "agenda"))
    return events


def collect(
    data_dir: Path, db_path: Path, since: datetime, until: datetime
) -> list[dict[str, str]]:
    """Friction events with since <= at < until (aware datetimes), oldest first."""
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    found = (
        _conversation(db_path, since, until)
        + _hands(data_dir, since, until)
        + _decisions(data_dir, since, until)
        + _owner_feedback(data_dir, since, until)
    )
    return sorted(found, key=lambda e: e["at"])


def day_window(day: str) -> tuple[datetime, datetime]:
    """Local midnight to the next local midnight for ``YYYY-MM-DD``."""
    start = datetime.fromisoformat(day).astimezone()
    return start, start + timedelta(days=1)


def write_day(data_dir: Path, db_path: Path, day: str) -> list[dict[str, str]]:
    since, until = day_window(day)
    events = collect(data_dir, db_path, since, until)
    target = data_dir / "evolve" / f"friction-{day}.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8"
    )
    return events
