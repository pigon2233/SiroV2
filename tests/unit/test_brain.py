# ruff: noqa: RUF001
from __future__ import annotations

import asyncio
import json
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.brain import service as brain_service
from siro.brain import workspace
from siro.brain.runner import BrainRunner, parse_reset
from siro.services.agent import tool_decision as td

FAKE = r"""#!{python}
import json, sys
state = {state!r}
args = sys.argv[1:]
prompt = sys.stdin.read()
with open(state, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"args": args, "prompt": prompt}}, ensure_ascii=False) + "\n")
def out(result, **extra):
    body = {{"type": "result", "subtype": "success", "is_error": False, "result": result,
             "session_id": "sess-1", "num_turns": 2, "total_cost_usd": 0.01,
             "usage": {{"input_tokens": 3, "output_tokens": 5}}}}
    body.update(extra)
    print(json.dumps(body, ensure_ascii=False))
if "LIMIT" in prompt:
    print(json.dumps({{"is_error": True, "result": "Claude usage limit reached|{reset}",
                       "subtype": "success"}}))
    sys.exit(1)
if "ASK" in prompt:
    out("NEEDS_OWNER: 要刪掉舊檔案嗎？")
elif "BROKEN" in prompt:
    print("not json at all"); sys.exit(2)
else:
    out("做完了：" + prompt[-20:])
"""


def fake_claude(tmp_path: Path, reset: int = 0) -> tuple[Path, Path]:
    state = tmp_path / "calls.jsonl"
    binary = tmp_path / "claude"
    binary.write_text(
        FAKE.format(python=sys.executable, state=str(state), reset=reset), encoding="utf-8"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return binary, state


def calls(state: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in state.read_text(encoding="utf-8").splitlines()]


def runner(tmp_path: Path, binary: Path | None, **env: str) -> BrainRunner:
    root = workspace.seed(tmp_path / "brain")
    return BrainRunner(root, tmp_path / "data", env, binary=binary)


def test_brain_dir_follows_windows_claude_and_data_dir() -> None:
    win = Path("/mnt/c/Users/me/AppData/Roaming/npm/claude")
    assert workspace.brain_dir({}, win) == Path("/mnt/c/Users/me/.local/share/siro/brain")
    data = {"SIRO_DATA_DIR": "/home/me/.local/share/siro/data"}
    assert workspace.brain_dir(data, Path("/usr/bin/claude")) == Path(
        "/home/me/.local/share/siro/brain"
    )
    assert workspace.brain_dir({"SIRO_BRAIN_DIR": "/x/b"}, win) == Path("/x/b")


def test_seed_never_overwrites(tmp_path: Path) -> None:
    root = workspace.seed(tmp_path / "brain", Path("/mnt/e/x/siro-hands.exe"))
    for name in ("CLAUDE.md", "SOUL.md", "USER.md", "MEMORY.md", "HEARTBEAT.md"):
        assert (root / name).is_file()
    assert (root / "memory").is_dir() and (root / "skills").is_dir()
    assert "E:/x/siro-hands.exe" in (root / "bin" / "hands").read_text(encoding="utf-8")
    (root / "MEMORY.md").write_text("# 筆記\n主人愛喝茶", encoding="utf-8")
    workspace.seed(root)
    assert "愛喝茶" in (root / "MEMORY.md").read_text(encoding="utf-8")
    assert "愛喝茶" in workspace.memory_excerpt(root, 1500)
    assert len(workspace.memory_excerpt(root, 50)) <= 50


def test_seed_templates_describe_the_self_evolution_loop(tmp_path: Path) -> None:
    root = workspace.seed(tmp_path / "brain")
    guide = (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "自我進化流程" in guide and "memory/archive/" in guide
    assert "Git Bash" not in guide and "bin/hands" in guide  # hands only if it exists
    assert "SIRO_BRAIN_HEARTBEAT" in (root / "HEARTBEAT.md").read_text(encoding="utf-8")
    # seed placeholders never reach the chat context
    assert workspace.memory_excerpt(root, 1500).count("（") == 0


def test_memory_excerpt_keeps_the_newest_notes_when_a_file_outgrows_its_share(
    tmp_path: Path,
) -> None:
    root = workspace.seed(tmp_path / "brain")
    old = [
        f"- 2026-11-{day:02d} 舊的事實編號{day}，內容有點長長長長長長長長長長"
        for day in range(1, 29)
    ]
    (root / "MEMORY.md").write_text(
        "# 長期筆記\n" + "\n".join(old) + "\n- 2026-12-09 最新的教訓：寫完要讀回確認\n",
        encoding="utf-8",
    )
    text = workspace.memory_excerpt(root, 900)
    assert len(text) <= 900
    assert "最新的教訓" in text  # the tail survives (the old head-only cut dropped it)
    assert "# 長期筆記" in text and workspace.ELLIPSIS in text
    assert all(len(line) <= 80 for line in text.splitlines())  # lines are never cut in half


def test_memory_excerpt_budget_is_shared_and_small_files_are_untouched(tmp_path: Path) -> None:
    root = workspace.seed(tmp_path / "brain")
    (root / "USER.md").write_text("# 使用者\n- 愛喝茶\n", encoding="utf-8")
    (root / "MEMORY.md").write_text("# 筆記\n" + "- 很長的一行\n" * 400, encoding="utf-8")
    text = workspace.memory_excerpt(root, 1500)
    assert "愛喝茶" in text and len(text) <= 1500
    assert workspace.memory_excerpt(tmp_path / "missing", 1500) == ""


@pytest.mark.asyncio
async def test_success_then_resume_and_log(tmp_path: Path) -> None:
    binary, state = fake_claude(tmp_path)
    brain = runner(tmp_path, binary, SIRO_BRAIN_MODEL="opus")
    first = await brain.run("task one")
    assert first.kind == "done" and first.cost_usd == 0.01 and first.session_id == "sess-1"
    second = await brain.run("task two")
    assert second.kind == "done"
    one, two = calls(state)
    assert "--resume" not in one["args"] and "opus" in one["args"]
    assert "--resume" in two["args"] and "sess-1" in two["args"]
    assert "Bash(git push:*)" in " ".join(one["args"])  # type: ignore[arg-type]
    records = [
        json.loads(line)
        for line in (tmp_path / "data" / "brain-runs.jsonl").read_text("utf-8").splitlines()
    ]
    assert [r["ok"] for r in records] == [True, True] and records[0]["usage"]["output_tokens"] == 5
    assert brain.status()["available"] is True


@pytest.mark.asyncio
async def test_session_rotates_after_max_turns_with_summary(tmp_path: Path) -> None:
    binary, state = fake_claude(tmp_path)
    brain = runner(tmp_path, binary, SIRO_BRAIN_SESSION_MAX_TURNS="1")
    await brain.run("first")
    await brain.run("second")
    log = calls(state)
    assert len(log) == 3
    assert "--resume" in log[1]["args"] and "memory/" in str(log[1]["prompt"])  # summary first
    assert "--resume" not in log[2]["args"]  # then a fresh session


@pytest.mark.asyncio
async def test_usage_limit_enters_cooldown_and_blocks(tmp_path: Path) -> None:
    reset = int(time.time()) + 3600
    binary, state = fake_claude(tmp_path, reset)
    brain = runner(tmp_path, binary)
    result = await brain.run("LIMIT please")
    assert result.kind == "limit"
    assert 3500 < brain.cooldown_until - time.time() < 3700
    assert brain.available() is False and brain.status()["cooldown_until"] is not None
    blocked = await brain.run("anything")
    assert blocked.kind == "limit" and len(calls(state)) == 1  # the CLI was not called again


def test_cooldown_backoff_without_reset_time(tmp_path: Path) -> None:
    brain = runner(tmp_path, tmp_path / "missing")
    brain.enter_cooldown("429 too many requests")
    assert 15 * 60 <= brain.cooldown_until - time.time() <= 15 * 60 + 40
    brain.enter_cooldown("429 too many requests")
    assert brain.cooldown_until - time.time() > 29 * 60
    now = datetime(2026, 12, 1, 10, 0).astimezone()
    assert parse_reset("limit reached, resets 3pm", now) == 5 * 3600
    # weekly limit names the date: wait until that day, not a blind 15-minute probe
    dated = parse_reset("You've hit your weekly limit · resets Dec 15, 5am (Asia/Taipei)", now)
    assert (dated is not None and dated > 24 * 3600) or dated == 0.0


@pytest.mark.asyncio
async def test_missing_binary_and_crash_are_not_available_or_error(tmp_path: Path) -> None:
    brain = runner(tmp_path, tmp_path / "nope")
    assert brain.available() is False
    assert (await brain.run("x")).kind == "unavailable"
    binary, _ = fake_claude(tmp_path)
    crashed = await runner(tmp_path / "b", binary).run("BROKEN")
    assert crashed.kind == "error" and not crashed.ok


@pytest.mark.asyncio
async def test_needs_owner_asks_then_resumes_same_session(tmp_path: Path) -> None:
    binary, state = fake_claude(tmp_path)
    service = brain_service.BrainService(runner(tmp_path, binary))
    delivered: list[tuple[str, str, str]] = []

    async def deliver(text: str, spoken: str, remembered: str) -> None:
        delivered.append((text, spoken, remembered))

    service.deliver = deliver
    await service.task_tool({"task": "ASK 整理下載資料夾"})
    for job in list(service._tasks):
        await job
    assert service.pending_question is not None
    assert delivered and "要刪掉舊檔案嗎" in delivered[0][0]
    await service.task_tool({"task": "不要刪"})
    for job in list(service._tasks):
        await job
    _first, second = calls(state)
    assert "--resume" in second["args"]
    assert "主人回答了你剛才的問題" in str(second["prompt"]) and "不要刪" in str(second["prompt"])
    assert "做完了" in delivered[1][0] and service.pending_question is None


@pytest.mark.asyncio
async def test_tool_returns_immediately_and_reports_busy_and_unavailable(tmp_path: Path) -> None:
    binary, _ = fake_claude(tmp_path)
    service = brain_service.BrainService(runner(tmp_path, binary))
    got = asyncio.Event()
    texts: list[str] = []

    async def deliver(text: str, spoken: str, remembered: str) -> None:
        texts.append(text)
        got.set()

    service.deliver = deliver
    started = await service.task_tool({"task": "列出視窗"})
    assert started["status"] == "started" and not texts
    await asyncio.wait_for(got.wait(), 10)
    assert "做完了" in texts[0]
    gone = brain_service.BrainService(runner(tmp_path / "x", tmp_path / "nope"))
    with pytest.raises(RuntimeError):
        await gone.task_tool({"task": "列出視窗"})


def test_describe_failures_are_spoken_apologies() -> None:
    from siro.brain.runner import BrainResult

    assert "上限" in brain_service.BrainService.describe(BrainResult("limit"))[0]
    assert "連不上" in brain_service.BrainService.describe(BrainResult("unavailable"))[0]


def test_status_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary, _ = fake_claude(tmp_path)
    service = brain_service.BrainService(runner(tmp_path, binary))
    monkeypatch.setenv("SIRO_CLAUDE_RESIDENT", "1")
    monkeypatch.setenv("SIRO_CHAT_ROUTE", "claude")
    assert service.status()["chat_route"] == "claude-resident"
    monkeypatch.setenv("SIRO_CLAUDE_RESIDENT", "0")
    assert service.status()["chat_route"] == "local"
    app = FastAPI()
    app.include_router(brain_service.build_router(service))
    client = TestClient(app)
    body = client.get("/v1/brain/status").json()
    assert body["enabled"] is True and body["available"] is True and body["last_run"] is None
    done = client.post("/v1/brain/task", json={"task": "你好嗎", "wait": True}).json()
    assert done["kind"] == "done"
    assert client.get("/v1/brain/status").json()["last_run"]["ok"] is True
    off = FastAPI()
    off.include_router(brain_service.build_router(None))
    assert TestClient(off).get("/v1/brain/status").json()["enabled"] is False
    assert TestClient(off).post("/v1/brain/task", json={"task": "你好嗎"}).status_code == 503


def test_flag_default_off(tmp_path: Path) -> None:
    assert brain_service.enabled({}) is False and brain_service.enabled({"SIRO_BRAIN": "1"})
    assert brain_service.BrainService.from_env(tmp_path, {}) is None


@pytest.mark.asyncio
async def test_router_prefers_brain_when_offered_else_falls_back() -> None:
    from siro.services.tools.claude import CLAUDE_DEFINITION

    class Chat:
        def __init__(self) -> None:
            self.n = 0

        async def __call__(self, system, user, schema, num_predict):  # type: ignore[no-untyped-def]
            self.n += 1
            return json.dumps({"tool": "research"} if self.n == 1 else {"task": "查油價"})

    now = datetime(2026, 12, 1, 9, 0).astimezone()
    with_brain = (CLAUDE_DEFINITION, brain_service.DEFINITION)
    decided = await td.ToolDecider(chat=Chat(), clock=lambda: now).decide("查油價", with_brain)
    assert decided.call is not None and decided.call.name == "brain.task"
    decided = await td.ToolDecider(chat=Chat(), clock=lambda: now).decide(
        "查油價", (CLAUDE_DEFINITION,)
    )
    assert decided.call is not None and decided.call.name == "claude.ask"
