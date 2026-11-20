"""Decision traces for weight learning (stage E8a): every hands decision, and how the run ended.

``HandsAgent`` hands each run to a ``TraceRecorder``. A run's decisions are buffered and written
once the run ends, together with what each action did and the run's label (did it truly succeed).
Files live in ``SIRO_DATA_DIR/train``: ``hands-decisions.jsonl`` and ``hands-labels.jsonl``.

Switch: SIRO_HANDS_TRACE=0 turns recording off. SIRO_HANDS_TRACE_MAX_MB caps each file (default
64); a full file is rotated to ``.1`` (one older copy is kept).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FLAG = "SIRO_HANDS_TRACE"
MAX_MB_ENV = "SIRO_HANDS_TRACE_MAX_MB"
DEFAULT_MAX_MB = 64
TRAIN_DIR = "train"
DECISIONS = "hands-decisions.jsonl"
LABELS = "hands-labels.jsonl"
TEACHER = "hands-teacher.jsonl"
log = logging.getLogger(__name__)


def train_dir(data: Path) -> Path:
    return data / TRAIN_DIR


def enabled(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FLAG, "1") != "0"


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


def chat_verified(status: str, steps: list[Any]) -> bool:
    """A chat run counts as a success only if it said done AND its last action changed the screen."""
    if status != "done" or not steps:
        return False
    last = steps[-1]
    return bool(last.ok) and last.changed is True


class TraceRecorder:
    def __init__(self, data: Path, model: str = "", *, max_bytes: int | None = None) -> None:
        self._dir = train_dir(data)
        self._model = model
        self._max_bytes = max_bytes if max_bytes is not None else _max_bytes()
        self._open: dict[str, list[dict[str, Any]]] = {}

    @classmethod
    def from_env(cls, data: Path, env: Mapping[str, str] | None = None) -> TraceRecorder | None:
        values = os.environ if env is None else env
        if not enabled(values):
            return None
        model = values.get("SIRO_HANDS_MODEL") or values.get("SIRO_OLLAMA_MODEL") or ""
        return cls(data, model)

    # ---- during a run -----------------------------------------------------------------
    def decision(
        self, run_id: str, step: int, system: str, user: str, response: str, *, valid: bool
    ) -> None:
        self._open.setdefault(run_id, []).append(
            {
                "run_id": run_id,
                "step": step,
                "system": system,
                "user": user,
                "response": response,
                "model": self._model,
                "valid": valid,
                "step_ok": None,
                "changed": None,
            }
        )

    def outcome(self, run_id: str, step: int, ok: bool, changed: bool | None) -> None:
        for row in reversed(self._open.get(run_id, [])):
            if row["step"] == step:
                row["step_ok"], row["changed"] = ok, changed
                return

    def end(self, run_id: str, status: str, verified: bool) -> None:
        """Flush the run's decisions and write its first (chat-level) label."""
        rows = self._open.pop(run_id, [])
        at = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            self._append(DECISIONS, [{**row, "at": at} for row in rows])
        except OSError:
            log.warning("could not write hands decisions")
        self.label(run_id, verified, "chat", status=status)

    def label(self, run_id: str, verified_success: bool, source: str, **extra: Any) -> None:
        """``source`` is ``chat`` (heuristic) or ``exam`` (programmatic check, authoritative)."""
        row = {
            "run_id": run_id,
            "verified_success": bool(verified_success),
            "source": source,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            **extra,
        }
        try:
            self._append(LABELS, [row])
        except OSError:
            log.warning("could not write hands label")

    # ---- files ------------------------------------------------------------------------
    def _append(self, name: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        target = self._dir / name
        if target.is_file() and target.stat().st_size >= self._max_bytes:
            target.replace(target.with_name(name + ".1"))
        with target.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def _max_bytes() -> int:
    try:
        return int(float(os.environ.get(MAX_MB_ENV, DEFAULT_MAX_MB)) * 1024 * 1024)
    except ValueError:
        return DEFAULT_MAX_MB * 1024 * 1024


def read_all(data: Path, name: str) -> list[dict[str, Any]]:
    """The rotated copy first, then the live file (oldest to newest)."""
    base = train_dir(data) / name
    return read_jsonl(base.with_name(name + ".1")) + read_jsonl(base)


def final_labels(data: Path) -> dict[str, bool]:
    """run_id -> verified success. An exam label beats a chat label; the latest of a kind wins."""
    labels: dict[str, tuple[int, bool]] = {}
    for row in read_all(data, LABELS):
        rank = 1 if row.get("source") == "exam" else 0
        run_id = str(row.get("run_id"))
        if run_id not in labels or rank >= labels[run_id][0]:
            labels[run_id] = (rank, bool(row.get("verified_success")))
    return {run_id: value for run_id, (_, value) in labels.items()}
