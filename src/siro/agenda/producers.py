# ruff: noqa: RUF001
"""Pure producers: what she knows -> agenda items. None of them touches a file or the model."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from siro.agenda.store import new_item

MORNING = time(6, 0)
GROWTH_LOOKBACK_DAYS = 2
MISSED_REMINDER_WITHIN = timedelta(hours=24)
PRIORITY = {"growth": 90, "reminder": 70, "goal_task": 60, "self_note": 40, "own_goal": 20}
FRICTION_LABEL = {
    "correction": "被主人糾正",
    "repeat": "同一件事要主人說兩次",
    "cannot": "對主人說做不到",
    "hands_fail": "操作電腦失敗",
    "tool_decision_fail": "選錯工具",
    "owner_rejected_evolution": "主人不喜歡我自己做的改動",
}
TASK_LIMIT = 60


def next_morning(day: str, zone: str) -> datetime:
    """06:00 local on the day after ``day`` (``YYYY-MM-DD``)."""
    date = datetime.fromisoformat(day).date() + timedelta(days=1)
    return datetime.combine(date, MORNING, tzinfo=ZoneInfo(zone))


def growth_ref(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "date": row.get("date"),
        "kind": row.get("kind"),
        "adopted": bool(row.get("adopted")),
        "snapshot_before": row.get("snapshot_before"),
    }


def growth_items(rows: Iterable[dict[str, Any]], now: datetime, zone: str) -> list[dict[str, Any]]:
    """One item per new growth record, due the next morning."""
    oldest = (now.astimezone(ZoneInfo(zone)) - timedelta(days=GROWTH_LOOKBACK_DAYS)).date()
    items = []
    for row in rows:
        kind, day = row.get("kind"), str(row.get("date") or "")
        if kind not in {"evolve", "canary"} or len(day) != 10:
            continue
        try:
            if datetime.fromisoformat(day).date() < oldest:
                continue
        except ValueError:
            continue
        mutations = [str(m)[:80] for m in (row.get("mutations") or [])][:3]
        before, after = row.get("baseline"), row.get("result")
        if kind == "canary":
            if not row.get("rollback"):
                continue  # an adopted change that held up is not news
            outcome = "之前採用的改動後來考試變差，我已經退回去了"
        elif row.get("adopted"):
            outcome = "採用了新的改動，考試成績比之前好"
        elif mutations:
            outcome = "試了改動但沒有變好，已經退回原樣"
        else:
            continue
        facts: dict[str, Any] = {"結果": outcome}
        if mutations:
            facts["改動"] = mutations
        if isinstance(before, int | float) and isinstance(after, int | float):
            facts["考試分數"] = f"{before:g} → {after:g}"
        ref = growth_ref(row)
        key = f"growth:{day}:{kind}:{ref['snapshot_before'] or row.get('for_date') or ''}"
        items.append(
            new_item(
                key,
                "growth",
                facts,
                PRIORITY["growth"],
                next_morning(day, zone),
                "evolve/growth.jsonl",
                now,
                ref,
            )
        )
    return items


def own_goal_item(
    gaps_report: dict[str, Any] | None, now: datetime, zone: str
) -> dict[str, Any] | None:
    """The one thing she wants to practise today: weakest exam task, else the worst friction."""
    if not gaps_report:
        return None
    failing = [str(n) for n in gaps_report.get("failing_exam_tasks") or [] if n]
    if failing:
        facts: dict[str, Any] = {
            "她想練習的事": f"電腦操作考題「{failing[0][:TASK_LIMIT]}」常常做不好"
        }
    else:
        friction = gaps_report.get("friction") or {}
        counts = {k: int(v.get("count", 0)) for k, v in friction.items() if isinstance(v, dict)}
        if not counts:
            return None
        worst = max(counts, key=lambda k: counts[k])
        facts = {"她想練習的事": f"最近{FRICTION_LABEL.get(worst, worst)}有 {counts[worst]} 次"}
    today = now.astimezone(ZoneInfo(zone)).date().isoformat()
    return new_item(
        f"own_goal:{today}", "own_goal", facts, PRIORITY["own_goal"], now, "evolve/gaps", now
    )


def reminder_items(reminders: Iterable[Any], now: datetime) -> list[dict[str, Any]]:
    """Reminders she could not deliver (status ``missed``) in the last day."""
    items = []
    for reminder in reminders:
        if getattr(reminder, "status", "") != "missed":
            continue
        if now - reminder.due > MISSED_REMINDER_WITHIN:
            continue
        items.append(
            new_item(
                f"reminder:{reminder.reminder_id}",
                "reminder",
                {"錯過的提醒": str(reminder.text)[:80]},
                PRIORITY["reminder"],
                now,
                "reminders.json",
                now,
            )
        )
    return items


def goal_items(goals: Iterable[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Owner goal tasks whose deadline has passed without finishing."""
    items = []
    done = {"completed", "cancelled", "failed"}
    for goal in goals:
        deadline, state = goal.get("deadline"), str(goal.get("state"))
        if not isinstance(deadline, str) or state in done:
            continue
        try:
            late = datetime.fromisoformat(deadline) < now
        except ValueError:
            continue
        if late:
            label = str((goal.get("task") or {}).get("title") or goal.get("next_step") or "任務")
            items.append(
                new_item(
                    f"goal_task:{goal.get('goal_id')}",
                    "goal_task",
                    {"超過期限的任務": label[:80]},
                    PRIORITY["goal_task"],
                    now,
                    "goal_tasks",
                    now,
                )
            )
    return items


def note_items(notes: Iterable[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Her own research notes she has not told the owner about yet."""
    return [
        new_item(
            f"note:{note['run_id']}",
            "self_note",
            {"她自己查了": str(note.get("topic", ""))[:60]},
            PRIORITY["self_note"],
            now,
            "self_notes",
            now,
            {"run_id": str(note["run_id"])},
        )
        for note in notes
        if note.get("run_id")
    ]
