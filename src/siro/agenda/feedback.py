# ruff: noqa: RUF001
"""The owner's reaction to a morning growth report: roll the change back, or note the praise."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from siro.evolve import evolver, gaps
from siro.self_versions.store import SelfVersions

WINDOW = timedelta(minutes=10)
OWNER_FEEDBACK = "owner-feedback.jsonl"  # read by evolve.friction as a friction source
REJECT = re.compile("不要這個|不要這樣|改回來|改回去|換回來|不喜歡|退回|還原|撤銷|復原")
LIKE = re.compile("很好|很棒|讚|不錯|做得好|太棒|好棒|真棒")


def classify(text: str) -> str | None:
    if REJECT.search(text):
        return "reject"
    return "like" if LIKE.search(text) else None


def _write_rows(data: Path, rows: list[dict[str, Any]]) -> None:
    target = evolver.growth_path(data)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    os.replace(temporary, target)


def _mark_rejected(data: Path, ref: dict[str, Any]) -> None:
    rows = evolver.read_growth(data)
    for row in rows:
        if (
            row.get("kind") == "evolve"
            and row.get("date") == ref.get("date")
            and row.get("snapshot_before") == ref.get("snapshot_before")
        ):
            row["adopted"], row["owner_rejected"] = False, True
    _write_rows(data, rows)


def _friction(data: Path, now: datetime, detail: str) -> None:
    target = gaps.evolve_dir(data) / OWNER_FEEDBACK
    target.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "at": now.isoformat(timespec="seconds"),
        "kind": "owner_rejected_evolution",
        "detail": detail[:200],
        "source": "agenda",
    }
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def handle(
    data: Path,
    state: dict[str, Any],
    text: str,
    now: datetime,
    versions: SelfVersions | None = None,
) -> dict[str, Any] | None:
    """React to the owner's words after a growth report. Mutates ``state['report']`` only."""
    report = state.get("report")
    if not report or report.get("responded"):
        return None
    try:
        said = datetime.fromisoformat(str(report["at"]))
    except (KeyError, ValueError):
        return None
    if not timedelta(0) <= now - said <= WINDOW:
        return None
    verdict = classify(text)
    if verdict is None:
        return None
    ref: dict[str, Any] = report.get("ref") or {}
    report["responded"] = verdict
    if verdict == "like":
        evolver._append_growth(
            data,
            {
                "date": now.date().isoformat(),
                "kind": "owner_liked_evolution",
                "for_date": ref.get("date"),
                "snapshot_before": ref.get("snapshot_before"),
            },
        )
        return {"feedback": "liked", "for": ref.get("date")}
    restored = None
    before = ref.get("snapshot_before")
    if ref.get("kind") == "evolve" and ref.get("adopted") and before:
        info = (versions or SelfVersions(data)).restore(str(before), frozenset({"files"}))
        restored = str(info["version"])
        _mark_rejected(data, ref)
    _friction(data, now, "主人不喜歡 SIRO 自己做的改動：" + text.strip())
    return {"feedback": "rejected", "restored": restored, "for": ref.get("date")}
