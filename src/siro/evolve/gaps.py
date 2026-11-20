"""Daily capability-gap report: friction counts + examples + exam score and trend."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

EXAMPLES = 5
TREND_DAYS = 7


def evolve_dir(data_dir: Path) -> Path:
    return data_dir / "evolve"


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def exam_history(data_dir: Path) -> list[dict[str, Any]]:
    return read_jsonl(evolve_dir(data_dir) / "exam-history.jsonl")


def build(data_dir: Path, day: str) -> dict[str, Any]:
    events = read_jsonl(evolve_dir(data_dir) / f"friction-{day}.jsonl")
    kinds: dict[str, dict[str, Any]] = {}
    for event in events:
        entry = kinds.setdefault(str(event.get("kind")), {"count": 0, "examples": []})
        entry["count"] += 1
        if len(entry["examples"]) < EXAMPLES:
            entry["examples"].append({"at": event.get("at"), "detail": event.get("detail")})
    history = [r for r in exam_history(data_dir) if not r.get("candidate")]
    latest_run = history[-1] if history else None
    start = date.fromisoformat(day) - timedelta(days=TREND_DAYS - 1)
    trend: dict[str, float] = {}
    for run in history:  # the last run of a day wins
        run_day = str(run.get("date", ""))
        if start.isoformat() <= run_day <= day:
            trend[run_day] = float(run.get("score", 0.0))
    failing = [t.get("name") for t in (latest_run or {}).get("tasks", []) if not t.get("passed")]
    return {
        "date": day,
        "friction_total": len(events),
        "friction": kinds,
        "latest_exam": latest_run,
        "score_trend": [{"date": d, "score": s} for d, s in sorted(trend.items())],
        "failing_exam_tasks": failing,
    }


def write(data_dir: Path, day: str) -> dict[str, Any]:
    report = build(data_dir, day)
    target = evolve_dir(data_dir) / f"gaps-{day}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def latest(data_dir: Path) -> dict[str, Any] | None:
    files = sorted(evolve_dir(data_dir).glob("gaps-*.json"))
    if not files:
        return None
    try:
        value = json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None
