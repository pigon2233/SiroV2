# ruff: noqa: RUF001
"""SIRO = body, Claude = brain: the ``brain.task`` tool, background delivery and shared memory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from siro.adapters.models.claude_resident import resident_enabled
from siro.brain import telemetry, workspace
from siro.brain.chat import ClaudeChatModel, route_is_claude
from siro.brain.runner import BrainResult, BrainRunner, seed_workspace
from siro.brain.skills import SkillLibrary
from siro.brain.tasks_db import (
    VALID_LEVELS,
    TaskRecord,
    TaskStore,
    parse_subtasks,
    set_global_task_store,
)
from siro.ports.models import LanguageModel, ToolDefinition
from siro.presence.detector import PresenceMonitor
from siro.presence.gestures import GESTURE_ACTIONS, GestureController
from siro.self_upgrade.promote import notify_owner_telegram
from siro.services.tools.claude import claude_binary

FLAG = "SIRO_BRAIN"
TOOL = "brain.task"
LABEL = "交給大腦處理"
PENDING_SECONDS = 1800
# Short delays still fire each crossed minute. Longer gaps (suspend/resume)
# coalesce to the current minute so scheduled jobs cannot flood.
MAX_SCHEDULER_CATCHUP_MINUTES = 3
MAX_TASK = 2000
MAX_BUBBLE = 700
MAX_SPOKEN = 120
MAX_QUEUE = 10  # tasks waiting or running in the background at once
WORKERS = 3  # background brains that run at the same time (SIRO_BRAIN_WORKERS)
MAX_NOTE = 1500

DEFINITION = ToolDefinition(
    TOOL,
    "把需要多步驟思考或實際動手的事交給你的大腦（雲端 Claude）：上網研究、整理或寫檔案、"
    "操作電腦上的程式、處理任何你自己做不到的事。它在背景做，做完會主動告訴主人。"
    "task 用一句到三句話寫清楚要做什麼；主人回答大腦剛才問的問題時，task 填主人的回答。"
    "level 依難度選擇：小事（查狀態、讀檔、簡單指令）填 haiku；一般事填 sonnet；"
    "改程式或很多步驟的複雜事填 opus。重要任務可將 urgent 設為 true。"
    "呼叫後只要簡短告訴主人「交給大腦了」，不要編造結果。",
    {
        "type": "object",
        "properties": {
            "task": {"type": "string", "minLength": 2, "maxLength": MAX_TASK},
            "level": {"type": "string", "enum": ["haiku", "sonnet", "opus"]},
            "urgent": {"type": "boolean"},
        },
        "required": ["task"],
        "additionalProperties": False,
    },
)

Deliver = Callable[[str, str, str], Awaitable[object]]  # (bubble text, spoken line, remembered)
log = logging.getLogger(__name__)
_SERVICE: BrainService | None = None


def enabled(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FLAG, "0") == "1"


def current() -> BrainService | None:
    return _SERVICE


def chat_route_claude() -> bool:
    return route_is_claude()


def available_now() -> bool:
    """Whether the tool-decision router may delegate to the brain right now."""
    return _SERVICE is not None and _SERVICE.runner.available()


def _spoken(text: str) -> str:
    first = re.split(r"(?<=[。！？!?\n])", " ".join(text.split()), maxsplit=1)[0]
    return (first if first.strip() else text)[:MAX_SPOKEN]


def _tell_resident(task: str, result: BrainResult) -> None:
    """The resident main brain hears the outcome on its next turn (it never saw the work)."""
    from siro.adapters.models.claude_resident import post_background_note

    outcome = result.text if result.ok else (result.question or result.detail or result.kind)
    post_background_note(f"交辦的事：{task[:300]}\n結果（{result.kind}）：{outcome[:MAX_NOTE]}")


class BrainService:
    def __init__(
        self,
        runner: BrainRunner,
        extra: Sequence[BrainRunner] = (),
        *,
        task_store: TaskStore | None = None,
        notify_fn: Callable[[str], bool] | None = None,
        presence: PresenceMonitor | None = None,
        gestures: GestureController | None = None,
    ) -> None:
        self.runner = runner  # slot 0: the heartbeat and the chat route use this one
        self.runners = [runner, *extra]
        self.task_store = task_store
        self.skills = SkillLibrary(runner.root)
        self.presence = presence
        self.gestures = gestures
        if task_store is not None:
            set_global_task_store(task_store)
        self._notify_fn = notify_fn
        self.deliver: Deliver | None = None  # set by the gateway once the controller exists
        self.pending_question: tuple[str, float] | None = None
        self._asker: BrainRunner | None = None  # the worker whose session asked the question
        self._tasks: set[asyncio.Task[None]] = set()
        self._jobs: dict[asyncio.Task[None], dict[str, object]] = {}  # what each one is doing
        self._active_task_ids: set[str] = set()
        self._reserved: set[BrainRunner] = set()
        self._freed = asyncio.Event()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._last_report_date: str = ""
        self.chat: ClaudeChatModel | None = None

    @classmethod
    def from_env(cls, data_dir: Path, env: Mapping[str, str] | None = None) -> BrainService | None:
        global _SERVICE
        values = os.environ if env is None else env
        if not enabled(values):
            return None
        root = workspace.brain_dir(values, claude_binary())
        try:
            seed_workspace(root, values)
        except OSError:
            log.warning("brain workspace unavailable", exc_info=True)
            return None
        try:
            workers = max(1, min(6, int(values.get("SIRO_BRAIN_WORKERS", str(WORKERS)))))
        except ValueError:
            workers = WORKERS
        runners = [BrainRunner(root, data_dir, values, slot=slot) for slot in range(workers)]
        store = TaskStore(data_dir / "tasks.db")
        _SERVICE = cls(runners[0], runners[1:], task_store=store)
        return _SERVICE

    # ---- tool ----

    def definitions(self) -> dict[str, ToolDefinition]:
        return {TOOL: DEFINITION}

    def handlers(self) -> dict[str, Callable[[dict[str, object]], Awaitable[object]]]:
        return {TOOL: self.task_tool}

    async def _notify_owner(self, message: str) -> bool:
        if self._notify_fn is not None:
            notify = self._notify_fn
            return await asyncio.to_thread(notify, message)
        return await asyncio.to_thread(
            notify_owner_telegram,
            message,
            env_file=Path("/home/siro/siro/config/.env.local"),
        )

    def in_quota_cooldown(self) -> bool:
        """True when all workers are unavailable because Claude quota cooldown is active."""
        if any(runner.available() for runner in self.runners):
            return False
        now = time.time()
        if any(runner.cooldown_until > now for runner in self.runners):
            return True
        return any(not runner._budget().peek().allowed for runner in self.runners)

    async def task_tool(self, arguments: dict[str, object]) -> dict[str, object]:
        task = arguments.get("task")
        if not isinstance(task, str) or not 2 <= len(task.strip()) <= MAX_TASK:
            raise ValueError("brain.task requires a task of 2-2000 characters")
        raw_level = arguments.get("level")
        level = (
            raw_level.strip().lower()
            if isinstance(raw_level, str) and raw_level.strip().lower() in VALID_LEVELS
            else "sonnet"
        )
        urgent = bool(arguments.get("urgent", False))
        cleaned = task.strip()

        if not any(runner.available() for runner in self.runners):
            if self.task_store is not None and self.in_quota_cooldown():
                rec = self.task_store.create_task(
                    cleaned, level=level, urgent=urgent, status="queued"
                )
                if urgent or level == "opus":
                    await self._notify_owner(
                        "[SIRO 額度排隊通知] Claude 額度暫時用完，"
                        "重要任務已排隊並將於恢復後自動執行：\n"
                        f"（{level}）{cleaned[:240]}"
                    )
                return {
                    "status": "queued_quota",
                    "task_id": rec.id,
                    "level": level,
                    "reply_with": (
                        "大腦額度暫時用完了，我先把這件事放進排隊清單，等額度恢復後會自動接著做。"
                    ),
                    "note": "任務已存入 data/tasks.db，待額度冷卻結束自動繼續。",
                }
            raise RuntimeError("brain unavailable")
        if len(self._tasks) >= MAX_QUEUE:
            return {
                "status": "busy",
                "reply_with": "大腦手上的事已經排滿了，等它做完一件我再幫你交辦。",
            }
        queued = len(self._tasks) >= len(self.runners) or self._free() is None
        self.start(cleaned, level=level, urgent=urgent)
        return {
            "status": "queued" if queued else "started",
            "level": level,
            "position": len(self._tasks),
            "reply_with": "好，我交給大腦去做了，做完再告訴你。",
            "note": "已在背景交給大腦處理；結果會由系統主動通知主人，現在不要編造結果。",
        }

    def start(
        self,
        task: str,
        *,
        task_id: str | None = None,
        parent_id: str | None = None,
        kind: str = "task",
        level: str = "sonnet",
        urgent: bool = False,
        resume_session_id: str = "",
        answering: bool | None = None,
    ) -> asyncio.Task[None]:
        db_task_id = task_id
        effective_resume = resume_session_id
        owner_answer = bool(answering) if answering is not None else False
        if self.task_store is not None and db_task_id is None:
            # If the owner is answering a waiting_owner task, resume that persisted task!
            if self._answering() and kind != "scheduled":
                waiting = self.task_store.latest_waiting_owner()
                if waiting is not None:
                    db_task_id = waiting.id
                    effective_resume = effective_resume or waiting.session_id
                    self.task_store.requeue_task(waiting.id, owner_answer=True)
                    owner_answer = True
                    if waiting.kind == "subtask" and waiting.parent_id:
                        return self._resume_goal_job(waiting.parent_id, answer=task, answering=True)
            if db_task_id is None:
                rec = self.task_store.create_task(
                    task, parent_id=parent_id, kind=kind, level=level, urgent=urgent
                )
                db_task_id = rec.id
        elif answering is None and kind != "scheduled" and self._answering():
            owner_answer = True
        if db_task_id:
            self._active_task_ids.add(db_task_id)
        info: dict[str, object] = {
            "id": db_task_id or "",
            "task": task[:200],
            "state": "queued",
            "level": level,
            "urgent": urgent,
            "since": time.time(),
        }
        job = asyncio.create_task(
            self._work(
                task,
                info,
                task_id=db_task_id,
                resume_session_id=effective_resume,
                level=level,
                urgent=urgent,
                answering=owner_answer,
            ),
            name="siro-brain-task",
        )
        self._tasks.add(job)
        self._jobs[job] = info
        job.add_done_callback(self._tasks.discard)
        job.add_done_callback(lambda done: self._jobs.pop(done, None))
        if db_task_id:
            tid = db_task_id
            job.add_done_callback(lambda _done: self._active_task_ids.discard(tid))
        return job

    def drain_queued_tasks(self) -> list[TaskRecord]:
        """Auto-resume queued tasks from `data/tasks.db` once a worker becomes available again."""
        if self.task_store is None or not any(runner.available() for runner in self.runners):
            return []
        started: list[TaskRecord] = []
        for rec in self.task_store.list_queued_runnable(limit=MAX_QUEUE):
            if len(self._tasks) >= MAX_QUEUE:
                break
            if rec.id in self._active_task_ids:
                continue
            if rec.attempts >= rec.max_attempts:
                self.task_store.mark_failed(rec.id, "max attempts exceeded")
                continue
            self.start(
                rec.goal,
                task_id=rec.id,
                parent_id=rec.parent_id,
                kind=rec.kind,
                level=rec.level,
                urgent=rec.urgent,
                resume_session_id=rec.session_id,
                answering=False,
            )
            started.append(rec)
        return started

    async def drain_queued_tasks_async(self) -> list[TaskRecord]:
        store = self.task_store
        if store is None or not any(runner.available() for runner in self.runners):
            return []
        queued = await asyncio.to_thread(lambda: store.list_queued_runnable(limit=MAX_QUEUE))
        started: list[TaskRecord] = []
        for rec in queued:
            if len(self._tasks) >= MAX_QUEUE:
                break
            if rec.id in self._active_task_ids:
                continue
            if rec.attempts >= rec.max_attempts:
                await asyncio.to_thread(store.mark_failed, rec.id, "max attempts exceeded")
                continue
            self.start(
                rec.goal,
                task_id=rec.id,
                parent_id=rec.parent_id,
                kind=rec.kind,
                level=rec.level,
                urgent=rec.urgent,
                resume_session_id=rec.session_id,
                answering=False,
            )
            started.append(rec)
        return started

    def start_background(self) -> list[TaskRecord]:
        """Recover interrupted tasks from tasks.db and start the 1-minute cron scheduler loop."""
        recovered = self.recover_unfinished_tasks()
        if self.task_store is not None and (
            self._scheduler_task is None or self._scheduler_task.done()
        ):
            self._scheduler_task = asyncio.create_task(
                self._scheduler_loop(), name="siro-brain-scheduler"
            )
        return recovered

    async def stop_background(self) -> None:
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler_task
            self._scheduler_task = None
        pending = [task for task in tuple(self._tasks) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def recover_unfinished_tasks(self) -> list[TaskRecord]:
        """On startup, re-enqueue interrupted `running` & `queued` tasks using saved session_id."""
        if self.task_store is None:
            return []
        recovered = self.task_store.recover_interrupted_tasks()
        resumed_parents: set[str] = set()
        started: list[TaskRecord] = []
        for rec in recovered:
            if rec.kind == "subtask" and rec.parent_id:
                if rec.parent_id not in resumed_parents:
                    resumed_parents.add(rec.parent_id)
                    self._resume_goal_job(rec.parent_id)
                continue
            prompt_text = (
                f"（系統重啟自動接續先前中斷的任務）原目標：{rec.goal}"
                if rec.session_id or rec.attempts > 0
                else rec.goal
            )
            self.start(
                prompt_text,
                task_id=rec.id,
                parent_id=rec.parent_id,
                kind=rec.kind,
                level=rec.level,
                resume_session_id=rec.session_id,
                answering=False,
            )
            started.append(rec)
        return started

    def tick_schedules(self, now: datetime | None = None) -> list[TaskRecord]:
        """Check cron schedules for `now`, creating & starting tasks for any due entries."""
        if self.task_store is None:
            return []
        current_dt = now or datetime.now().astimezone()
        minute_key = current_dt.strftime("%Y-%m-%d %H:%M")
        dispatched: list[TaskRecord] = []
        for sched in self.task_store.due_schedules(current_dt):
            rec = self.task_store.create_task(
                f"[排程:{sched.name}] {sched.goal}",
                kind="scheduled",
                level=sched.level,
            )
            self.task_store.mark_schedule_dispatched(sched.id, minute_key, rec.id)
            self.start(
                rec.goal,
                task_id=rec.id,
                kind="scheduled",
                level=sched.level,
                answering=False,
            )
            dispatched.append(rec)
        return dispatched

    async def tick_schedules_async(self, now: datetime | None = None) -> list[TaskRecord]:
        if self.task_store is None:
            return []
        current_dt = now or datetime.now().astimezone()
        minute_key = current_dt.strftime("%Y-%m-%d %H:%M")
        due = await asyncio.to_thread(self.task_store.due_schedules, current_dt)
        dispatched: list[TaskRecord] = []
        for sched in due:
            rec = await asyncio.to_thread(
                self.task_store.create_task,
                f"[排程:{sched.name}] {sched.goal}",
                kind="scheduled",
                level=sched.level,
            )
            await asyncio.to_thread(
                self.task_store.mark_schedule_dispatched, sched.id, minute_key, rec.id
            )
            self.start(
                rec.goal,
                task_id=rec.id,
                kind="scheduled",
                level=sched.level,
                answering=False,
            )
            dispatched.append(rec)
        return dispatched

    def _scheduler_now(self) -> datetime:
        clock = getattr(self, "_scheduler_clock", None)
        if callable(clock):
            moment = clock()
            if isinstance(moment, datetime):
                return moment
        return datetime.now().astimezone()

    async def run_scheduler_tick(self, now: datetime | None = None) -> None:
        current = now or self._scheduler_now()
        current_minute = current.replace(second=0, microsecond=0)
        minute_key = current_minute.strftime("%Y-%m-%d %H:%M")
        last = getattr(self, "_last_scheduler_minute", "")
        minutes: list[datetime] = []
        if last:
            cursor = datetime.strptime(last, "%Y-%m-%d %H:%M").replace(tzinfo=current.tzinfo)
            missed = int((current_minute - cursor).total_seconds() // 60)
            if missed > MAX_SCHEDULER_CATCHUP_MINUTES:
                minutes = [current_minute]
            else:
                while cursor < current_minute:
                    cursor += timedelta(minutes=1)
                    minutes.append(cursor)
        elif minute_key != last:
            minutes = [current]
        done = getattr(self, "_scheduler_done_minutes", None)
        if not isinstance(done, set):
            done = set()
            self._scheduler_done_minutes = done
        for moment in minutes:
            key = moment.strftime("%Y-%m-%d %H:%M")
            if key in done:
                continue
            await self._run_scheduler_minute(moment)
            done.add(key)
            self._last_scheduler_minute = key
        if not minutes:
            self._last_scheduler_minute = minute_key

    async def _run_scheduler_minute(self, now: datetime) -> None:
        await self.drain_queued_tasks_async()
        await self.tick_schedules_async(now)
        today = now.strftime("%Y-%m-%d")
        report_time = os.environ.get("SIRO_GOAL_REPORT_TIME", "21:00").strip()
        if (
            self.task_store is not None
            and self.deliver is not None
            and self._last_report_date != today
            and now.strftime("%H:%M") == report_time
        ):
            report = await asyncio.to_thread(self.task_store.build_daily_progress_report)
            if report:
                self._last_report_date = today
                await self.deliver(report[:MAX_BUBBLE], _spoken(report), report[:300])

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await self.run_scheduler_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("brain scheduler tick failed", exc_info=True)
            now = self._scheduler_now()
            nxt = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            delay = max(0.05, (nxt - now).total_seconds())
            await asyncio.sleep(delay)

    def submit_goal(self, goal: str, *, level: str = "sonnet") -> TaskRecord:
        """Create a big-goal parent task and start background decomposition + subtask execution."""
        if self.task_store is None:
            raise RuntimeError("task store unavailable")
        parent = self.task_store.create_task(goal, kind="goal", status="running", level=level)
        info: dict[str, object] = {
            "id": parent.id,
            "task": f"[大目標] {goal[:180]}",
            "state": "running",
            "since": time.time(),
        }
        job = asyncio.create_task(self._run_goal(parent, info), name="siro-brain-goal")
        self._tasks.add(job)
        self._jobs[job] = info
        job.add_done_callback(self._tasks.discard)
        job.add_done_callback(lambda done: self._jobs.pop(done, None))
        return parent

    async def _run_goal(self, parent: TaskRecord, info: dict[str, object]) -> None:
        assert self.task_store is not None
        try:
            decomp_prompt = (
                "請將以下大目標拆解為 2 到 6 個具體、可獨立驗證且照順序執行的子任務。\n"
                "請只輸出 JSON 陣列，每項格式為 "
                '{"goal": "子任務內容", "level": "haiku|sonnet|opus"}：\n'
                f"大目標：{parent.goal}"
            )
            runner = await self._acquire()
            try:
                decomp_res = await self.run(decomp_prompt, runner, level=parent.level)
            finally:
                self._release(runner)

            if not decomp_res.ok:
                self.task_store.mark_failed(parent.id, decomp_res.detail or decomp_res.kind)
                if self.deliver is not None:
                    err = decomp_res.detail or decomp_res.kind
                    msg = f"大目標拆解失敗（{parent.goal[:80]}）：{err}"
                    await self._deliver_safely(msg, _spoken(msg), msg)
                return

            parsed_items = parse_subtasks(decomp_res.text)
            if not parsed_items:
                parsed_items = [(parent.goal, parent.level)]

            subtasks = [
                self.task_store.create_task(
                    sub_goal,
                    parent_id=parent.id,
                    kind="subtask",
                    status="queued",
                    level=sub_level,
                )
                for sub_goal, sub_level in parsed_items
            ]
            await self._execute_goal_subtasks(parent, subtasks, info)
        except Exception:
            log.warning("brain goal execution failed", exc_info=True)
            current = self.task_store.get_task(parent.id)
            if current is None or current.status != "done":
                self.task_store.mark_failed(parent.id, "unexpected goal execution error")

    def _resume_goal_job(
        self,
        parent_id: str,
        *,
        answer: str | None = None,
        answering: bool = False,
    ) -> asyncio.Task[None]:
        assert self.task_store is not None
        parent = self.task_store.get_task(parent_id)
        info: dict[str, object] = {
            "id": parent_id,
            "task": f"[大目標] {(parent.goal if parent is not None else parent_id)[:180]}",
            "state": "running",
            "since": time.time(),
        }
        job = asyncio.create_task(
            self._resume_goal(parent_id, info, answer=answer, answering=answering),
            name="siro-brain-goal",
        )
        self._tasks.add(job)
        self._jobs[job] = info
        job.add_done_callback(self._tasks.discard)
        job.add_done_callback(lambda done: self._jobs.pop(done, None))
        return job

    async def _resume_goal(
        self,
        parent_id: str,
        info: dict[str, object],
        *,
        answer: str | None = None,
        answering: bool = False,
    ) -> None:
        assert self.task_store is not None
        parent = self.task_store.get_task(parent_id)
        if parent is None:
            return
        subtasks = self.task_store.list_subtasks(parent_id)
        if not subtasks:
            return
        try:
            await self._execute_goal_subtasks(
                parent, subtasks, info, answer=answer, answering=answering
            )
        except Exception:
            log.warning("brain goal resume failed", exc_info=True)
            current = self.task_store.get_task(parent.id)
            if current is None or current.status != "done":
                self.task_store.mark_failed(parent.id, "unexpected goal resume error")

    async def _execute_goal_subtasks(
        self,
        parent: TaskRecord,
        subtasks: list[TaskRecord],
        info: dict[str, object],
        *,
        answer: str | None = None,
        answering: bool = False,
    ) -> None:
        assert self.task_store is not None
        prior_notes: list[str] = []
        pending_answer = answer
        pending_answering = answering
        for idx, sub in enumerate(subtasks, start=1):
            current = self.task_store.get_task(sub.id) or sub
            if current.status == "done":
                prior_notes.append(f"- 步驟 {idx} 完成：{current.result[:200]}")
                continue
            if current.status == "failed":
                break
            if current.status == "waiting_owner" and not pending_answering:
                return
            info["task"] = f"[大目標 {idx}/{len(subtasks)}] {current.goal[:150]}"
            context_prefix = ""
            if prior_notes:
                context_prefix = "先前子任務成果：\n" + "\n".join(prior_notes[-3:]) + "\n\n"
            if pending_answering and pending_answer is not None:
                sub_prompt = pending_answer
            else:
                sub_prompt = (
                    f"（大目標：{parent.goal}；第 {idx}/{len(subtasks)} 步）\n"
                    f"{context_prefix}本步驟目標：{current.goal}"
                )
            runner = await self._acquire(answering=pending_answering)
            self.task_store.mark_running(current.id, increment_attempt=not pending_answering)
            try:
                sub_res = await self.run(
                    sub_prompt,
                    runner,
                    task_id=current.id,
                    resume_session_id=current.session_id,
                    level=current.level,
                    answering=pending_answering,
                )
            finally:
                self._release(runner)
            pending_answer = None
            pending_answering = False

            if sub_res.kind == "done":
                self.task_store.mark_done(current.id, sub_res.text, session_id=sub_res.session_id)
                prior_notes.append(f"- 步驟 {idx} 完成：{sub_res.text[:200]}")
            elif sub_res.kind == "needs_owner":
                self.task_store.mark_waiting_owner(
                    current.id, sub_res.question, session_id=sub_res.session_id
                )
                if self.deliver is not None:
                    line = self.describe(sub_res)
                    await self._deliver_safely(line[0], line[1], line[2])
                return
            else:
                self.task_store.mark_failed(
                    current.id, sub_res.detail or sub_res.kind, session_id=sub_res.session_id
                )
                for remaining in subtasks[idx:]:
                    leftover = self.task_store.get_task(remaining.id)
                    if leftover is not None and leftover.status == "queued":
                        self.task_store.mark_failed(remaining.id, "skipped: earlier subtask failed")
                break

        rolled = self.task_store.roll_up_parent(parent.id)
        if rolled is not None and self.deliver is not None:
            if rolled.status == "done":
                msg = f"大目標已完成：{parent.goal[:120]}\n{rolled.result[:500]}"
            else:
                msg = f"大目標執行中斷：{parent.goal[:120]}\n原因：{rolled.error[:300]}"
            await self._deliver_safely(msg[:MAX_BUBBLE], _spoken(msg), msg[:300])

    def _answering(self) -> bool:
        pending = self.pending_question
        return pending is not None and time.time() - pending[1] <= PENDING_SECONDS

    def _prompt(self, task: str, *, answering: bool = False) -> str:
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %A")
        pending = self.pending_question
        answering = answering and self._answering()
        if answering:
            self.pending_question = None
        os_hint = (
            "\n（SIRO OS 本機控制 API，免 token："
            "視窗/開程式 POST /v1/brain/os/command "
            '{"action":"launch|focus_home|focus_window|'
            'split_side_by_side|close_window|sway_cmd","target":"..."}；'
            "查視窗 GET /v1/brain/os/windows；"
            '投射卡片 POST /v1/brain/os/projections {"title":"...","body":"..."}；'
            '音量/電源 GET|POST /v1/brain/os/system {"action":"...","value":"..."}；'
            '3D姿態 POST /v1/brain/os/avatar {"pose":"...","caption":"..."}；'
            '排程 POST /v1/brain/schedule {"name":"...","cron":"0 8 * * *","goal":"..."}）\n'
            f"（{self.skills.prompt_hint()}）"
        )
        if answering and pending is not None:
            return f"[{now}] 主人回答了你剛才的問題（{pending[0]}）：{task}{os_hint}"
        return f"[{now}] 主人透過 SIRO 交辦：{task}{os_hint}"

    def _free(self, preferred: BrainRunner | None = None) -> BrainRunner | None:
        for runner in [preferred] if preferred is not None else self.runners:
            if runner not in self._reserved and not runner.busy and runner.available():
                return runner
        return None

    async def _acquire(self, *, answering: bool = False) -> BrainRunner:
        """A free worker; an owner's answer goes back to the session that asked."""
        preferred = self._asker if answering and self._answering() else None
        while True:
            runner = self._free(preferred)
            if runner is not None:
                self._reserved.add(runner)
                return runner
            if not any(r.available() for r in self.runners):
                return self.runner  # every worker cools down: its run reports the limit
            self._freed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._freed.wait(), 2.0)  # the heartbeat frees silently

    def _release(self, runner: BrainRunner) -> None:
        self._reserved.discard(runner)
        self._freed.set()

    async def run(
        self,
        task: str,
        runner: BrainRunner | None = None,
        *,
        task_id: str | None = None,
        resume_session_id: str = "",
        level: str | None = None,
        answering: bool = False,
    ) -> BrainResult:
        runner = runner or self.runner
        prompt = self._prompt(task, answering=answering)

        def _capture_session(sid: str) -> None:
            if self.task_store is not None and task_id is not None:
                self.task_store.update_session(task_id, sid)

        if resume_session_id or level or (self.task_store is not None and task_id is not None):
            result = await runner.run(
                prompt,
                resume_session_id=resume_session_id or None,
                model=level,
                on_session_id=_capture_session if task_id is not None else None,
            )
        else:
            result = await runner.run(prompt)
        if result.kind == "needs_owner":
            self.pending_question = (result.question, time.time())
            self._asker = runner
        return result

    async def _work(
        self,
        task: str,
        info: dict[str, object] | None = None,
        *,
        task_id: str | None = None,
        resume_session_id: str = "",
        level: str | None = None,
        urgent: bool = False,
        answering: bool = False,
    ) -> None:
        try:
            runner = await self._acquire(answering=answering)
            if info is not None:
                info.update(state="running", since=time.time(), worker=runner.source)
            if self.task_store is not None and task_id is not None:
                current = self.task_store.get_task(task_id)
                if (
                    current is not None
                    and current.attempts >= current.max_attempts
                    and not answering
                ):
                    self.task_store.mark_failed(task_id, "max attempts exceeded")
                    return
                self.task_store.mark_running(task_id, increment_attempt=not answering)
            try:
                result = await self.run(
                    task,
                    runner,
                    task_id=task_id,
                    resume_session_id=resume_session_id,
                    level=level,
                    answering=answering,
                )
            finally:
                self._release(runner)

            if self.task_store is not None and task_id is not None:
                if result.kind == "done":
                    rec = self.task_store.mark_done(
                        task_id, result.text, session_id=result.session_id
                    )
                    if rec is not None and rec.parent_id:
                        self.task_store.roll_up_parent(rec.parent_id)
                elif result.kind == "needs_owner":
                    self.task_store.mark_waiting_owner(
                        task_id, result.question, session_id=result.session_id
                    )
                elif result.kind == "limit":
                    self.task_store.requeue_task(task_id, note=result.detail or "rate limit")
                    if urgent or level == "opus":
                        await self._notify_owner(
                            "[SIRO 額度上限通知] 重要任務已重新排隊，"
                            f"額度恢復後將自動繼續：\n{task[:240]}"
                        )
                else:
                    self.task_store.mark_failed(
                        task_id, result.detail or result.kind, session_id=result.session_id
                    )

            _tell_resident(task, result)
            line = self.describe(result)
            if self.deliver is not None:
                await self._deliver_safely(line[0], line[1], line[2])
        except Exception:  # a failed delivery must not take the gateway down
            log.warning("brain task failed", exc_info=True)
            if self.task_store is not None and task_id is not None:
                current = self.task_store.get_task(task_id)
                if current is None or current.status not in {"done", "waiting_owner"}:
                    self.task_store.mark_failed(task_id, "unexpected background task error")

    async def _deliver_safely(self, bubble: str, spoken: str, remembered: str) -> None:
        if self.deliver is None:
            return
        try:
            await self.deliver(bubble, spoken, remembered)
        except Exception:
            log.warning("brain delivery failed", exc_info=True)

    @staticmethod
    def describe(result: BrainResult) -> tuple[str, str, str]:
        """(bubble text, spoken line, what SIRO remembers having said)."""
        if result.kind == "done":
            text = result.text[:MAX_BUBBLE]
            return text, _spoken(result.text), f"大腦做完了：{result.text[:300]}"
        if result.kind == "needs_owner":
            question = f"大腦想先問你：{result.question}"
            return question, question[:MAX_SPOKEN], question
        if result.kind == "limit":
            message = "大腦現在用量到上限了，先休息一陣子，這段時間我自己來。"
        elif result.kind == "unavailable":
            message = "大腦現在連不上，我先自己來。"
        else:
            message = "大腦這次沒有做成功，要不要我再試一次？"
        return message, message, message

    # ---- shared memory ----

    def memory_context(self) -> str:
        excerpt = workspace.memory_excerpt(self.runner.root)
        if not excerpt:
            return ""
        return (
            "SIRO 與大腦（雲端 Claude）共用的記憶摘錄（個性、主人資料、長期筆記）："
            + excerpt
            + " [source:brain-memory]"
        )

    def wrap_chat(
        self,
        model: LanguageModel,
        data_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        cloud_enabled: Callable[[], bool] | None = None,
    ) -> LanguageModel:
        """The conversation model, answering through Claude when SIRO_BRAIN_CHAT=claude."""
        if not route_is_claude(env):
            return model
        self.chat = ClaudeChatModel(model, self.runner, data_dir, env, cloud_enabled=cloud_enabled)
        return self.chat

    def status(self) -> dict[str, object]:
        if resident_enabled(os.environ):
            chat_status: dict[str, object] = {"chat_route": "claude-resident"}
        elif self.chat:
            chat_status = self.chat.status()
        else:
            chat_status = {"chat_route": "local"}
        return {
            "enabled": True,
            **self.runner.status(),
            "workers": [
                {"name": runner.source, "busy": runner.busy, "available": runner.available()}
                for runner in self.runners
            ],
            "tasks": [
                {**info, "elapsed_s": round(time.time() - float(info["since"]))}  # type: ignore[arg-type]
                for info in self._jobs.values()
            ],
            "queued_db": (
                len(self.task_store.list_queued_runnable(limit=50))
                if self.task_store is not None
                else 0
            ),
            "usage": self.task_store.usage_summary() if self.task_store is not None else None,
            **chat_status,
            "pending_question": self.pending_question[0] if self.pending_question else None,
        }


class TaskBody(BaseModel):
    task: str = Field(min_length=2, max_length=MAX_TASK)
    wait: bool = False
    level: str | None = None
    urgent: bool = False


class ScheduleBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    cron: str = Field(min_length=9, max_length=100)
    goal: str = Field(min_length=2, max_length=MAX_TASK)
    level: str = "sonnet"


class GoalBody(BaseModel):
    goal: str = Field(min_length=2, max_length=MAX_TASK)
    level: str = "sonnet"


class SkillBody(BaseModel):
    name: str = Field(min_length=1, max_length=48)
    description: str = Field(min_length=2, max_length=240)
    body: str = Field(min_length=2, max_length=20000)
    scripts: dict[str, str] | None = None


class GestureToggleBody(BaseModel):
    enabled: bool


def _companion_view() -> dict[str, object]:
    """Flags, guard limits and the tail of the proactive-opening telemetry; cheap file reads."""
    import json

    from siro.companion.flags import flags_from_env

    flags = flags_from_env()
    view: dict[str, object] = {
        "flags": {
            "core_stance": flags.core_stance,
            "heartbeat_guard": flags.heartbeat_guard,
            "cooldown_gate": flags.cooldown_gate,
            "rhythm": flags.rhythm,
            "anti_sycophancy": flags.anti_sycophancy,
            "fep": flags.fep,
            "telemetry": flags.telemetry,
        },
        "limits": {},
        "telemetry": [],
    }
    try:
        import yaml  # type: ignore[import-untyped]

        config = yaml.safe_load((Path.cwd() / "config/companion.yaml").read_text("utf-8")) or {}
        guard = config.get("heartbeat_guard") or {}
        view["limits"] = {
            "daily_call_limit": guard.get("daily_call_limit"),
            "realtime_ratio": guard.get("realtime_ratio"),
            "quiet": f"{guard.get('quiet_start')}-{guard.get('quiet_end')}",
        }
    except Exception:
        log.debug("companion config unreadable", exc_info=True)
    try:
        path = Path.cwd() / "logs/telemetry.jsonl"
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 8192))
            lines = handle.read().decode("utf-8", "replace").splitlines()[-10:]
        rows = []
        for line in lines:
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
        view["telemetry"] = rows
    except OSError:
        pass
    return view


def build_router(service: BrainService | None) -> APIRouter:
    router = APIRouter(prefix="/v1/brain")

    def local(request: Request) -> None:
        if request.client is None or request.client.host not in {"127.0.0.1", "testclient"}:
            raise HTTPException(status_code=403, detail="loopback only")

    @router.get("/status")
    def status(request: Request) -> dict[str, object]:
        local(request)
        if service is None:
            return {"enabled": False, "available": False, "cooldown_until": None, "last_run": None}
        return service.status()

    @router.get("/companion")
    async def companion(request: Request) -> dict[str, object]:
        """Read-only view of the SIRO 2.1 companion core for the dashboard (no model call)."""
        local(request)
        return await asyncio.to_thread(_companion_view)

    @router.get("/workstation")
    async def workstation(request: Request, after: int = 0) -> dict[str, object]:
        """Read-only dashboard feed for the kiosk background; never reaches a model."""
        local(request)
        sample = await asyncio.to_thread(telemetry.SAMPLER.sample)
        return {
            **telemetry.TELEMETRY.snapshot(after),
            **sample,
            "queue": len(service._tasks) if service is not None else 0,
            "usage": (
                service.task_store.usage_summary()
                if service is not None and service.task_store is not None
                else None
            ),
        }

    @router.get("/usage")
    def usage_view(request: Request) -> dict[str, object]:
        """Return today's and 7-day Claude usage aggregates from `data/tasks.db`."""
        local(request)
        if service is None or service.task_store is None:
            return {"today": None, "week": None}
        return service.task_store.usage_summary()

    @router.post("/task")
    async def task(request: Request, body: TaskBody) -> dict[str, object]:
        """Test hook: hand the brain a task. `wait` returns its result instead of delivering it."""
        local(request)
        if service is None:
            raise HTTPException(status_code=503, detail="brain unavailable")
        if body.wait:
            if not service.runner.available():
                raise HTTPException(status_code=503, detail="brain unavailable")
            result = await service.run(body.task, level=body.level)
            return {
                "kind": result.kind,
                "text": result.text,
                "question": result.question,
                "duration_s": result.duration,
                "cost_usd": result.cost_usd,
                "detail": result.detail,
            }
        payload: dict[str, object] = {"task": body.task, "urgent": body.urgent}
        if body.level:
            payload["level"] = body.level
        try:
            return await service.task_tool(payload)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.get("/tasks")
    def list_tasks(
        request: Request,
        status: str | None = None,
        parent_id: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> dict[str, object]:
        local(request)
        if service is None or service.task_store is None:
            return {"tasks": []}
        rows = service.task_store.list_tasks(
            status=status, parent_id=parent_id, kind=kind, limit=limit
        )
        return {"tasks": [r.to_dict() for r in rows]}

    @router.post("/schedule")
    def create_schedule(request: Request, body: ScheduleBody) -> dict[str, object]:
        """Register a cron-style recurring job in `data/tasks.db` (loopback only)."""
        local(request)
        if service is None or service.task_store is None:
            raise HTTPException(status_code=503, detail="brain task store unavailable")
        try:
            sched = service.task_store.create_schedule(
                body.name, body.cron, body.goal, level=body.level
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "schedule": sched.to_dict()}

    @router.get("/schedule")
    def list_schedules(request: Request) -> dict[str, object]:
        local(request)
        if service is None or service.task_store is None:
            return {"schedules": []}
        return {"schedules": [s.to_dict() for s in service.task_store.list_schedules()]}

    @router.delete("/schedule/{schedule_id}")
    def delete_schedule(request: Request, schedule_id: str) -> dict[str, object]:
        local(request)
        if service is None or service.task_store is None:
            raise HTTPException(status_code=503, detail="brain task store unavailable")
        deleted = service.task_store.delete_schedule(schedule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="schedule not found")
        return {"ok": True, "deleted": schedule_id}

    @router.post("/goals")
    async def submit_goal(request: Request, body: GoalBody) -> dict[str, object]:
        """Submit a big goal for automatic decomposition into persistent subtasks."""
        local(request)
        if service is None or service.task_store is None or not service.runner.available():
            raise HTTPException(status_code=503, detail="brain unavailable")
        parent = service.submit_goal(body.goal, level=body.level)
        return {"ok": True, "goal": parent.to_dict()}

    @router.get("/goals/report")
    def goals_report(request: Request) -> dict[str, object]:
        local(request)
        if service is None or service.task_store is None:
            return {"report": ""}
        return {"report": service.task_store.build_daily_progress_report()}

    @router.get("/skills")
    def list_skills(request: Request) -> dict[str, object]:
        """List Claude Code native skills under `<brain>/.claude/skills/`."""
        local(request)
        if service is None:
            return {"skills": []}
        return {"skills": [s.to_dict() for s in service.skills.list_skills()]}

    @router.post("/skills")
    def save_skill(request: Request, body: SkillBody) -> dict[str, object]:
        """Create or update a native `.claude/skills/<name>/SKILL.md` entry."""
        local(request)
        if service is None:
            raise HTTPException(status_code=503, detail="brain unavailable")
        try:
            entry = service.skills.save_skill(
                body.name, body.description, body.body, scripts=body.scripts
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "skill": entry.to_dict()}

    @router.delete("/skills/{name}")
    def delete_skill(request: Request, name: str) -> dict[str, object]:
        local(request)
        if service is None:
            raise HTTPException(status_code=503, detail="brain unavailable")
        try:
            removed = service.skills.delete_skill(name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail="skill not found")
        return {"ok": True, "deleted": name}

    @router.get("/presence")
    def presence_status(request: Request) -> dict[str, object]:
        """Read-only camera presence status (never captures raw frames to disk)."""
        local(request)
        if service is None or service.presence is None:
            return PresenceMonitor.from_env().snapshot().to_dict()
        return service.presence.snapshot().to_dict()

    @router.post("/presence/check")
    async def presence_check(request: Request) -> dict[str, object]:
        """Trigger one on-demand camera presence probe."""
        local(request)
        monitor = (
            service.presence
            if service is not None and service.presence is not None
            else PresenceMonitor.from_env()
        )
        snap = await asyncio.to_thread(monitor.sample_once)
        return snap.to_dict()

    @router.get("/gestures")
    def gestures_status(request: Request) -> dict[str, object]:
        """Read-only status of the 0-AI local webcam hand-gesture controller."""
        local(request)
        ctrl = (
            service.gestures
            if service is not None and service.gestures is not None
            else GestureController()
        )
        return {
            **ctrl.status().to_dict(),
            "actions": {k: {"action": v[0], "label": v[1]} for k, v in GESTURE_ACTIONS.items()},
        }

    @router.post("/gestures/toggle")
    async def gestures_toggle(request: Request, body: GestureToggleBody) -> dict[str, object]:
        """Turn the 0-AI local webcam hand-gesture controller ON or OFF (releases camera on OFF)."""
        local(request)
        if service is None:
            raise HTTPException(status_code=503, detail="brain unavailable")
        if service.gestures is None:
            service.gestures = GestureController()
        ctrl = service.gestures
        status = await asyncio.to_thread(ctrl.start if body.enabled else ctrl.stop)
        return status.to_dict()

    from siro.brain.os_control import register_os_routes

    register_os_routes(router)
    return router
