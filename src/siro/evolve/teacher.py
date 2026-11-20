# ruff: noqa: RUF001
"""Teacher data (stage E8a): for steps of failed exam runs, Claude says what the right move was.

The small local model sees the exact system prompt and screen it saw at the time; the answer is
checked against the action schema and against the screen (ids and windows must exist) before it
is kept. Output: ``train/hands-teacher.jsonl`` with ``source = "teacher"``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from siro.evolve import traces
from siro.services.hands.agent import ACTIONS

log = logging.getLogger(__name__)
Ask = Callable[[str], Awaitable[str]]
PER_RUN = 4
PER_NIGHT = 10
PROMPT_LIMIT = 13000
NEEDS = {
    "launch": ("target",),
    "focus": ("hwnd",),
    "invoke": ("id",),
    "set_text": ("id", "text"),
    "key": ("keys",),
}
INT_FIELDS = ("hwnd", "id")
STR_FIELDS = ("thought", "target", "text", "keys", "say")


def validate_action(value: object, user: str = "") -> dict[str, Any] | None:
    """The action object if it fits the hands schema and the screen shown in ``user``."""
    if not isinstance(value, dict) or value.get("action") not in ACTIONS:
        return None
    if not isinstance(value.get("thought"), str) or not value["thought"].strip():
        return None
    for key in STR_FIELDS:
        if key in value and not isinstance(value[key], str):
            return None
    for key in INT_FIELDS:
        if key in value and (not isinstance(value[key], int) or isinstance(value[key], bool)):
            return None
    allowed = {"thought", "action", *INT_FIELDS, *STR_FIELDS}
    if set(value) - allowed:
        return None
    action = str(value["action"])
    for key in NEEDS.get(action, ()):
        if value.get(key) in (None, ""):
            return None
    if action in {"ask_owner", "give_up", "done"} and not str(value.get("say", "")).strip():
        return None
    if user:
        if action in {"invoke", "set_text"} and f"[{value['id']}]" not in user:
            return None
        if action == "focus" and str(value["hwnd"]) not in user:
            return None
    return value


def parse_action(answer: str, user: str = "") -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", answer, re.S)
    if match is None:
        return None
    try:
        return validate_action(json.loads(match.group(0)), user)
    except ValueError:
        return None


def build_prompt(system: str, user: str, response: str) -> str:
    head = (
        "你是 SIRO「雙手」的老師。下面是給小模型的 system 提示和它當時看到的畫面；"
        "它這一步做錯或沒有效果。請給出正確的下一步。"
        "只輸出一個 JSON 物件，欄位：thought（一句話判斷）、action，以及該動作需要的 "
        "target/hwnd/id/text/keys/say。編號和視窗只能用畫面裡出現的。不要輸出 JSON 以外的文字。\n"
    )
    tail = f"\n\n【小模型當時的回答】\n{response[:600]}"
    room = PROMPT_LIMIT - len(head) - len(tail) - 40
    body = f"【system】\n{system}\n\n【畫面與目標】\n{user}"
    if len(body) > room:  # keep the end: the current screen matters most
        body = body[:1500] + "\n…\n" + body[-(room - 1510) :]
    return head + body + tail


def _bad_steps(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    valid = [r for r in rows if r.get("valid")]
    bad = [r for r in valid if r.get("step_ok") is False or r.get("changed") is False]
    return (bad or valid[-PER_RUN:])[:PER_RUN]


async def collect(
    data: Path,
    report: dict[str, Any],
    ask: Ask,
    *,
    per_night: int = PER_NIGHT,
) -> list[dict[str, Any]]:
    """Teacher examples for the failed exam runs in ``report``. Never raises for one bad answer."""
    failed = [
        t["run_id"] for t in report.get("tasks", []) if not t.get("passed") and t.get("run_id")
    ]
    if not failed:
        return []
    decisions = traces.read_all(data, traces.DECISIONS)
    target = traces.train_dir(data) / traces.TEACHER
    seen = {(r.get("run_id"), r.get("step")) for r in traces.read_jsonl(target)}
    made: list[dict[str, Any]] = []
    for run_id in failed:
        rows = [r for r in decisions if r.get("run_id") == run_id]
        for row in _bad_steps(sorted(rows, key=lambda r: int(r.get("step", 0)))):
            if len(made) >= per_night:
                break
            if (run_id, row["step"]) in seen:
                continue
            try:
                answer = await ask(build_prompt(row["system"], row["user"], str(row["response"])))
            except Exception:
                log.info("teacher unavailable", exc_info=True)
                return made
            action = parse_action(answer, str(row["user"]))
            if action is None:
                continue
            made.append(
                {
                    "run_id": run_id,
                    "step": row["step"],
                    "system": row["system"],
                    "user": row["user"],
                    "assistant": json.dumps(action, ensure_ascii=False),
                    "source": "teacher",
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
    if made:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in made))
    return made
