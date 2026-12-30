"""agenda.json: the items, when she last spoke, and the growth report awaiting feedback."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

FILE = "agenda.json"
KEEP_ITEMS = 200
KEEP_SPOKEN = 50


def path(data: Path) -> Path:
    return data / FILE


def load(data: Path) -> dict[str, Any]:
    try:
        value = json.loads(path(data).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    items = value.get("items")
    spoken = value.get("spoken")
    return {
        "items": [i for i in items if isinstance(i, dict)] if isinstance(items, list) else [],
        "spoken": [s for s in spoken if isinstance(s, str)] if isinstance(spoken, list) else [],
        "report": value.get("report") if isinstance(value.get("report"), dict) else None,
    }


def save(data: Path, state: dict[str, Any]) -> None:
    state = {
        "items": state["items"][-KEEP_ITEMS:],
        "spoken": state["spoken"][-KEEP_SPOKEN:],
        "report": state.get("report"),
    }
    target = path(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, target)
    from siro.eventlog import emit

    emit(
        "agenda.saved.v1",
        "agenda.store",
        {
            "items": len(state["items"]),
            "spoken": len(state["spoken"]),
            "pending": sum(1 for item in state["items"] if item.get("status") == "pending"),
        },
    )


def new_item(
    item_id: str,
    kind: str,
    text_facts: dict[str, Any],
    priority: int,
    due_at: datetime,
    source: str,
    now: datetime,
    ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": item_id,
        "kind": kind,
        "text_facts": text_facts,
        "priority": priority,
        "due_at": due_at.isoformat(timespec="seconds"),
        "source": source,
        "status": "pending",
        "created_at": now.isoformat(timespec="seconds"),
    }
    if ref:
        item["ref"] = ref
    return item


def add_new(state: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append items whose id is not already known (said and dropped ones count as known)."""
    known = {i["id"] for i in state["items"]}
    fresh = []
    for item in items:
        if item["id"] not in known:
            known.add(item["id"])
            fresh.append(item)
    state["items"].extend(fresh)
    return fresh
