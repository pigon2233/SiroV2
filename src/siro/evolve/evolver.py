# ruff: noqa: RUF001
"""Nightly self-evolution (stage E4): Claude proposes genome mutations, the exam decides.

Only the hands genome (``genome/hands.json``) can change. Every candidate is scored by the
same exam as the baseline; a worse or equal-and-not-clearly-cheaper candidate is reverted
from the pre-evolve snapshot. The next night's exam acts as a canary for an adopted change.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from siro.evolve import gaps, genome, teacher
from siro.self_versions.store import DIR_NAME, SelfVersions, constitution_path
from siro.services.tools.claude import ask_claude, claude_model

FLAG = "SIRO_EVOLVE"
IDLE_MIN_SECONDS = 300.0
MAX_ROUNDS = 2
CHEAPER = 0.8  # "clearly lower" steps or seconds: at most 80% of the baseline
CANARY_DROP = 0.333  # a third of the exam
HANDS_RUNS = "hands-runs.jsonl"
GROWTH = "growth.jsonl"
PROMPT_LIMIT = 14000
log = logging.getLogger(__name__)

RunExam = Callable[[], Awaitable[dict[str, Any]]]
Ask = Callable[[str], Awaitable[str]]
IdleCheck = Callable[[], Awaitable[bool]]

INSTRUCTIONS = (
    "你是 SIRO 的進化顧問。SIRO 用「雙手」操作 Windows 電腦，每晚做一份固定考試。"
    "考試沒有全對。請根據失敗的記錄，替她的「基因」（只是給模型看的經驗文字）提出最多 3 個小變更，"
    "讓下次考試更容易成功。\n"
    "只能輸出一個 JSON 物件，格式：\n"
    '{"mutations":[{"op":"add_rule","text":"..."},{"op":"remove_rule","text":"..."},'
    '{"op":"add_hint","app":"notepad.exe","text":"..."},'
    '{"op":"remove_hint","app":"notepad.exe","text":"..."},'
    '{"op":"add_example","goal":"...","steps":["..."]}]}\n'
    "限制：每段文字 200 字以內、用繁體中文、具體可操作（例如哪個動作要填哪個欄位）。"
    "不可以修改程式、憲法或安全規則，不可以提到密碼，不可以叫她略過或不用確認收不回的動作。"
    "不要輸出 JSON 以外的文字。"
)


def growth_path(data: Path) -> Path:
    return gaps.evolve_dir(data) / GROWTH


def read_growth(data: Path) -> list[dict[str, Any]]:
    return gaps.read_jsonl(growth_path(data))


def _append_growth(data: Path, entry: dict[str, Any]) -> None:
    target = growth_path(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def evolve_enabled(env: dict[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FLAG, "1") != "0"


# ---- genome file <-> snapshot ----------------------------------------------------------
def restore_genome(data: Path, version: str) -> None:
    """Put the genome directory back exactly as in snapshot ``version`` (parts: files only)."""
    saved = data / DIR_NAME / version / "files" / genome.GENOME_DIR
    live = data / genome.GENOME_DIR
    shutil.rmtree(live, ignore_errors=True)
    if saved.is_dir():
        shutil.copytree(saved, live)


# ---- evidence --------------------------------------------------------------------------
def _failed_hands_runs(data: Path, limit: int = 20) -> list[str]:
    rows = [r for r in gaps.read_jsonl(data / HANDS_RUNS) if r.get("status") != "done"]
    lines = []
    for row in rows[-limit:]:
        steps = row.get("steps") or []
        last = steps[-1] if steps and isinstance(steps[-1], dict) else {}
        lines.append(
            f"目標「{str(row.get('goal'))[:60]}」→ {row.get('status')}；最後一步 "
            f"{last.get('action', '')} {str(last.get('detail', ''))[:40]} {last.get('note', '')}"
        )
    return lines


def _exam_traces(report: dict[str, Any]) -> list[str]:
    lines = []
    for task in report.get("tasks", []):
        if task.get("passed"):
            continue
        lines.append(
            f"考題 {task.get('name')}：{task.get('status')}，{task.get('steps')} 步，"
            f"{task.get('seconds')} 秒，她說「{task.get('say')}」"
        )
        lines.extend(f"    {step}" for step in task.get("trace", []))
    return lines


def build_prompt(
    data: Path, report: dict[str, Any], current: genome.Genome, attempts: list[str]
) -> str:
    try:
        constitution = constitution_path().read_text(encoding="utf-8")
    except OSError:
        constitution = ""
    latest = gaps.latest(data) or {}
    friction = {k: v.get("count") for k, v in (latest.get("friction") or {}).items()}
    parts = [
        INSTRUCTIONS,
        "【憲法（不可違反）】\n" + constitution[:1500],
        "【目前基因】\n"
        + json.dumps(current.model_dump(exclude={"history"}), ensure_ascii=False)[:3000],
        "【失敗的考題】\n" + "\n".join(_exam_traces(report)),
        "【最近失敗的實際操作】\n" + "\n".join(_failed_hands_runs(data)),
        f"【缺口報告】失敗考題 {latest.get('failing_exam_tasks')}，摩擦統計 {friction}",
    ]
    if attempts:
        parts.append("【之前試過但沒有變好的嘗試，請換方向】\n" + "\n".join(attempts))
    return "\n\n".join(parts)[:PROMPT_LIMIT]


def parse_mutations(answer: str) -> list[dict[str, Any]]:
    start, end = answer.find("{"), answer.rfind("}")
    if start < 0 or end <= start:
        raise genome.MutationError("回覆不是 JSON")
    try:
        value = json.loads(answer[start : end + 1])
    except ValueError as error:
        raise genome.MutationError("回覆不是 JSON") from error
    if not isinstance(value, dict) or set(value) != {"mutations"}:
        raise genome.MutationError("格式不對")
    items = value["mutations"]
    if (
        not isinstance(items, list)
        or not items
        or len(items) > 3
        or not all(isinstance(i, dict) for i in items)
    ):
        raise genome.MutationError("變更必須是 1 到 3 個物件")
    return items


async def ask_haiku(prompt: str) -> str:
    result = await ask_claude(
        {"task": prompt}, model=claude_model(), prefix="", limit=PROMPT_LIMIT + 100, search=False
    )
    return str(result["answer"])


# ---- decision --------------------------------------------------------------------------
def totals(report: dict[str, Any]) -> tuple[int, float]:
    tasks = report.get("tasks", [])
    return sum(int(t.get("steps", 0)) for t in tasks), sum(
        float(t.get("seconds", 0)) for t in tasks
    )


def better(baseline: dict[str, Any], candidate: dict[str, Any]) -> bool:
    new, old = float(candidate["score"]), float(baseline["score"])
    if new > old:
        return True
    if new < old:
        return False
    steps, seconds = totals(candidate)
    base_steps, base_seconds = totals(baseline)
    return (base_steps > 0 and steps <= base_steps * CHEAPER) or (
        base_seconds > 0 and seconds <= base_seconds * CHEAPER
    )


async def evolve(
    data: Path,
    baseline: dict[str, Any],
    run_exam: RunExam,
    ask: Ask = ask_haiku,
    *,
    idle: IdleCheck | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """One night of evolution. ``baseline`` is the exam report of the current genome."""
    day = today or datetime.now().date().isoformat()
    started = time.monotonic()
    score = float(baseline["score"])
    if score >= 1.0:
        return {"status": "skipped", "reason": "考試全對，不需要進化"}
    try:  # teacher answers for the failed exam steps: training data, never a blocker
        await teacher.collect(data, baseline, ask)
    except Exception:
        log.warning("teacher data collection failed", exc_info=True)
    versions = SelfVersions(data)
    before = versions.snapshot(f"before evolve {day}")
    entry: dict[str, Any] = {
        "date": day,
        "kind": "evolve",
        "baseline": score,
        "result": score,
        "adopted": False,
        "mutations": [],
        "rounds": [],
        "snapshot_before": before.version,
    }
    attempts: list[str] = []
    for round_number in range(1, MAX_ROUNDS + 1):
        if round_number > 1 and idle is not None and not await _safe_idle(idle):
            entry["rounds"].append({"round": round_number, "skipped": "主人開始使用電腦，先停下"})
            break
        current = genome.load(data)
        outcome: dict[str, Any] = {"round": round_number, "mutations": [], "score": None}
        entry["rounds"].append(outcome)
        try:
            answer = await ask(build_prompt(data, baseline, current, attempts))
            mutations = parse_mutations(answer)
            candidate, notes = genome.apply(current, mutations)
        except genome.MutationError as error:
            outcome["rejected"] = str(error)
            attempts.append(f"（被拒絕：{error}）")
            continue
        except Exception as error:  # Claude unavailable: nothing was changed
            outcome["rejected"] = f"沒有取得建議：{type(error).__name__}"
            break
        outcome["mutations"] = notes
        genome.save(data, candidate, "；".join(notes)[:200])
        try:
            report = await run_exam()
        except BaseException:
            restore_genome(data, before.version)
            raise
        outcome["score"] = report["score"]
        outcome["steps"], outcome["seconds"] = totals(report)
        if better(baseline, report):
            outcome["adopted"] = True
            entry.update(adopted=True, result=report["score"], mutations=notes)
            short = "；".join(notes)[:150]
            after = versions.snapshot(f"evolve adopted: {short}")
            entry["snapshot_after"] = after.version
            break
        restore_genome(data, before.version)
        attempts.append("；".join(notes) + f" → 分數 {report['score']}（基準 {score}）")
    if not entry["adopted"]:
        entry["mutations"] = [m for r in entry["rounds"] for m in r.get("mutations", [])]
    entry["minutes"] = round((time.monotonic() - started) / 60, 1)
    _append_growth(data, entry)
    return entry


async def _safe_idle(idle: IdleCheck) -> bool:
    try:
        return await idle()
    except Exception:
        return False


# ---- canary ----------------------------------------------------------------------------
def canary_check(data: Path, report: dict[str, Any], today: str) -> dict[str, Any] | None:
    """Run right after the normal exam. Rolls the genome back if the adopted change hurt."""
    rows = read_growth(data)
    adopted = next(
        (r for r in reversed(rows) if r.get("kind") == "evolve" and r.get("adopted")), None
    )
    if adopted is None or str(adopted.get("date")) >= today:
        return None
    if any(r.get("kind") == "canary" and r.get("for_date") == adopted.get("date") for r in rows):
        return None
    result = float(adopted.get("result", 0.0))
    score = float(report["score"])
    rollback = result - score >= CANARY_DROP
    entry: dict[str, Any] = {
        "date": today,
        "kind": "canary",
        "for_date": adopted.get("date"),
        "baseline": result,
        "result": score,
        "adopted": not rollback,
        "mutations": adopted.get("mutations", []),
        "rollback": rollback,
    }
    if rollback:
        restore_genome(data, str(adopted["snapshot_before"]))
        note = SelfVersions(data).snapshot(f"evolve rollback {today}")
        entry["snapshot_after"] = note.version
    _append_growth(data, entry)
    return entry
