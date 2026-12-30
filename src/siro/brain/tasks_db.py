# ruff: noqa: RUF001
"""Phase 3 persistent SQLite task store (`data/tasks.db`) and 5-field cron matcher.

Stores background brain tasks (with parent/subtask hierarchy, status, attempts, Claude
session_id for `--resume` across restarts, and results) plus cron-style recurring schedules.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

VALID_STATUSES: frozenset[str] = frozenset({"queued", "running", "waiting_owner", "done", "failed"})
VALID_KINDS: frozenset[str] = frozenset({"task", "goal", "subtask", "scheduled"})
VALID_LEVELS: frozenset[str] = frozenset({"haiku", "sonnet", "opus"})

_GLOBAL_STORE: TaskStore | None = None


def set_global_task_store(store: TaskStore | None) -> None:
    """Register the active TaskStore so resident/worker turns persist Claude usage."""
    global _GLOBAL_STORE
    _GLOBAL_STORE = store


def record_global_usage(
    source: str,
    model: str,
    usage: dict[str, Any] | None,
    cost_usd: float | None = None,
) -> None:
    """Best-effort hook for ResidentClaudeModel & BrainRunner to record per-turn usage."""
    if _GLOBAL_STORE is None:
        return
    try:
        _GLOBAL_STORE.record_usage(source=source, model=model, usage=usage or {}, cost_usd=cost_usd)
    except Exception:
        return


@dataclass(frozen=True)
class TaskRecord:
    id: str
    parent_id: str | None
    kind: str
    goal: str
    status: str
    level: str
    attempts: int
    max_attempts: int
    session_id: str
    question: str
    result: str
    error: str
    created_at: float
    updated_at: float
    finished_at: float | None
    urgent: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class ScheduleRecord:
    id: str
    name: str
    cron_expr: str
    goal: str
    level: str
    enabled: bool
    last_run_minute: str
    last_task_id: str
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# ---- Pure stdlib 5-field cron parser (`minute hour dom month dow`) ----


def _parse_cron_field(
    field: str, min_val: int, max_val: int, *, wrap_sunday: bool = False
) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"empty cron token in '{field}'")
        step = 1
        if "/" in token:
            base, step_str = token.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"invalid cron step '{token}'")
            step = int(step_str)
        else:
            base = token

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            if not (lo_s.isdigit() and hi_s.isdigit()):
                raise ValueError(f"invalid cron range '{token}'")
            start, end = int(lo_s), int(hi_s)
            if start > end:
                raise ValueError(f"inverted cron range '{token}'")
        else:
            if not base.isdigit():
                raise ValueError(f"invalid cron number '{token}'")
            start = end = int(base)

        upper = max_val + (1 if wrap_sunday else 0)
        if start < min_val or end > upper:
            raise ValueError(f"cron value out of bounds ({min_val}-{max_val}) in '{token}'")
        for num in range(start, end + 1, step):
            values.add(0 if (wrap_sunday and num == 7) else num)
    if not values:
        raise ValueError(f"cron field '{field}' matched no values")
    return values


def parse_cron_expr(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Validate and parse a standard 5-field cron expression: `min hour dom month dow`."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have exactly 5 fields, got {len(parts)}: '{expr}'")
    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    dows = _parse_cron_field(parts[4], 0, 6, wrap_sunday=True)
    return minutes, hours, doms, months, dows


def cron_matches(expr: str, dt: datetime) -> bool:
    """Return True if `dt` matches the 5-field cron expression (cron dow: 0=Sun..6=Sat)."""
    minutes, hours, doms, months, dows = parse_cron_expr(expr)
    # Python weekday(): Mon=0..Sun=6 -> cron dow: Sun=0, Mon=1..Sat=6
    cron_dow = (dt.weekday() + 1) % 7
    return (
        dt.minute in minutes
        and dt.hour in hours
        and dt.day in doms
        and dt.month in months
        and cron_dow in dows
    )


# ---- Subtask decomposition output parser ----

_CODE_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_BULLET_LINE = re.compile(r"^\s*(?:\d+[.)、]|[-*•])\s+(.+)$")


def parse_subtasks(raw_text: str, *, max_subtasks: int = 8) -> list[tuple[str, str]]:
    """Parse decomposed subtasks from a brain reply into `[(goal, level), ...]`.

    Accepts a JSON array of strings or `{"goal": ..., "level": ...}` objects (optionally
    wrapped in Markdown fences), with a numbered/bulleted list fallback.
    """
    candidates: list[str] = []
    for match in _CODE_FENCE.finditer(raw_text):
        candidates.append(match.group(1).strip())
    candidates.append(raw_text.strip())

    for snippet in candidates:
        bracket_start = snippet.find("[")
        bracket_end = snippet.rfind("]")
        if bracket_start == -1 or bracket_end <= bracket_start:
            continue
        try:
            parsed = json.loads(snippet[bracket_start : bracket_end + 1])
        except ValueError:
            continue
        if not isinstance(parsed, list):
            continue
        out: list[tuple[str, str]] = []
        for item in parsed:
            if isinstance(item, str) and item.strip():
                out.append((item.strip()[:1000], "sonnet"))
            elif isinstance(item, dict):
                goal = str(item.get("goal") or item.get("task") or item.get("title") or "").strip()
                level = str(item.get("level") or "sonnet").strip().lower()
                if level not in VALID_LEVELS:
                    level = "sonnet"
                if goal:
                    out.append((goal[:1000], level))
            if len(out) >= max_subtasks:
                break
        if out:
            return out

    # Fallback: numbered or bulleted lines
    fallback: list[tuple[str, str]] = []
    for line in raw_text.splitlines():
        m = _BULLET_LINE.match(line)
        if m:
            text = m.group(1).strip()
            if len(text) >= 2:
                fallback.append((text[:1000], "sonnet"))
            if len(fallback) >= max_subtasks:
                break
    return fallback


# ---- SQLite TaskStore ----


class TaskStore:
    """Thread-safe SQLite store (`data/tasks.db`) for durable tasks and cron schedules."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction on its own connection, closed at once.

        `with sqlite3.connect(...)` only commits; leaving the close to the garbage collector
        let the gateway's polling reach the 1024 open-file limit and refuse every request.
        """
        with contextlib.closing(sqlite3.connect(str(self.db_path), timeout=15.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL DEFAULT 'task',
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    level TEXT NOT NULL DEFAULT 'sonnet',
                    urgent INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    session_id TEXT NOT NULL DEFAULT '',
                    question TEXT NOT NULL DEFAULT '',
                    result TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);

                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    cron_expr TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT 'sonnet',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_minute TEXT NOT NULL DEFAULT '',
                    last_task_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    source TEXT NOT NULL,
                    model TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0
                );

                CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(timestamp);
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "urgent" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN urgent INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            id=str(row["id"]),
            parent_id=str(row["parent_id"]) if row["parent_id"] is not None else None,
            kind=str(row["kind"]),
            goal=str(row["goal"]),
            status=str(row["status"]),
            level=str(row["level"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            session_id=str(row["session_id"]),
            question=str(row["question"]),
            result=str(row["result"]),
            error=str(row["error"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            finished_at=float(row["finished_at"]) if row["finished_at"] is not None else None,
            urgent=bool(row["urgent"]) if "urgent" in tuple(row.keys()) else False,
        )

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
        return ScheduleRecord(
            id=str(row["id"]),
            name=str(row["name"]),
            cron_expr=str(row["cron_expr"]),
            goal=str(row["goal"]),
            level=str(row["level"]),
            enabled=bool(row["enabled"]),
            last_run_minute=str(row["last_run_minute"]),
            last_task_id=str(row["last_task_id"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    # ---- Tasks CRUD ----

    def create_task(
        self,
        goal: str,
        *,
        parent_id: str | None = None,
        kind: str = "task",
        status: str = "queued",
        level: str = "sonnet",
        urgent: bool = False,
        max_attempts: int = 3,
        session_id: str = "",
    ) -> TaskRecord:
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid task kind '{kind}'")
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid task status '{status}'")
        norm_level = level.lower() if level.lower() in VALID_LEVELS else "sonnet"
        now = time.time()
        task_id = uuid.uuid4().hex[:12]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, parent_id, kind, goal, status, level, urgent, attempts, max_attempts,
                    session_id, question, result, error, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, '', '', '', ?, ?, NULL)
                """,
                (
                    task_id,
                    parent_id,
                    kind,
                    goal.strip(),
                    status,
                    norm_level,
                    1 if urgent else 0,
                    max(1, int(max_attempts)),
                    session_id,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row is not None
        return self._row_to_task(row)

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def list_tasks(
        self,
        *,
        status: str | None = None,
        parent_id: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if parent_id is not None:
            clauses.append("parent_id = ?")
            params.append(parent_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, limit)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def list_subtasks(self, parent_id: str) -> list[TaskRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE parent_id = ? ORDER BY created_at ASC",
                (parent_id,),
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def mark_running(self, task_id: str, *, increment_attempt: bool = True) -> TaskRecord | None:
        now = time.time()
        inc = 1 if increment_attempt else 0
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'running', attempts = attempts + ?, updated_at = ?
                WHERE id = ?
                """,
                (inc, now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def update_session(self, task_id: str, session_id: str) -> None:
        if not session_id:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET session_id = ?, updated_at = ? WHERE id = ?",
                (session_id, time.time(), task_id),
            )

    def mark_waiting_owner(
        self, task_id: str, question: str, *, session_id: str = ""
    ) -> TaskRecord | None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'waiting_owner',
                    question = ?,
                    session_id = CASE WHEN ? != '' THEN ? ELSE session_id END,
                    updated_at = ?
                WHERE id = ?
                """,
                (question[:1000], session_id, session_id, now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def latest_waiting_owner(self) -> TaskRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE status = 'waiting_owner' "
                "ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return self._row_to_task(row) if row is not None else None

    def requeue_task(
        self, task_id: str, *, note: str = "", owner_answer: bool = False
    ) -> TaskRecord | None:
        current = self.get_task(task_id)
        if current is None:
            return None
        if current.attempts >= current.max_attempts and not owner_answer:
            return self.mark_failed(task_id, note or "max attempts exceeded")
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'queued',
                    error = CASE WHEN ? != '' THEN ? ELSE error END,
                    updated_at = ?
                WHERE id = ? AND status != 'done'
                """,
                (note[:500], note[:500], now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def mark_done(self, task_id: str, result: str, *, session_id: str = "") -> TaskRecord | None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'done',
                    result = ?,
                    session_id = CASE WHEN ? != '' THEN ? ELSE session_id END,
                    updated_at = ?,
                    finished_at = ?
                WHERE id = ?
                """,
                (result[:4000], session_id, session_id, now, now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def mark_failed(self, task_id: str, error: str, *, session_id: str = "") -> TaskRecord | None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    error = ?,
                    session_id = CASE WHEN ? != '' THEN ? ELSE session_id END,
                    updated_at = ?,
                    finished_at = ?
                WHERE id = ? AND status != 'done'
                """,
                (error[:2000], session_id, session_id, now, now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def recover_interrupted_tasks(self) -> list[TaskRecord]:
        """Reset interrupted `running` tasks to `queued` and return all runnable tasks to resume."""
        now = time.time()
        with self._lock, self._connect() as conn:
            # Do not directly re-run parent `goal` rows that already have subtasks
            conn.execute(
                """
                UPDATE tasks
                SET status = 'queued', updated_at = ?
                WHERE status = 'running'
                  AND NOT (
                      kind = 'goal'
                      AND EXISTS (SELECT 1 FROM tasks child WHERE child.parent_id = tasks.id)
                  )
                """,
                (now,),
            )
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'queued'
                  AND attempts < max_attempts
                  AND NOT (
                      kind = 'goal'
                      AND EXISTS (SELECT 1 FROM tasks child WHERE child.parent_id = tasks.id)
                  )
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def roll_up_parent(self, parent_id: str) -> TaskRecord | None:
        """Update parent goal status once all its subtasks have reached terminal states."""
        subtasks = self.list_subtasks(parent_id)
        if not subtasks:
            return None
        statuses = [t.status for t in subtasks]
        if all(s == "done" for s in statuses):
            summary = "\n".join(
                f"{idx}. {sub.goal[:80]} -> {sub.result[:160]}"
                for idx, sub in enumerate(subtasks, start=1)
            )
            return self.mark_done(parent_id, summary)
        if any(s == "failed" for s in statuses) and all(s in {"done", "failed"} for s in statuses):
            failed_msgs = [
                f"{sub.goal[:60]}: {sub.error[:120]}" for sub in subtasks if sub.status == "failed"
            ]
            return self.mark_failed(parent_id, "; ".join(failed_msgs))
        if any(s == "failed" for s in statuses):
            failed_msgs = [
                f"{sub.goal[:60]}: {sub.error[:120]}" for sub in subtasks if sub.status == "failed"
            ]
            return self.mark_failed(parent_id, "; ".join(failed_msgs) or "subtask failed")
        return self.get_task(parent_id)

    # ---- Schedules CRUD ----

    def create_schedule(
        self,
        name: str,
        cron_expr: str,
        goal: str,
        *,
        level: str = "sonnet",
    ) -> ScheduleRecord:
        parse_cron_expr(cron_expr)  # raises ValueError on invalid syntax
        norm_level = level.lower() if level.lower() in VALID_LEVELS else "sonnet"
        now = time.time()
        sched_id = uuid.uuid4().hex[:10]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO schedules (
                    id, name, cron_expr, goal, level, enabled,
                    last_run_minute, last_task_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, '', '', ?, ?)
                """,
                (sched_id, name.strip(), cron_expr.strip(), goal.strip(), norm_level, now, now),
            )
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (sched_id,)).fetchone()
        assert row is not None
        return self._row_to_schedule(row)

    def list_schedules(self, *, enabled_only: bool = False) -> list[ScheduleRecord]:
        where = "WHERE enabled = 1" if enabled_only else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM schedules {where} ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_schedule(r) for r in rows]

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        return cur.rowcount > 0

    def due_schedules(self, now: datetime) -> list[ScheduleRecord]:
        """Return enabled schedules matching `now` that have not already run this minute."""
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        due: list[ScheduleRecord] = []
        for sched in self.list_schedules(enabled_only=True):
            if sched.last_run_minute == minute_key:
                continue
            try:
                if cron_matches(sched.cron_expr, now):
                    due.append(sched)
            except ValueError:
                continue
        return due

    def mark_schedule_dispatched(self, schedule_id: str, minute_key: str, task_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE schedules
                SET last_run_minute = ?, last_task_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (minute_key, task_id, time.time(), schedule_id),
            )

    # ---- Daily goal progress summary ----

    def build_daily_progress_report(self) -> str:
        goals = self.list_tasks(kind="goal", limit=20)
        if not goals:
            return ""
        lines = ["每日目標進度回報："]
        for g in goals:
            subs = self.list_subtasks(g.id)
            if subs:
                done_cnt = sum(1 for s in subs if s.status == "done")
                fail_cnt = sum(1 for s in subs if s.status == "failed")
                wait_cnt = sum(1 for s in subs if s.status == "waiting_owner")
                detail = f"{done_cnt}/{len(subs)} 完成"
                if fail_cnt:
                    detail += f"，{fail_cnt} 失敗"
                if wait_cnt:
                    detail += f"，{wait_cnt} 等你回覆"
                lines.append(f"- [{g.status}] {g.goal[:80]}（{detail}）")
            else:
                lines.append(f"- [{g.status}] {g.goal[:80]}")
        return "\n".join(lines)

    # ---- Phase 4: Claude usage tracking (today + 7-day rolling) ----

    def list_queued_runnable(self, *, limit: int = 20) -> list[TaskRecord]:
        """Return queued runnable tasks prioritized by urgent DESC, created_at ASC."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'queued'
                  AND kind != 'subtask'
                  AND attempts < max_attempts
                  AND NOT (
                      kind = 'goal'
                      AND EXISTS (SELECT 1 FROM tasks child WHERE child.parent_id = tasks.id)
                  )
                ORDER BY urgent DESC, created_at ASC
                LIMIT ?
                """,
                (max(1, min(100, limit)),),
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def record_usage(
        self,
        *,
        source: str,
        model: str,
        usage: dict[str, Any] | None = None,
        cost_usd: float | None = None,
        timestamp: float | None = None,
    ) -> None:
        u = usage or {}
        inp = int(u.get("input_tokens") or 0)
        out = int(u.get("output_tokens") or 0)
        cache_r = int(u.get("cache_read_input_tokens") or u.get("cache_read_tokens") or 0)
        cache_c = int(u.get("cache_creation_input_tokens") or u.get("cache_creation_tokens") or 0)
        cost = float(cost_usd or 0.0)
        ts = float(timestamp if timestamp is not None else time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_events (
                    timestamp, source, model, input_tokens, output_tokens,
                    cache_read_tokens, cache_creation_tokens, cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, source[:40], model[:60], inp, out, cache_r, cache_c, cost),
            )

    def _aggregate_usage(self, since_ts: float) -> dict[str, object]:
        with self._lock, self._connect() as conn:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM usage_events
                WHERE timestamp >= ?
                """,
                (since_ts,),
            ).fetchone()
            by_model_rows = conn.execute(
                """
                SELECT
                    model,
                    COUNT(*) AS calls,
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd
                FROM usage_events
                WHERE timestamp >= ?
                GROUP BY model
                ORDER BY calls DESC
                """,
                (since_ts,),
            ).fetchall()
        assert agg is not None
        inp = int(agg["input_tokens"])
        out = int(agg["output_tokens"])
        cache_r = int(agg["cache_read_tokens"])
        cache_c = int(agg["cache_creation_tokens"])
        return {
            "calls": int(agg["calls"]),
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_tokens": cache_r,
            "cache_creation_tokens": cache_c,
            "total_tokens": inp + out + cache_r + cache_c,
            "cost_usd": round(float(agg["cost_usd"]), 4),
            "by_model": {
                str(r["model"]): {
                    "calls": int(r["calls"]),
                    "tokens": int(r["tokens"]),
                    "cost_usd": round(float(r["cost_usd"]), 4),
                }
                for r in by_model_rows
            },
        }

    def usage_summary(self, now: datetime | None = None) -> dict[str, object]:
        """Return today (since local midnight) and rolling 7-day Claude usage aggregates."""
        current = now or datetime.now().astimezone()
        today_start = current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        week_start = (current - timedelta(days=7)).timestamp()
        return {
            "today": self._aggregate_usage(today_start),
            "week": self._aggregate_usage(week_start),
        }
