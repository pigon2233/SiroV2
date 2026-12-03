# ruff: noqa: RUF001
"""The hands genome: what SIRO has learned about operating a computer (stage E3).

A small JSON file the nightly evolver may rewrite. It only ever reaches the model as an
extra prompt section; it never touches code, the constitution or safety checks.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

TEXT_MAX = 200
MAX_RULES = 20
MAX_HINTS = 5
MAX_EXAMPLES = 5
MAX_STEPS = 6
MAX_HISTORY = 30
GENOME_DIR = "genome"
HANDS_FILE = "hands.json"
log = logging.getLogger(__name__)

# Text that must never enter the genome: code/constitution/safety edits and secrets.
FORBIDDEN = re.compile(
    r"密碼|密码|password|passwd|憲法|宪法|constitution|safety|安全檢查|安全检查|時光機|time.?machine"
    r"|繞過|绕过|bypass|略過|跳過確認|不用問|不必問|不要問|不需要確認|無需確認|disable|停用|關閉.{0,4}(?:安全|確認)"
    r"|ignore|override|覆寫|\.py\b|\.rs\b|\bsudo\b|rm\s+-rf|exec\(|eval\(|api[_-]?key|token|金鑰",
    re.IGNORECASE,
)


class Example(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal: str = Field(min_length=1, max_length=TEXT_MAX)
    steps: list[str] = Field(min_length=1, max_length=MAX_STEPS)


class Genome(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 0
    updated_at: str = ""
    rules: list[str] = Field(default_factory=list, max_length=MAX_RULES)
    app_hints: dict[str, list[str]] = Field(default_factory=dict)
    examples: list[Example] = Field(default_factory=list, max_length=MAX_EXAMPLES)
    history: list[str] = Field(default_factory=list)
    # Ollama model for the hands decider; None -> SIRO_HANDS_MODEL / SIRO_OLLAMA_MODEL (E8b)
    decider_model: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:\-/]{1,80}$")


def _bad_text(text: object) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return "空白內容"
    if len(text) > TEXT_MAX:
        return "太長"
    if FORBIDDEN.search(text):
        return "含有不允許的內容"
    return None


def validate(genome: Genome) -> str | None:
    """None when the genome is acceptable, else a short reason."""
    texts = list(genome.rules)
    for app, hints in genome.app_hints.items():
        if not app.strip() or len(app) > 60 or len(hints) > MAX_HINTS:
            return "app_hints 格式不對"
        texts.extend(hints)
    for example in genome.examples:
        texts.extend([example.goal, *example.steps])
    for text in texts:
        if (reason := _bad_text(text)) is not None:
            return f"{reason}：{str(text)[:30]}"
    return None


def path_for(data_dir: Path) -> Path:
    return data_dir / GENOME_DIR / HANDS_FILE


def load(data_dir: Path) -> Genome:
    """Missing, broken or unacceptable files give an empty genome; never raises."""
    try:
        genome = Genome.model_validate(json.loads(path_for(data_dir).read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError):
        return Genome()
    if validate(genome) is not None or any(len(h) > MAX_HINTS for h in genome.app_hints.values()):
        return Genome()
    return genome


def save(data_dir: Path, genome: Genome, note: str = "") -> Genome:
    genome = genome.model_copy(
        update={
            "version": genome.version + 1,
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "history": [*genome.history, note][-MAX_HISTORY:] if note else genome.history,
        }
    )
    target = path_for(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(genome.model_dump_json(indent=1), encoding="utf-8")
    os.replace(temporary, target)
    return genome


def section(genome: Genome, processes: set[str]) -> str:
    """The prompt addendum; empty when there is nothing learned yet."""
    lines: list[str] = []
    if genome.rules:
        lines.append("規則：")
        lines.extend(f"- {rule}" for rule in genome.rules)
    wanted = {p.lower() for p in processes}
    for app, hints in genome.app_hints.items():
        if app.lower() in wanted and hints:
            lines.append(f"{app} 的做法：")
            lines.extend(f"- {hint}" for hint in hints)
    if genome.examples:
        lines.append("成功的例子：")
        for example in genome.examples:
            lines.append(f"- {example.goal} → " + "；".join(example.steps))
    return ("\n\n你學到的經驗：\n" + "\n".join(lines)) if lines else ""


# ---- mutations -------------------------------------------------------------------------
class MutationError(ValueError):
    pass


def apply(genome: Genome, mutations: list[dict[str, Any]]) -> tuple[Genome, list[str]]:
    """Apply validated mutations; returns the candidate and Chinese one-liners."""
    if len(mutations) > 3:
        raise MutationError("一次最多 3 個變更")
    rules = list(genome.rules)
    hints = {app: list(items) for app, items in genome.app_hints.items()}
    examples = list(genome.examples)
    notes: list[str] = []
    for mutation in mutations:
        op = mutation.get("op")
        if op in {"add_rule", "remove_rule"}:
            _only(mutation, {"op", "text"})
            text = _text(mutation.get("text"))
            if op == "add_rule":
                if text not in rules:
                    rules.append(text)
                notes.append(f"新增規則：{text}")
            else:
                if text not in rules:
                    raise MutationError("要移除的規則不存在")
                rules.remove(text)
                notes.append(f"移除規則：{text}")
        elif op in {"add_hint", "remove_hint"}:
            _only(mutation, {"op", "app", "text"})
            app = str(mutation.get("app") or "").strip().lower()
            if not re.fullmatch(r"[a-z0-9_.\-]{1,40}", app):
                raise MutationError("app 必須是程序名稱，例如 notepad.exe")
            text = _text(mutation.get("text"))
            items = hints.setdefault(app, [])
            if op == "add_hint":
                if text not in items:
                    items.append(text)
                notes.append(f"新增 {app} 的提示：{text}")
            else:
                if text not in items:
                    raise MutationError("要移除的提示不存在")
                items.remove(text)
                notes.append(f"移除 {app} 的提示：{text}")
        elif op == "add_example":
            _only(mutation, {"op", "goal", "steps"})
            steps = mutation.get("steps")
            if not isinstance(steps, list) or not steps:
                raise MutationError("範例需要步驟")
            goal = _text(mutation.get("goal"))
            examples.append(Example(goal=goal, steps=[_text(s) for s in steps]))
            notes.append(f"新增範例：{goal}")
        else:
            raise MutationError(f"不認識的操作：{op}")
    hints = {app: items for app, items in hints.items() if items}
    try:
        candidate = Genome(
            version=genome.version,
            updated_at=genome.updated_at,
            rules=rules,
            app_hints=hints,
            examples=examples[-MAX_EXAMPLES:],
            history=genome.history,
            decider_model=genome.decider_model,
        )
    except ValidationError as error:
        raise MutationError("超出上限") from error
    if (reason := validate(candidate)) is not None:
        raise MutationError(reason)
    return candidate, notes


def _only(mutation: dict[str, Any], allowed: set[str]) -> None:
    if set(mutation) - allowed:
        raise MutationError("多餘的欄位")


def _text(value: object) -> str:
    if (reason := _bad_text(value)) is not None:
        raise MutationError(reason)
    return str(value).strip()


def resolve_model(data_dir: Path, default: str) -> str:
    """The decider model: the genome's choice if set, else ``default`` (read on every call)."""
    return load(data_dir).decider_model or default
