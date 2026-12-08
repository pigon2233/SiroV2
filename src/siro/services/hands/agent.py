# ruff: noqa: RUF001
"""One computer task: observe -> decide -> safety -> act -> verify, repeated until done."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from siro.evolve import genome as genome_module
from siro.evolve.traces import TraceRecorder, chat_verified
from siro.services.hands import observe, safety
from siro.services.hands.client import HandsClient, HandsError

JsonChat = Callable[[str, str, Mapping[str, Any], int], Awaitable[str]]
MAX_STEPS = 15
TIME_LIMIT = 90.0
STUCK_LIMIT = 3
SETTLE = 0.5
log = logging.getLogger(__name__)

ACTIONS = ("launch", "focus", "invoke", "set_text", "key", "wait", "done", "ask_owner", "give_up")
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thought": {"type": "string"},
        "action": {"type": "string", "enum": list(ACTIONS)},
        "target": {"type": "string"},
        "hwnd": {"type": "integer"},
        "id": {"type": "integer"},
        "text": {"type": "string"},
        "keys": {"type": "string"},
        "say": {"type": "string"},
    },
    "required": ["thought", "action"],
}
SYSTEM = (
    "你是 SIRO 的雙手，在主人的 Windows 電腦上一步一步完成目標。你看到的不是截圖，而是視窗清單"
    "和前景視窗的介面元件（[編號] 角色「名稱」值 {可做的動作}）。每次只輸出一個動作的 JSON：\n"
    "- launch：target 填程式名、資料夾路徑或網址（例如 notepad、explorer、C:\\、https://...）\n"
    "- focus：hwnd 填要切到前景的視窗\n"
    "- invoke：id 填元件編號（按按鈕、開選單、選分頁、勾選）\n"
    "- set_text：id 填有 set_text 的元件，text 填要輸入的完整內容\n"
    "- key：keys 填按鍵，例如 enter、ctrl+s、esc、tab、down\n"
    "- wait：程式還在開啟或載入時等一下\n"
    "- done：畫面已經證明目標完成；say 用一句話告訴主人結果\n"
    "- ask_owner：需要主人決定或資訊不足；say 寫要問的話\n"
    "- give_up：做不到；say 寫原因\n"
    "規則：編號只能用「現在畫面」裡出現的；搜尋框或網址列輸入後通常要 key enter；"
    "不要輸入密碼；同一個動作沒效果不要一直重複，換方法；thought 用一句話寫你的判斷。"
    "主人的 Windows 介面可能是日文。"
)
NEEDS_OWNER_TEXT = "這一步是「{label}」，做了可能收不回來。要我按下去嗎？"


@dataclass
class Step:
    action: str
    detail: str
    ok: bool
    changed: bool | None
    note: str = ""


@dataclass
class Pending:
    goal: str
    hwnd: int
    role: str
    name: str
    asked_at: float = field(default_factory=time.time)


@dataclass
class RunResult:
    goal: str
    status: str  # done | needs_owner | asked | gave_up | stuck | step_limit | time_limit | error
    say: str
    steps: list[Step]
    seconds: float

    def as_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["steps"] = value["steps"][-8:]
        return value


class HandsAgent:
    def __init__(
        self,
        client: HandsClient,
        decide: JsonChat,
        *,
        log_path: Path | None = None,
        max_steps: int = MAX_STEPS,
        time_limit: float = TIME_LIMIT,
        settle: float = SETTLE,
        genome_loader: Callable[[], genome_module.Genome] | None = None,
        trace: TraceRecorder | None = None,
    ) -> None:
        self._client = client
        self._decide = decide
        self._log_path = log_path
        self._max_steps = max_steps
        self._time_limit = time_limit
        self._settle = settle
        self._genome_loader = genome_loader
        self._genome = genome_module.Genome()
        self._trace = trace
        self.last_run_id = self._run_id = ""
        self.pending: Pending | None = None

    async def run(self, goal: str, *, approved: Pending | None = None) -> RunResult:
        started = time.monotonic()
        steps: list[Step] = []
        result: RunResult | None = None
        self._genome = self._load_genome()
        self.last_run_id = self._run_id = str(uuid4())
        try:
            if approved is not None:
                steps.append(await self._do_approved(approved))
            result = await self._loop(goal, steps, started)
        except HandsError as error:
            result = RunResult(goal, "error", f"電腦操作工具出錯：{error}", steps, 0.0)
        result.seconds = round(time.monotonic() - started, 1)
        if self._trace is not None:
            self._trace.end(self._run_id, result.status, chat_verified(result.status, result.steps))
        self._log(result)
        return result

    async def _loop(self, goal: str, steps: list[Step], started: float) -> RunResult:
        stuck = 0
        while True:
            if len(steps) >= self._max_steps:
                return RunResult(goal, "step_limit", "步數用完了，還沒完成。", steps, 0.0)
            if time.monotonic() - started > self._time_limit:
                return RunResult(goal, "time_limit", "花太久了，先停下來。", steps, 0.0)
            windows = (await self._client.request("windows"))["windows"]
            tree = await self._client.request("tree", max=400)
            blocked = safety.window_blocked(
                str(tree.get("process", "")), str(tree.get("title", ""))
            )
            view = (
                observe.windows_text(windows)
                + "\n\n"
                + ("前景視窗受保護，不能讀取內容。" if blocked else observe.tree_text(tree))
            )
            decision = await self._ask(goal, steps, view, windows)
            if decision is None:
                steps.append(Step("invalid", "", False, None, "模型沒有給出有效動作"))
                stuck += 1
                if stuck >= STUCK_LIMIT:
                    return RunResult(goal, "stuck", "我想不出下一步該怎麼做。", steps, 0.0)
                continue
            action = decision["action"]
            say = str(decision.get("say") or "").strip()
            if action == "done":
                return RunResult(goal, "done", say or "完成了。", steps, 0.0)
            if action == "ask_owner":
                return RunResult(goal, "asked", say or "這裡需要你決定。", steps, 0.0)
            if action == "give_up":
                return RunResult(goal, "gave_up", say or "這個我做不到。", steps, 0.0)
            if blocked and action in {"invoke", "set_text", "key"}:
                steps.append(Step(action, "", False, None, blocked))
                return RunResult(goal, "stuck", "前景是受保護的視窗，我不能操作它。", steps, 0.0)
            refusal = self._needs_owner(goal, action, decision, tree)
            if refusal is not None:
                return RunResult(goal, "needs_owner", refusal, steps, 0.0)
            step = await self._act(action, decision, tree)
            if step.ok and action != "wait":
                await asyncio.sleep(self._settle)
                after = await self._client.request("tree", max=400)
                step.changed = observe.signature(after) != observe.signature(tree)
            steps.append(step)
            if self._trace is not None:
                self._trace.outcome(self._run_id, len(steps) - 1, step.ok, step.changed)
            stuck = 0 if step.ok and step.changed is not False else stuck + 1
            if stuck >= STUCK_LIMIT:
                return RunResult(goal, "stuck", "試了幾次畫面都沒反應，我先停下來。", steps, 0.0)

    def _load_genome(self) -> genome_module.Genome:
        if self._genome_loader is None:
            return genome_module.Genome()
        try:
            return self._genome_loader()
        except Exception:  # a broken genome must never stop her hands
            log.warning("hands genome unavailable", exc_info=True)
            return genome_module.Genome()

    async def _ask(
        self,
        goal: str,
        steps: list[Step],
        view: str,
        windows: list[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        history = "\n".join(
            f"第{i}步 {s.action} {s.detail} → {'成功' if s.ok else '失敗'}"
            + ("" if s.changed is None else ("，畫面有變化" if s.changed else "，畫面沒變"))
            + (f"（{s.note}）" if s.note else "")
            for i, s in enumerate(steps[-6:], start=max(1, len(steps) - 5))
        )
        user = f"目標：{goal}\n\n做過的步驟：\n{history or '(還沒有)'}\n\n現在畫面：\n{view}"
        try:
            processes = {str(w.get("process", "")) for w in windows or []}
            system = SYSTEM + genome_module.section(self._genome, processes)
            raw = await self._decide(system, user, SCHEMA, 300)
            value = json.loads(raw)
        except Exception as error:  # a bad model answer is one invalid step, not a crash
            log.info("hands decision unavailable: %s", type(error).__name__)
            return None
        valid = isinstance(value, dict) and value.get("action") in ACTIONS
        if self._trace is not None:
            self._trace.decision(self._run_id, len(steps), system, user, raw, valid=valid)
        return value if valid else None

    def _element(self, tree: Mapping[str, Any], element_id: object) -> Mapping[str, Any] | None:
        if not isinstance(element_id, int):
            return None
        for element in tree.get("elements", []):
            if isinstance(element, Mapping) and element.get("id") == element_id:
                return element
        return None

    def _needs_owner(
        self, goal: str, action: str, decision: Mapping[str, Any], tree: Mapping[str, Any]
    ) -> str | None:
        label = ""
        if action == "invoke":
            element = self._element(tree, decision.get("id"))
            if element is not None and safety.risky_label(str(element.get("name", ""))):
                label = str(element.get("name"))
                self.pending = Pending(
                    goal, int(tree.get("hwnd", 0)), str(element.get("role")), label
                )
        elif action == "key" and safety.risky_keys(str(decision.get("keys", ""))):
            label = str(decision.get("keys"))
            self.pending = None  # a key combo is never replayed later; she re-plans instead
        return NEEDS_OWNER_TEXT.format(label=label) if label else None

    async def _act(self, action: str, decision: Mapping[str, Any], tree: Mapping[str, Any]) -> Step:
        try:
            if action == "launch":
                target = str(
                    decision.get("target") or decision.get("text") or decision.get("say") or ""
                )
                if reason := safety.launch_refused(target):
                    if not target.strip():
                        reason = "launch 需要 target"
                    return Step(action, target, False, None, reason)
                await self._client.request("launch", target=target)
                await asyncio.sleep(1.5)
                return Step(action, target, True, None)
            if action == "focus":
                hwnd = decision.get("hwnd")
                if not isinstance(hwnd, int):
                    return Step(action, "", False, None, "focus 需要 hwnd")
                reply = await self._client.request("focus", hwnd=hwnd)
                return Step(action, str(hwnd), bool(reply.get("foreground")), None)
            if action == "wait":
                await asyncio.sleep(1.5)
                return Step(action, "", True, None)
            if action == "key":
                keys = str(decision.get("keys", ""))
                await self._client.request("key", keys=keys)
                return Step(action, keys, True, None)
            element = self._element(tree, decision.get("id"))
            if element is None:
                return Step(action, str(decision.get("id")), False, None, "畫面上沒有這個編號")
            label = f"[{element['id']}]「{element.get('name', '')}」"
            if action == "invoke":
                reply = await self._client.request("invoke", id=element["id"])
                return Step(action, label, True, None, str(reply.get("done", "")))
            text = str(decision.get("text", ""))
            if reason := safety.text_refused(text):
                return Step(action, label, False, None, reason)
            await self._client.request("set_text", id=element["id"], text=text)
            return Step(action, f"{label} ← 「{text[:40]}」", True, None)
        except HandsError as error:
            return Step(action, "", False, None, str(error)[:120])

    async def _do_approved(self, pending: Pending) -> Step:
        tree = await self._client.request("tree", hwnd=pending.hwnd, max=400)
        for element in tree.get("elements", []):
            if element.get("role") == pending.role and element.get("name") == pending.name:
                await self._client.request("invoke", id=element["id"])
                return Step("invoke", f"「{pending.name}」（主人同意）", True, None)
        return Step(
            "invoke", f"「{pending.name}」", False, None, "主人同意了，但按鈕已經不在畫面上"
        )

    def _log(self, result: RunResult) -> None:
        if self._log_path is None:
            return
        record = {"at": datetime.now(UTC).isoformat(timespec="seconds"), **asdict(result)}
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            log.warning("could not write hands run log")
