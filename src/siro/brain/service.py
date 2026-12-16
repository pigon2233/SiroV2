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
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from siro.adapters.models.claude_resident import resident_enabled
from siro.brain import telemetry, workspace
from siro.brain.chat import ClaudeChatModel, route_is_claude
from siro.brain.runner import BrainResult, BrainRunner, seed_workspace
from siro.ports.models import LanguageModel, ToolDefinition
from siro.services.tools.claude import claude_binary

FLAG = "SIRO_BRAIN"
TOOL = "brain.task"
LABEL = "交給大腦處理"
PENDING_SECONDS = 1800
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
    "呼叫後只要簡短告訴主人「交給大腦了」，不要編造結果。",
    {
        "type": "object",
        "properties": {"task": {"type": "string", "minLength": 2, "maxLength": MAX_TASK}},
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
    def __init__(self, runner: BrainRunner, extra: Sequence[BrainRunner] = ()) -> None:
        self.runner = runner  # slot 0: the heartbeat and the chat route use this one
        self.runners = [runner, *extra]
        self.deliver: Deliver | None = None  # set by the gateway once the controller exists
        self.pending_question: tuple[str, float] | None = None
        self._asker: BrainRunner | None = None  # the worker whose session asked the question
        self._tasks: set[asyncio.Task[None]] = set()
        self._jobs: dict[asyncio.Task[None], dict[str, object]] = {}  # what each one is doing
        self._reserved: set[BrainRunner] = set()
        self._freed = asyncio.Event()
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
        _SERVICE = cls(runners[0], runners[1:])
        return _SERVICE

    # ---- tool ----

    def definitions(self) -> dict[str, ToolDefinition]:
        return {TOOL: DEFINITION}

    def handlers(self) -> dict[str, Callable[[dict[str, object]], Awaitable[object]]]:
        return {TOOL: self.task_tool}

    async def task_tool(self, arguments: dict[str, object]) -> dict[str, object]:
        task = arguments.get("task")
        if not isinstance(task, str) or not 2 <= len(task.strip()) <= MAX_TASK:
            raise ValueError("brain.task requires a task of 2-2000 characters")
        if not any(runner.available() for runner in self.runners):
            raise RuntimeError("brain unavailable")
        if len(self._tasks) >= MAX_QUEUE:
            return {
                "status": "busy",
                "reply_with": "大腦手上的事已經排滿了，等它做完一件我再幫你交辦。",
            }
        queued = len(self._tasks) >= len(self.runners) or self._free() is None
        self.start(task.strip())
        return {
            "status": "queued" if queued else "started",
            "position": len(self._tasks),
            "reply_with": "好，我交給大腦去做了，做完再告訴你。",
            "note": "已在背景交給大腦處理；結果會由系統主動通知主人，現在不要編造結果。",
        }

    def start(self, task: str) -> asyncio.Task[None]:
        info: dict[str, object] = {"task": task[:200], "state": "queued", "since": time.time()}
        job = asyncio.create_task(self._work(task, info), name="siro-brain-task")
        self._tasks.add(job)
        self._jobs[job] = info
        job.add_done_callback(self._tasks.discard)
        job.add_done_callback(lambda done: self._jobs.pop(done, None))
        return job

    def _answering(self) -> bool:
        pending = self.pending_question
        return pending is not None and time.time() - pending[1] <= PENDING_SECONDS

    def _prompt(self, task: str) -> str:
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %A")
        answering = self._answering()
        pending, self.pending_question = self.pending_question, None
        os_hint = (
            "\n（SIRO OS 本機控制 API，免 token："
            "視窗/開程式 POST /v1/brain/os/command "
            '{"action":"launch|focus_home|focus_window|'
            'split_side_by_side|close_window|sway_cmd","target":"..."}；'
            "查視窗 GET /v1/brain/os/windows；"
            '投射卡片 POST /v1/brain/os/projections {"title":"...","body":"..."}；'
            '音量/電源 GET|POST /v1/brain/os/system {"action":"...","value":"..."}；'
            '3D姿態 POST /v1/brain/os/avatar {"pose":"...","caption":"..."}）'
        )
        if answering and pending is not None:
            return f"[{now}] 主人回答了你剛才的問題（{pending[0]}）：{task}{os_hint}"
        return f"[{now}] 主人透過 SIRO 交辦：{task}{os_hint}"

    def _free(self, preferred: BrainRunner | None = None) -> BrainRunner | None:
        for runner in [preferred] if preferred is not None else self.runners:
            if runner not in self._reserved and not runner.busy and runner.available():
                return runner
        return None

    async def _acquire(self) -> BrainRunner:
        """A free worker; an owner's answer goes back to the session that asked."""
        preferred = self._asker if self._answering() else None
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

    async def run(self, task: str, runner: BrainRunner | None = None) -> BrainResult:
        runner = runner or self.runner
        result = await runner.run(self._prompt(task))
        if result.kind == "needs_owner":
            self.pending_question = (result.question, time.time())
            self._asker = runner
        return result

    async def _work(self, task: str, info: dict[str, object] | None = None) -> None:
        try:
            runner = await self._acquire()
            if info is not None:
                info.update(state="running", since=time.time(), worker=runner.source)
            try:
                result = await self.run(task, runner)
            finally:
                self._release(runner)
            _tell_resident(task, result)
            line = self.describe(result)
            if self.deliver is not None:
                await self.deliver(line[0], line[1], line[2])
        except Exception:  # a failed delivery must not take the gateway down
            log.warning("brain task failed", exc_info=True)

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
            **chat_status,
            "pending_question": self.pending_question[0] if self.pending_question else None,
        }


class TaskBody(BaseModel):
    task: str = Field(min_length=2, max_length=MAX_TASK)
    wait: bool = False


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
        }

    @router.post("/task")
    async def task(request: Request, body: TaskBody) -> dict[str, object]:
        """Test hook: hand the brain a task. `wait` returns its result instead of delivering it."""
        local(request)
        if service is None or not service.runner.available():
            raise HTTPException(status_code=503, detail="brain unavailable")
        if body.wait:
            result = await service.run(body.task)
            return {
                "kind": result.kind,
                "text": result.text,
                "question": result.question,
                "duration_s": result.duration,
                "cost_usd": result.cost_usd,
                "detail": result.detail,
            }
        return await service.task_tool({"task": body.task})

    from siro.brain.os_control import register_os_routes

    register_os_routes(router)
    return router
