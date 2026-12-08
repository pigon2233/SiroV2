# ruff: noqa: RUF001
import json
from pathlib import Path
from typing import Any

import pytest
from test_hands import FakeDesktop, scripted

from siro.evolve import dataset, evolver, teacher, traces
from siro.services.hands.agent import HandsAgent, Step


def _agent(desktop: FakeDesktop, decide: Any, data: Path) -> HandsAgent:
    return HandsAgent(
        desktop,  # type: ignore[arg-type]
        decide,
        settle=0,
        trace=traces.TraceRecorder(data, "test-model"),
    )


def _rows(data: Path, name: str) -> list[dict[str, Any]]:
    return traces.read_all(data, name)


# ---- 1. decision traces --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_run_records_decisions_outcomes_and_label(tmp_path: Path) -> None:
    decide = scripted(
        {"thought": "輸入", "action": "set_text", "id": 1, "text": "hello"},
        {"thought": "好了", "action": "done", "say": "寫好了"},
    )
    result = await _agent(FakeDesktop(), decide, tmp_path).run("寫 hello")
    assert result.status == "done"
    decisions = _rows(tmp_path, traces.DECISIONS)
    assert [d["step"] for d in decisions] == [0, 1]
    first = decisions[0]
    assert first["model"] == "test-model" and first["valid"] is True
    assert "hello" in first["response"] and "目標：寫 hello" in first["user"]
    assert "雙手" in first["system"]
    assert first["step_ok"] is True and first["changed"] is True
    assert decisions[1]["step_ok"] is None  # `done` is not an action
    (label,) = _rows(tmp_path, traces.LABELS)
    assert label["run_id"] == first["run_id"] and label["source"] == "chat"
    assert label["verified_success"] is True  # done, and the last action changed the screen


@pytest.mark.asyncio
async def test_chat_run_without_change_is_not_a_success(tmp_path: Path) -> None:
    decide = scripted(
        {"thought": "等", "action": "key", "keys": "tab"},  # the fake screen does not move
        {"thought": "好了", "action": "done", "say": "好了"},
    )
    result = await _agent(FakeDesktop(), decide, tmp_path).run("做點事")
    assert result.status == "done"
    assert traces.final_labels(tmp_path) == {result_id(tmp_path): False}


def result_id(data: Path) -> str:
    return str(_rows(data, traces.DECISIONS)[0]["run_id"])


def test_chat_verified_rule() -> None:
    changed = Step("set_text", "x", True, True)
    assert traces.chat_verified("done", [changed])
    assert not traces.chat_verified("done", [])
    assert not traces.chat_verified("stuck", [changed])
    assert not traces.chat_verified("done", [Step("key", "x", True, False)])
    assert not traces.chat_verified("done", [Step("invoke", "x", False, None)])


def test_exam_label_beats_chat_label_and_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = traces.TraceRecorder(tmp_path)
    recorder.end("r1", "done", True)
    recorder.label("r1", False, "exam", task="notepad_type")
    recorder.end("r2", "done", False)
    assert traces.final_labels(tmp_path) == {"r1": False, "r2": False}
    monkeypatch.setenv("SIRO_HANDS_TRACE", "0")
    assert traces.TraceRecorder.from_env(tmp_path) is None
    monkeypatch.delenv("SIRO_HANDS_TRACE")
    assert traces.TraceRecorder.from_env(tmp_path) is not None


def test_rotation_keeps_one_older_copy(tmp_path: Path) -> None:
    recorder = traces.TraceRecorder(tmp_path, max_bytes=300)
    for run in range(6):
        recorder.decision(f"r{run}", 0, "s" * 100, "u" * 100, "{}", valid=True)
        recorder.end(f"r{run}", "done", True)
    live = traces.train_dir(tmp_path)
    assert (live / "hands-decisions.jsonl.1").is_file()
    assert (live / "hands-decisions.jsonl").stat().st_size < 1500
    assert len({d["run_id"] for d in _rows(tmp_path, traces.DECISIONS)}) >= 2


# ---- 2. teacher ----------------------------------------------------------------------------
USER = "目標：x\n\n現在畫面：\n[1] 文字「欄位」 {set_text}\n視窗 hwnd=7"


def test_validate_action_checks_schema_and_screen() -> None:
    good = {"thought": "輸入", "action": "set_text", "id": 1, "text": "a"}
    assert teacher.validate_action(good, USER) == good
    assert teacher.validate_action({**good, "id": 9}, USER) is None  # not on the screen
    assert teacher.validate_action({**good, "extra": 1}, USER) is None
    assert teacher.validate_action({"thought": "t", "action": "set_text", "id": 1}, USER) is None
    assert teacher.validate_action({"thought": "t", "action": "fly"}, USER) is None
    assert teacher.validate_action({"action": "key", "keys": "enter"}) is None  # no thought
    assert teacher.validate_action({"thought": "t", "action": "focus", "hwnd": 7}, USER)
    assert teacher.validate_action({"thought": "t", "action": "focus", "hwnd": 8}, USER) is None
    assert teacher.validate_action({"thought": "t", "action": "give_up"}) is None
    assert teacher.parse_action("好的：" + json.dumps(good), USER) == good
    assert teacher.parse_action("沒有 JSON") is None


def _failed_run(data: Path) -> dict[str, Any]:
    recorder = traces.TraceRecorder(data, "m")
    recorder.decision(
        "run1", 0, "SYS", USER, '{"thought":"x","action":"invoke","id":9}', valid=True
    )
    recorder.outcome("run1", 0, False, None)
    recorder.decision("run1", 1, "SYS", USER + " 2", '{"thought":"y","action":"wait"}', valid=True)
    recorder.outcome("run1", 1, True, False)
    recorder.end("run1", "stuck", False)
    recorder.label("run1", False, "exam")
    return {"tasks": [{"name": "t", "passed": False, "run_id": "run1"}]}


@pytest.mark.asyncio
async def test_teacher_collects_valid_answers_only_once(tmp_path: Path) -> None:
    report = _failed_run(tmp_path)
    answers = iter(
        [
            '{"thought":"輸入","action":"set_text","id":1,"text":"a"}',
            "我不知道",
        ]
    )
    prompts: list[str] = []

    async def ask(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    made = await teacher.collect(tmp_path, report, ask)
    assert [m["step"] for m in made] == [0] and made[0]["source"] == "teacher"
    assert "SYS" in prompts[0] and "invoke" in prompts[0]
    stored = traces.read_jsonl(traces.train_dir(tmp_path) / traces.TEACHER)
    assert len(stored) == 1 and json.loads(stored[0]["assistant"])["id"] == 1
    # the step that already has an answer is not asked again; passed tasks need no teacher
    assert await teacher.collect(tmp_path, {"tasks": [{"passed": True, "run_id": "x"}]}, ask) == []


@pytest.mark.asyncio
async def test_evolve_calls_teacher_and_survives_its_failure(tmp_path: Path) -> None:
    report = _failed_run(tmp_path) | {"score": 0.0}
    asked: list[str] = []

    async def ask(prompt: str) -> str:
        asked.append(prompt)
        raise RuntimeError("no network")

    async def trial() -> dict[str, Any]:
        raise AssertionError("not reached")

    entry = await evolver.evolve(tmp_path, report, trial, ask, today="2026-11-20")
    assert asked and entry["adopted"] is False  # teacher, then the evolve ask, both failed softly


# ---- 3. dataset ----------------------------------------------------------------------------
def _success_run(data: Path, run_id: str, n: int) -> None:
    recorder = traces.TraceRecorder(data, "m")
    for step in range(n):
        recorder.decision(
            run_id, step, "SYS", f"{run_id} screen {step}",
            json.dumps({"thought": "t", "action": "key", "keys": "tab"}), valid=True,
        )  # fmt: skip
        recorder.outcome(run_id, step, True, True)
    recorder.end(run_id, "done", True)


def test_dataset_builds_split_dedup_and_stats(tmp_path: Path) -> None:
    for index in range(12):
        _success_run(tmp_path, f"run{index}", 2)
    recorder = traces.TraceRecorder(tmp_path, "m")
    recorder.decision("bad", 0, "SYS", "bad screen", '{"thought":"t","action":"wait"}', valid=True)
    recorder.end("bad", "stuck", False)  # failed run: never a training example
    recorder.decision(
        "dup", 0, "SYS", "run0 screen 0", '{"thought":"t","action":"wait"}', valid=True
    )
    recorder.outcome("dup", 0, True, True)
    recorder.end("dup", "done", True)  # same screen as run0: dropped as a duplicate
    teacher_file = traces.train_dir(tmp_path) / traces.TEACHER
    teacher_file.write_text(
        json.dumps(
            {"run_id": "bad", "step": 0, "system": "SYS", "user": "bad screen",
             "assistant": '{"thought":"t","action":"key","keys":"enter"}', "source": "teacher"},
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )  # fmt: skip

    stats = dataset.build(tmp_path)

    assert stats["by_source"] == {"success": 24, "teacher": 1}
    assert stats["duplicates"] == 1 and stats["unique"] == 25
    assert stats["train"] + stats["eval"] == 25 and stats["eval"] >= 1
    assert stats["by_action"] == {"key": 25}
    out = traces.train_dir(tmp_path)
    lines = [json.loads(x) for x in (out / dataset.TRAIN).read_text(encoding="utf-8").splitlines()]
    assert len(lines) == stats["train"]
    roles = [m["role"] for m in lines[0]["messages"]]
    assert roles == ["system", "user", "assistant"]
    assert json.loads(lines[0]["messages"][2]["content"])["action"] == "key"
    # a run is never on both sides of the split
    eval_users = {
        json.loads(x)["messages"][1]["content"].split(" screen")[0]
        for x in (out / dataset.EVAL).read_text(encoding="utf-8").splitlines()
    }
    train_users = {m["messages"][1]["content"].split(" screen")[0] for m in lines}
    assert not eval_users & train_users


def test_dataset_empty(tmp_path: Path) -> None:
    stats = dataset.build(tmp_path)
    assert stats["unique"] == 0 and stats["train"] == 0 and stats["eval"] == 0
