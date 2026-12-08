# ruff: noqa: RUF001
"""The ``computer.use`` chat tool: SIRO decides herself to operate an ordinary app."""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from siro.host import hands_enabled
from siro.ports.models import ToolDefinition
from siro.services.hands.agent import HandsAgent, JsonChat
from siro.services.hands.client import HandsClient, binary_from_env

FLAG = "SIRO_HANDS"
MODEL_ENV = "SIRO_HANDS_MODEL"  # defaults to the chat model SIRO_OLLAMA_MODEL
COMPUTER_USE = "computer.use"
LABELS = {COMPUTER_USE: "操作電腦上的程式"}
TIMEOUT_SECONDS = 120
LOG_NAME = "hands-runs.jsonl"
PENDING_SECONDS = 600
_YES = re.compile(
    r"^\s*(好|好啊|好的|可以|按吧|按|確定|同意|沒問題|做吧|ok|yes|はい)\s*[!！。.]*\s*$", re.I
)
_NO = re.compile(r"不要|別按|取消|算了|不用|やめ|no\b", re.I)

DEFINITION = ToolDefinition(
    COMPUTER_USE,
    "操作電腦上的一般程式：開程式、資料夾或網址，按按鈕和選單，在欄位輸入文字，按鍵。"
    "使用者要你在電腦上做事（例如打開記事本寫字、打開某個資料夾、開網頁搜尋）時直接呼叫，"
    "goal 用一句話寫要完成的事。主人回答你剛才問的操作要不要做時也呼叫，goal 填主人的回答。"
    "不要先詢問許可：刪除、送出、付款這類動作系統會自己停下來問主人。做完會回報結果。",
    {
        "type": "object",
        "properties": {"goal": {"type": "string", "minLength": 1, "maxLength": 500}},
        "required": ["goal"],
        "additionalProperties": False,
    },
)


class HandsTool:
    def __init__(self, agent: HandsAgent) -> None:
        self.agent = agent
        self._busy = asyncio.Lock()

    def definitions(self) -> dict[str, ToolDefinition]:
        return {COMPUTER_USE: DEFINITION}

    def handlers(self) -> dict[str, Callable[[dict[str, object]], Awaitable[Any]]]:
        return {COMPUTER_USE: self.use}

    async def use(self, arguments: dict[str, object]) -> object:
        goal = arguments.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("computer.use requires a goal")
        goal = goal.strip()[:500]
        if self._busy.locked():
            raise RuntimeError("SIRO is already operating the computer")
        async with self._busy:
            pending = self.agent.pending
            if pending is not None and time.time() - pending.asked_at > PENDING_SECONDS:
                pending = self.agent.pending = None
            if pending is not None and _NO.search(goal):
                self.agent.pending = None
                return {"status": "cancelled", "reply_with": "好，那一步我不做了。"}
            if pending is not None and (_YES.match(goal) or pending.name in goal):
                self.agent.pending = None
                result = await self.agent.run(pending.goal, approved=pending)
            else:
                self.agent.pending = None
                result = await self.agent.run(goal)
        value = result.as_dict()
        value["reply_with"] = result.say
        return value


def from_env(
    data_dir: Path,
    decide: JsonChat | None = None,
    env: Mapping[str, str] | None = None,
) -> HandsTool | None:
    """None when switched off, the helper is not built, or no local model is configured."""
    values = os.environ if env is None else env
    if not hands_enabled(values):
        return None
    client = HandsClient(binary_from_env(values))
    if not client.available:
        return None
    if decide is None:
        model = values.get(MODEL_ENV) or values.get("SIRO_OLLAMA_MODEL")
        if not model:
            return None
        from siro.evolve.http import genome_decider

        decide = genome_decider(data_dir, model, values)
    from siro.evolve import genome
    from siro.evolve.traces import TraceRecorder

    return HandsTool(
        HandsAgent(
            client,
            decide,
            log_path=data_dir / LOG_NAME,
            genome_loader=lambda: genome.load(data_dir),
            trace=TraceRecorder.from_env(data_dir, values),
        )
    )
