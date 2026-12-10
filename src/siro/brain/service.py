# ruff: noqa: RUF001
"""SIRO = body, Claude = brain: the ``brain.task`` tool, background delivery and shared memory."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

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
MAX_QUEUE = 3  # tasks waiting or running in the background at once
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
    def __init__(self, runner: BrainRunner) -> None:
        self.runner = runner
        self.deliver: Deliver | None = None  # set by the gateway once the controller exists
        self.pending_question: tuple[str, float] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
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
        _SERVICE = cls(BrainRunner(root, data_dir, values))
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
        if not self.runner.available():
            raise RuntimeError("brain unavailable")
        if len(self._tasks) >= MAX_QUEUE:
            return {
                "status": "busy",
                "reply_with": "大腦手上的事已經排滿了，等它做完一件我再幫你交辦。",
            }
        queued = self.runner.busy or bool(self._tasks)
        self.start(task.strip())
        return {
            "status": "queued" if queued else "started",
            "position": len(self._tasks),
            "reply_with": "好，我交給大腦去做了，做完再告訴你。",
            "note": "已在背景交給大腦處理；結果會由系統主動通知主人，現在不要編造結果。",
        }

    def start(self, task: str) -> asyncio.Task[None]:
        job = asyncio.create_task(self._work(task), name="siro-brain-task")
        self._tasks.add(job)
        job.add_done_callback(self._tasks.discard)
        return job

    def _prompt(self, task: str) -> str:
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %A")
        pending, self.pending_question = self.pending_question, None
        if pending is not None and time.time() - pending[1] <= PENDING_SECONDS:
            return f"[{now}] 主人回答了你剛才的問題（{pending[0]}）：{task}"
        return f"[{now}] 主人透過 SIRO 交辦：{task}"

    async def run(self, task: str) -> BrainResult:
        result = await self.runner.run(self._prompt(task))
        if result.kind == "needs_owner":
            self.pending_question = (result.question, time.time())
        return result

    async def _work(self, task: str) -> None:
        try:
            result = await self.run(task)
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
        return {
            "enabled": True,
            **self.runner.status(),
            **(self.chat.status() if self.chat else {"chat_route": "local"}),
            "pending_question": self.pending_question[0] if self.pending_question else None,
        }


class TaskBody(BaseModel):
    task: str = Field(min_length=2, max_length=MAX_TASK)
    wait: bool = False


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

    return router
