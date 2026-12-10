from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from siro.adapters.models.claude_cli import ClaudeCliError, ClaudeRateLimited
from siro.adapters.models.claude_resident import (
    LIVE_CONTEXT_MARKER,
    ResidentClaudeModel,
    resident_enabled,
)
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
)


def _text(value: str) -> dict[str, object]:
    return {
        "type": "stream_event",
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": value}},
    }


def _block(kind: str) -> dict[str, object]:
    return {
        "type": "stream_event",
        "event": {"type": "content_block_start", "content_block": {"type": kind}},
    }


def _init(session: str) -> dict[str, object]:
    return {"type": "system", "subtype": "init", "session_id": session}


def _result(**extra: object) -> dict[str, object]:
    return {"type": "result", "subtype": "success", "is_error": False, "result": "", **extra}


class _Stdin:
    def __init__(self, process: FakeProcess) -> None:
        self._process = process

    def write(self, data: bytes) -> None:
        for line in data.decode().splitlines():
            self._process.received(json.loads(line))

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self._process.finish()


class FakeProcess:
    """Answers each user message with the next scripted turn; `None` = hang until interrupted."""

    def __init__(self, turns: list[list[dict[str, object]] | None], *, die: bool = False) -> None:
        self.stdin = _Stdin(self)
        self.stdout = asyncio.StreamReader()
        self.returncode: int | None = None
        self.sent: list[dict[str, Any]] = []
        self._turns = turns
        self._die = die

    def _emit(self, event: dict[str, object]) -> None:
        self.stdout.feed_data((json.dumps(event, ensure_ascii=False) + "\n").encode())

    def received(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        if message["type"] == "control_request":
            self._emit({"type": "control_response", "response": {"subtype": "success"}})
            self._emit(_result(subtype="error_during_execution", is_error=True))
            return
        if self._die:
            self.finish()
            return
        turn = self._turns.pop(0)
        for event in turn or ():
            self._emit(event)

    def finish(self) -> None:
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()

    async def wait(self) -> int:
        self.finish()
        return 0

    def kill(self) -> None:
        self.finish()


class Spawner:
    def __init__(self, *processes: FakeProcess) -> None:
        self.processes = list(processes)
        self.argv: list[tuple[str, ...]] = []
        self.kwargs: list[dict[str, Any]] = []

    async def __call__(self, *argv: str, **kwargs: Any) -> FakeProcess:
        self.argv.append(argv)
        self.kwargs.append(kwargs)
        return self.processes.pop(0)


class OneShot:
    name = "claude:oneshot"

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        self.requests.append(request)
        yield ModelChunk("text", "one-shot")
        yield ModelChunk("finished")


def _model(
    tmp_path: Path, spawner: Spawner, fallback: OneShot | None = None
) -> ResidentClaudeModel:
    return ResidentClaudeModel(
        model="sonnet",
        binary=tmp_path / "claude",
        workspace=tmp_path,
        state_path=tmp_path / "state" / "claude-resident.json",
        environment={"HOME": str(tmp_path)},
        fallback=fallback or OneShot(),
        skip_permissions=True,
        spawn=spawner,
    )


def _request(text: str, persona: str = "我是 SIRO", live: str = "時間 10:00") -> ModelRequest:
    system = f"{persona}\n{LIVE_CONTEXT_MARKER}{live}"
    return ModelRequest(
        text,
        "g1",
        Privacy.CLOUD_ALLOWED,
        messages=(
            ModelMessage("system", system),
            ModelMessage("user", "早安"),
            ModelMessage("assistant", "早安呀"),
            ModelMessage("user", text),
        ),
        conversation_id="s1",
    )


async def _collect(model: ResidentClaudeModel, request: ModelRequest) -> list[ModelChunk]:
    return [chunk async for chunk in model.stream(request, CancellationToken())]


def _joined(chunks: list[ModelChunk]) -> str:
    return "".join(chunk.text for chunk in chunks if chunk.kind == "text")


def test_flag_needs_the_claude_chat_route() -> None:
    assert resident_enabled({"SIRO_CLAUDE_RESIDENT": "1", "SIRO_CHAT_ROUTE": "claude"})
    assert not resident_enabled({"SIRO_CLAUDE_RESIDENT": "1", "SIRO_CHAT_ROUTE": "groq"})
    assert not resident_enabled({"SIRO_CHAT_ROUTE": "claude"})


@pytest.mark.asyncio
async def test_side_requests_use_the_one_shot_fallback(tmp_path: Path) -> None:
    fallback = OneShot()
    spawner = Spawner()
    model = _model(tmp_path, spawner, fallback)
    request = ModelRequest("要記住什麼", "g", Privacy.CLOUD_ALLOWED)
    assert _joined(await _collect(model, request)) == "one-shot"
    assert spawner.argv == []


@pytest.mark.asyncio
async def test_local_only_requests_never_reach_claude(tmp_path: Path) -> None:
    model = _model(tmp_path, Spawner())
    request = ModelRequest("秘密", "g", Privacy.LOCAL_ONLY, conversation_id="s1")
    with pytest.raises(PermissionError):
        await _collect(model, request)


@pytest.mark.asyncio
async def test_turns_share_one_process_and_session(tmp_path: Path) -> None:
    process = FakeProcess(
        [
            [
                _init("sess-1"),
                _block("text"),
                _text("我先看一下"),
                _block("tool_use"),
                _block("text"),
                _text("磁碟還剩 40G"),
                _result(num_turns=2),
            ],
            [_init("sess-1"), _block("text"), _text("剛剛問磁碟"), _result()],
        ]
    )
    spawner = Spawner(process)
    model = _model(tmp_path, spawner)

    first = await _collect(model, _request("看磁碟"))
    assert _joined(first) == "我先看一下\n磁碟還剩 40G"
    assert first[-1].kind == "finished"
    second = await _collect(model, _request("我剛剛問什麼"))
    assert _joined(second) == "剛剛問磁碟"

    assert len(spawner.argv) == 1  # one resident process for both turns
    argv = spawner.argv[0]
    assert "--session-id" in argv and "--resume" not in argv
    assert "--strict-mcp-config" in argv
    # Dispatch-only (default): Bash alone, and only the two brain curls are allowed.
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--tools") + 1] == "Bash"
    allowed = argv[argv.index("--allowedTools") + 1]
    assert allowed == (
        "Bash(curl -s http://127.0.0.1:8000/v1/brain/task:*),"
        "Bash(curl -s http://127.0.0.1:8000/v1/brain/status:*)"
    )
    assert "我是 SIRO" in argv[argv.index("--append-system-prompt") + 1]
    assert spawner.kwargs[0]["env"]["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert spawner.kwargs[0]["cwd"] == str(tmp_path)
    assert model.session_id() == "sess-1"
    assert model.last_turn is not None and model.last_turn["tools_used"] == 0

    first_message = process.sent[0]["message"]["content"]
    assert "<siro_context>\n時間 10:00\n</siro_context>" in first_message
    assert "<earlier_dialogue>" in first_message and "主人：早安"  # noqa: RUF001 in first_message
    assert first_message.endswith("看磁碟")
    later = process.sent[1]["message"]["content"]
    assert "<earlier_dialogue>" not in later  # the session already has the dialogue
    assert later.endswith("我剛剛問什麼")


@pytest.mark.asyncio
async def test_saved_session_is_resumed_and_persona_change_restarts(tmp_path: Path) -> None:
    state = tmp_path / "state" / "claude-resident.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"session_id": "old"}))
    first = FakeProcess([[_init("old"), _text("好"), _result()]])
    second = FakeProcess([[_init("old"), _text("嗯"), _result()]])
    spawner = Spawner(first, second)
    model = _model(tmp_path, spawner)

    await _collect(model, _request("在嗎"))
    await _collect(model, _request("在嗎", persona="我是更新後的 SIRO"))

    assert [argv[argv.index("--resume") + 1] for argv in spawner.argv] == ["old", "old"]
    assert "<earlier_dialogue>" not in first.sent[0]["message"]["content"]
    assert first.returncode is not None  # replaced by a process with the new persona


@pytest.mark.asyncio
async def test_rate_limit_is_reported_for_router_fallback(tmp_path: Path) -> None:
    process = FakeProcess(
        [[_init("s"), _result(subtype="error", is_error=True, result="usage limit reached")]]
    )
    model = _model(tmp_path, Spawner(process))
    with pytest.raises(ClaudeRateLimited):
        await _collect(model, _request("嗨"))


@pytest.mark.asyncio
async def test_resume_that_dies_forgets_the_session(tmp_path: Path) -> None:
    state = tmp_path / "state" / "claude-resident.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"session_id": "gone"}))
    model = _model(tmp_path, Spawner(FakeProcess([], die=True)))
    with pytest.raises(ClaudeCliError):
        await _collect(model, _request("嗨"))
    assert model.session_id() == ""


@pytest.mark.asyncio
async def test_cancel_interrupts_but_keeps_the_session(tmp_path: Path) -> None:
    process = FakeProcess([[_init("s"), _text("開始")], [_init("s"), _text("還在"), _result()]])
    # The first turn never sends its result: it only ends through the interrupt.
    spawner = Spawner(process)
    model = _model(tmp_path, spawner)
    token = CancellationToken()
    seen: list[str] = []
    async for chunk in model.stream(_request("跑很久的事"), token):
        seen.append(chunk.text)
        token.cancel()
    assert seen == ["開始"]
    await asyncio.sleep(0.05)
    assert process.sent[-1]["type"] == "control_request"
    assert process.returncode is None  # still resident

    assert _joined(await _collect(model, _request("還在嗎"))) == "還在"
    assert len(spawner.argv) == 1


@pytest.mark.asyncio
async def test_abandoned_stream_interrupts_claude(tmp_path: Path) -> None:
    process = FakeProcess([[_init("s"), _text("一"), _text("二")]])
    model = _model(tmp_path, Spawner(process))
    stream = model.stream(_request("長任務"), CancellationToken())
    async for _chunk in stream:
        break
    await stream.aclose()
    await asyncio.sleep(0.05)
    assert any(message["type"] == "control_request" for message in process.sent)


def test_persona_drops_siro_tool_catalog() -> None:
    from siro.adapters.models.claude_resident import split_system

    system = (
        '我是 SIRO\n[SIRO_TOOL_CAPABILITIES_V1] {"capabilities":[]} [/SIRO_TOOL_CAPABILITIES_V1]'
        f"\n{LIVE_CONTEXT_MARKER}時間"
    )
    persona, live = split_system((ModelMessage("system", system),))
    assert persona == "我是 SIRO"
    assert live == "時間"


def test_dispatch_only_can_be_turned_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIRO_RESIDENT_DISPATCH_ONLY", "0")
    argv = _model(tmp_path, Spawner())._argv("s", resume=False)
    assert "--dangerously-skip-permissions" in argv and "--tools" not in argv


def test_prompt_says_a_blocked_command_means_dispatch_not_missing_permission() -> None:
    """A denied Bash in the dispatch-only main brain must not be reported as 'no permission'."""
    from siro.adapters.models.claude_resident import resident_prompt

    prompt = resident_prompt({"SIRO_GATEWAY_PORT": "8000"})
    assert "不要跟主人說沒權限" in prompt
    assert "不要跟主人說不能交給背景" in prompt
    assert "背景大腦跟你不一樣" in prompt
    assert "curl -s http://127.0.0.1:8000/v1/brain/task" in prompt
