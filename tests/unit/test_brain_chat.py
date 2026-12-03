# ruff: noqa: RUF001, E501
from __future__ import annotations

import json
import stat
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from siro.brain import service as brain_service
from siro.brain import workspace
from siro.brain.chat import ClaudeChatModel, SpokenText, render, route_is_claude
from siro.brain.runner import BrainRunner
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
)

FAKE = r"""#!{python}
import json, sys, time
prompt = sys.stdin.read()
args = sys.argv[1:]
if "--input-format" in args:  # warm standby: one stream-json user message
    prompt = json.loads(prompt.splitlines()[0])["message"]["content"]
open({state!r}, "a", encoding="utf-8").write(json.dumps({{"args": args, "prompt": prompt}}, ensure_ascii=False) + "\n")
system = ""
if "--system-prompt-file" in args:
    system = open(args[args.index("--system-prompt-file") + 1], encoding="utf-8").read()
if "SLOW" in prompt:
    time.sleep(5)
if "LIMIT" in prompt:
    print(json.dumps({{"type": "result", "is_error": True, "result": "Claude usage limit reached|{reset}"}}))
    sys.exit(1)
if "CRASH" in prompt:
    print("boom", file=sys.stderr); sys.exit(3)
def delta(text):
    print(json.dumps({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0,
          "delta": {{"type": "text_delta", "text": text}}}}}}, ensure_ascii=False), flush=True)
delta("嗨，")
delta("我是 SIRO。")
print(json.dumps({{"type": "result", "is_error": False, "result": "嗨，我是 SIRO。",
      "usage": {{"output_tokens": 7}}, "modelUsage": {{"claude-haiku-5-5": {{}}}}}}, ensure_ascii=False))
"""


class Gemma:
    name = "gemma"

    def __init__(self) -> None:
        self.calls = 0

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        yield ModelChunk("text", "gemma 回答")
        yield ModelChunk("finished")


def request(text: str, privacy: Privacy = Privacy.CLOUD_ALLOWED) -> ModelRequest:
    return ModelRequest(
        "",
        "g1",
        privacy,
        messages=(ModelMessage("system", "你是 SIRO 的人設"), ModelMessage("user", text)),
    )


def build(tmp_path: Path, **env: str) -> tuple[ClaudeChatModel, Gemma, Path, BrainRunner]:
    state = tmp_path / "calls.jsonl"
    binary = tmp_path / "claude"
    binary.write_text(
        FAKE.format(python=sys.executable, state=str(state), reset=int(time.time()) + 3600),
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    runner = BrainRunner(workspace.seed(tmp_path / "brain"), tmp_path / "data", {}, binary=binary)
    gemma = Gemma()
    env = {"SIRO_CHAT_CLAUDE_WARM": "0", **env}
    return ClaudeChatModel(gemma, runner, tmp_path / "data", env), gemma, state, runner


async def collect(model: ClaudeChatModel, req: ModelRequest) -> tuple[str, list[str]]:
    chunks = [c async for c in model.stream(req, CancellationToken())]
    return "".join(c.text for c in chunks if c.kind == "text"), [c.kind for c in chunks]


def test_flag_and_render() -> None:
    assert route_is_claude({"SIRO_BRAIN_CHAT": "claude"}) and not route_is_claude({})
    system, text = render(request("你好"))
    assert system == "你是 SIRO 的人設" and text == "主人：你好"


@pytest.mark.asyncio
async def test_streams_claude_text_with_tools_off_and_system_file(tmp_path: Path) -> None:
    model, gemma, state, _ = build(tmp_path, SIRO_CHAT_CLAUDE_MODEL="sonnet")
    text, kinds = await collect(model, request("你好"))
    assert text == "嗨，我是 SIRO。" and kinds == ["text", "text", "finished"] and gemma.calls == 0
    call = json.loads(state.read_text("utf-8").splitlines()[0])
    args = call["args"]
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[args.index("--tools") + 1] == "" and "--no-session-persistence" in args
    assert "stream-json" in args and "--include-partial-messages" in args
    assert "主人：你好" in call["prompt"]
    assert not list((tmp_path / "brain-chat").glob("system-*"))  # temp prompt removed
    assert model.last_chat["model"] == "claude-haiku-5-5" and model.last_chat["first_token_s"] >= 0


@pytest.mark.asyncio
async def test_falls_back_to_gemma_when_unavailable_or_private(tmp_path: Path) -> None:
    model, gemma, _, runner = build(tmp_path)
    text, _ = await collect(model, request("你好", Privacy.LOCAL_ONLY))
    assert text == "gemma 回答" and model.last_fallback["fallback"] == "privacy_local_only"
    model._cloud_enabled = lambda: False
    await collect(model, request("你好"))
    assert model.last_fallback["fallback"] == "cloud_switch_off"
    model._cloud_enabled = lambda: True
    runner._binary = tmp_path / "missing"
    await collect(model, request("你好"))
    assert model.last_fallback["fallback"] == "cli_missing" and gemma.calls == 3


@pytest.mark.asyncio
async def test_usage_limit_shares_the_brain_cooldown(tmp_path: Path) -> None:
    model, gemma, state, runner = build(tmp_path)
    text, _ = await collect(model, request("LIMIT"))
    assert text == "gemma 回答" and model.last_fallback["fallback"] == "usage_limit"
    assert runner.available() is False  # the agent brain cools down too
    await collect(model, request("你好"))
    assert model.last_fallback["fallback"] == "cooldown" and gemma.calls == 2
    assert len(state.read_text("utf-8").splitlines()) == 1  # no second CLI call


@pytest.mark.asyncio
async def test_crash_and_slow_first_token_fall_back(tmp_path: Path) -> None:
    model, gemma, _, runner = build(tmp_path, SIRO_CHAT_CLAUDE_TIMEOUT="1")
    text, _ = await collect(model, request("CRASH"))
    assert text == "gemma 回答" and str(model.last_fallback["fallback"]).startswith("cli_error")
    started = time.perf_counter()
    text, _ = await collect(model, request("SLOW"))
    assert text == "gemma 回答" and model.last_fallback["fallback"] == "timeout"
    assert time.perf_counter() - started < 4 and gemma.calls == 2
    assert runner.available() is True  # a timeout is not a usage limit


def test_wrap_chat_and_status(tmp_path: Path) -> None:
    _, _, _, runner = build(tmp_path)
    service = brain_service.BrainService(runner)
    gemma = Gemma()
    assert service.wrap_chat(gemma, tmp_path, {}) is gemma
    assert service.status()["chat_route"] == "local"
    wrapped = service.wrap_chat(gemma, tmp_path, {"SIRO_BRAIN_CHAT": "claude"})
    assert isinstance(wrapped, ClaudeChatModel)
    status = service.status()
    assert status["chat_route"] == "claude" and status["chat_last_fallback"] is None


@pytest.mark.asyncio
async def test_background_requests_stay_on_gemma_and_are_logged(tmp_path: Path) -> None:
    model, gemma, state, _ = build(tmp_path)
    background = ModelRequest("提醒意圖？", "b1", Privacy.CLOUD_ALLOWED, max_output_tokens=120)
    text, _ = await collect(model, background)
    assert text == "gemma 回答" and gemma.calls == 1 and not state.exists()
    assert model.last_fallback is None and model.last_chat is None
    await collect(model, request("你好"))
    lines = [
        json.loads(x)
        for x in (tmp_path / "data" / "brain-chat.jsonl").read_text("utf-8").splitlines()
    ]
    assert [(x["source"], x["route"]) for x in lines] == [
        ("background", "local"),
        ("chat", "claude"),
    ]


@pytest.mark.asyncio
async def test_warm_standby_carries_the_turn_context_and_is_replaced(tmp_path: Path) -> None:
    model, gemma, state, _ = build(tmp_path, SIRO_CHAT_CLAUDE_WARM="1")
    await collect(model, request("第一句"))  # cold: nothing is waiting yet
    await model._spawning
    assert model._standby is not None
    text, _ = await collect(model, request("第二句"))
    assert text == "嗨，我是 SIRO。" and gemma.calls == 0 and model.last_chat["warm"] is True
    calls = [json.loads(x) for x in state.read_text("utf-8").splitlines()]
    warm = calls[1]
    assert "--input-format" in warm["args"] and "【SIRO 設定】" in warm["prompt"]
    assert "你是 SIRO 的人設" in warm["prompt"] and "主人：第二句" in warm["prompt"]
    assert "第一句" not in warm["prompt"]  # nothing carries over between replies
    await model._spawning
    standby = model._standby[0]
    standby.kill()  # a dead standby falls back to a cold spawn, not to gemma
    await standby.wait()
    text, _ = await collect(model, request("第三句"))
    assert text == "嗨，我是 SIRO。" and gemma.calls == 0 and model.last_chat["warm"] is False
    await model._spawning
    model._standby[0].kill()
    await model._standby[0].wait()


def test_spoken_text_drops_tags_and_markdown_across_deltas() -> None:
    spoken = SpokenText()
    parts = ["<reason", "ing_effort>8</reasoning_", "effort>你好", "呀，**今天**", "還好嗎？1<2"]
    out = "".join(spoken.feed(p) for p in parts) + spoken.flush()
    assert out == "你好呀，今天還好嗎？1<2"
