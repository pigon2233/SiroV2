# ruff: noqa: RUF001
"""Nightly capability exam: SIRO's own hands do fixed tasks, code (not the model) checks them."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from siro.evolve.gaps import evolve_dir, exam_history
from siro.evolve.traces import TraceRecorder
from siro.services.hands.agent import HandsAgent, JsonChat
from siro.services.hands.client import HandsClient, HandsError

IDLE_ENV = "SIRO_EXAM_IDLE_MIN"
HOURS_ENV = "SIRO_EXAM_HOURS"
DISCARD = re.compile("保存しない|Don't save|保存しない\\(N\\)|不要儲存|不儲存", re.I)
CLOSE_ATTEMPTS = 3

Check = Callable[["Context"], Awaitable[bool]]


@dataclass
class Context:
    client: Any
    token: str
    before: set[int]


@dataclass
class Task:
    name: str
    goal: Callable[[str], str]
    check: Check


async def _windows(client: Any) -> list[dict[str, Any]]:
    return list((await client.request("windows"))["windows"])


async def _new_windows(ctx: Context) -> list[dict[str, Any]]:
    return [w for w in await _windows(ctx.client) if w["hwnd"] not in ctx.before]


async def _check_notepad(ctx: Context) -> bool:
    for window in await _windows(ctx.client):
        if str(window.get("process", "")).lower() != "notepad.exe":
            continue
        tree = await ctx.client.request("tree", hwnd=window["hwnd"], max=600)
        if any(ctx.token in str(e.get("value") or "") for e in tree.get("elements", [])):
            return True
    return False


async def _check_explorer(ctx: Context) -> bool:
    return any(
        str(w.get("process", "")).lower() == "explorer.exe" and "C:" in str(w.get("title", ""))
        for w in await _new_windows(ctx)
    )


async def _check_browser(ctx: Context) -> bool:
    return any("Example Domain" in str(w.get("title", "")) for w in await _windows(ctx.client))


TASKS = (
    Task(
        "notepad_type",
        lambda token: f"打開一個新的記事本視窗，輸入「SIRO 體檢 {token}」",
        _check_notepad,
    ),
    Task("explorer_c", lambda _: "用檔案總管打開 C 槽", _check_explorer),
    Task("browser_url", lambda _: "用瀏覽器打開 https://example.com", _check_browser),
)


async def _press_discard(client: Any, ctx_before: set[int]) -> bool:
    """Invoke a "don't save" button in any window that was not there before the task."""
    for window in await _windows(client):
        if window["hwnd"] in ctx_before:
            continue
        tree = await client.request("tree", hwnd=window["hwnd"], max=300)
        for element in tree.get("elements", []):
            if "invoke" in (element.get("actions") or []) and DISCARD.search(
                str(element.get("name", ""))
            ):
                await client.request("invoke", id=element["id"])
                return True
    return False


async def close_new_windows(client: Any, before: set[int], settle: float = 0.8) -> int:
    """Close only windows opened since ``before``; always discard, never save."""
    closed = 0
    for window in await _new_windows(Context(client, "", before)):
        hwnd = window["hwnd"]
        for _ in range(CLOSE_ATTEMPTS):
            try:
                await client.request("focus", hwnd=hwnd)
                await client.request("key", keys="alt+f4")
                await asyncio.sleep(settle)
                await _press_discard(client, before)
                await asyncio.sleep(settle)
            except HandsError:
                break
            if all(w["hwnd"] != hwnd for w in await _windows(client)):
                closed += 1
                break
    return closed


async def run_task(
    task: Task,
    client: Any,
    decide: JsonChat,
    *,
    max_steps: int = 15,
    time_limit: float = 90.0,
    genome_loader: Callable[[], Any] | None = None,
    trace: TraceRecorder | None = None,
) -> dict[str, Any]:
    token = f"{random.randint(0, 9999):04d}"
    before = {w["hwnd"] for w in await _windows(client)}
    agent = HandsAgent(
        client,
        decide,
        max_steps=max_steps,
        time_limit=time_limit,
        genome_loader=genome_loader,
        trace=trace,
    )
    started = time.monotonic()
    try:
        result = await agent.run(task.goal(token))
        try:
            passed = await task.check(Context(client, token, before))
        except HandsError:
            passed = False
        if trace is not None:
            trace.label(agent.last_run_id, passed, "exam", task=task.name)
        record = {
            "name": task.name,
            "run_id": agent.last_run_id,
            "passed": passed,
            "status": result.status,
            "steps": len(result.steps),
            "seconds": round(time.monotonic() - started, 1),
            "say": result.say[:200],
            "trace": [
                f"{s.action} {s.detail[:60]} {'成功' if s.ok else '失敗'} {s.note[:80]}".strip()
                for s in result.steps[-8:]
            ],
        }
    finally:
        with contextlib.suppress(HandsError):
            await close_new_windows(client, before)
    return record


async def run_exam(
    client: Any,
    decide: JsonChat,
    data_dir: Path,
    *,
    tasks: tuple[Task, ...] = TASKS,
    today: str | None = None,
    candidate: bool = False,
    **options: Any,
) -> dict[str, Any]:
    options.setdefault("trace", TraceRecorder.from_env(data_dir))
    results = [await run_task(task, client, decide, **options) for task in tasks]
    report = {
        "date": today or datetime.now().date().isoformat(),
        "tasks": results,
        "score": round(sum(1 for r in results if r["passed"]) / max(len(results), 1), 3),
    }
    if candidate:
        report["candidate"] = True  # an evolve trial: not part of the daily trend
    target = evolve_dir(data_dir) / "exam-history.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(report, ensure_ascii=False) + "\n")
    return report


def in_hours(now: datetime, spec: str) -> bool:
    """``"2-6"`` means 02:00 up to 06:00; a wrapped spec like ``"22-6"`` also works."""
    try:
        start, end = (int(part) for part in spec.split("-", 1))
    except ValueError:
        return False
    return start <= now.hour < end if start <= end else now.hour >= start or now.hour < end


def ran_today(data_dir: Path, now: datetime) -> bool:
    return any(r.get("date") == now.date().isoformat() for r in exam_history(data_dir))


async def gate_open(
    client: HandsClient | Any, data_dir: Path, now: datetime, env: dict[str, str] | None = None
) -> bool:
    values = os.environ if env is None else env
    if ran_today(data_dir, now) or not in_hours(now, values.get(HOURS_ENV, "2-6")):
        return False
    try:
        idle = float((await client.request("idle"))["idle_seconds"])
    except (HandsError, KeyError, ValueError):
        return False
    return idle >= float(values.get(IDLE_ENV, "20")) * 60


async def run_with_own_client(
    binary: Path, decide: JsonChat, data_dir: Path, **options: Any
) -> dict[str, Any]:
    client = HandsClient(binary)
    try:
        return await run_exam(client, decide, data_dir, **options)
    finally:
        await client.close()
