"""Chat-format training set for the hands decider (stage E8a).

Sources: decisions from runs with a verified success (their actions worked and changed the
screen) plus teacher examples. Output: ``train/dataset-train.jsonl`` and ``dataset-eval.jsonl``,
one ``{"messages": [system, user, assistant]}`` per line.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from siro.evolve import traces
from siro.evolve.teacher import validate_action

TRAIN = "dataset-train.jsonl"
EVAL = "dataset-eval.jsonl"
EVAL_PERCENT = 10


def _bucket(key: str) -> int:
    return int(hashlib.sha256(key.encode()).hexdigest(), 16) % 100


def _compact(response: str) -> str | None:
    try:
        action = validate_action(json.loads(response))
    except ValueError:
        return None
    return None if action is None else json.dumps(action, ensure_ascii=False)


def collect(data: Path) -> list[dict[str, Any]]:
    """Candidate examples with source ``success`` or ``teacher``, teacher answers first so a
    corrected step is preferred over the model's own answer to the same screen."""
    examples: list[dict[str, Any]] = []
    for row in traces.read_jsonl(traces.train_dir(data) / traces.TEACHER):
        if all(row.get(k) for k in ("system", "user", "assistant")):
            examples.append({**row, "source": "teacher"})
    labels = traces.final_labels(data)
    for row in traces.read_all(data, traces.DECISIONS):
        if not labels.get(str(row.get("run_id"))) or not row.get("valid"):
            continue
        if row.get("step_ok") is False or row.get("changed") is False:
            continue
        assistant = _compact(str(row.get("response", "")))
        if assistant is None:
            continue
        examples.append({**row, "assistant": assistant, "source": "success"})
    return examples


def build(data: Path, eval_percent: int = EVAL_PERCENT) -> dict[str, Any]:
    raw = collect(data)
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for row in raw:
        key = hashlib.sha256(f"{row['system']}\x00{row['user']}".encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    train: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for row in unique:
        # a run stays on one side of the split, so eval never sees a neighbour of its training set
        side = held if _bucket(str(row.get("run_id"))) < eval_percent else train
        side.append(row)
    if len(unique) >= 5 and not held:
        held.append(train.pop())
    out = traces.train_dir(data)
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in ((TRAIN, train), (EVAL, held)):
        (out / name).write_text(
            "".join(
                json.dumps(
                    {
                        "messages": [
                            {"role": "system", "content": r["system"]},
                            {"role": "user", "content": r["user"]},
                            {"role": "assistant", "content": r["assistant"]},
                        ]
                    },
                    ensure_ascii=False,
                )
                + "\n"
                for r in rows
            ),
            encoding="utf-8",
        )
    actions: dict[str, int] = {}
    for row in unique:
        name = str(json.loads(row["assistant"]).get("action"))
        actions[name] = actions.get(name, 0) + 1
    return {
        "candidates": len(raw),
        "unique": len(unique),
        "duplicates": len(raw) - len(unique),
        "train": len(train),
        "eval": len(held),
        "by_source": {
            s: sum(1 for r in unique if r["source"] == s) for s in ("success", "teacher")
        },
        "by_action": dict(sorted(actions.items())),
        "files": [str(out / TRAIN), str(out / EVAL)],
    }
