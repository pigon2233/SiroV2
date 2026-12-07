# ruff: noqa: RUF001, E501
from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from siro.brain import service as brain_service
from siro.brain.agy_chat import AgyChatModel, find_agy_binary
from siro.brain.chat import route_is_agy
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
)

FAKE_AGY_PY = r"""
import json, sys, time
args = sys.argv[1:]
prompt = args[args.index("-p") + 1] if "-p" in args else ""
open({state!r}, "a", encoding="utf-8").write(json.dumps({{"args": args, "prompt": prompt}}, ensure_ascii=False) + "\n")
if "SLOW" in prompt:
    time.sleep(5)
if "CRASH" in prompt:
    print("boom", file=sys.stderr)
    sys.exit(3)
if "EMPTY" in prompt:
    sys.exit(0)
sys.stdout.write("嗨，我是 **SIRO**。<tag>hidden</tag>今天好嗎？")
sys.stdout.flush()
"""


class LocalFallback:
    name = "local-gemma"

    def __init__(self) -> None:
        self.calls = 0

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        self.calls += 1
        yield ModelChunk("text", "local fallback")
        yield ModelChunk("finished")


def make_fake_agy(tmp_path: Path) -> tuple[Path, Path]:
    state = tmp_path / "agy_calls.jsonl"
    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE_AGY_PY.format(state=str(state)), encoding="utf-8")
    if os.name == "nt":
        binary = tmp_path / "agy.cmd"
        binary.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        binary = tmp_path / "agy"
        binary.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
        binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return binary, state


def chat_req(text: str, privacy: Privacy = Privacy.CLOUD_ALLOWED) -> ModelRequest:
    return ModelRequest(
        "",
        "g1",
        privacy,
        messages=(ModelMessage("system", "你是 SIRO"), ModelMessage("user", text)),
    )


async def collect(
    model: AgyChatModel, req: ModelRequest, token: CancellationToken | None = None
) -> tuple[str, list[str]]:
    chunks = [c async for c in model.stream(req, token or CancellationToken())]
    return "".join(c.text for c in chunks if c.kind == "text"), [c.kind for c in chunks]


def test_route_flag_and_binary_discovery(tmp_path: Path) -> None:
    assert route_is_agy({"SIRO_BRAIN_CHAT": "agy"})
    assert not route_is_agy({"SIRO_BRAIN_CHAT": "claude"})
    assert not route_is_agy({})

    fake = tmp_path / "agy.exe"
    fake.write_text("stub", encoding="utf-8")
    assert find_agy_binary({"SIRO_AGY_BIN": str(fake)}) == fake
    assert find_agy_binary({"SIRO_AGY_BIN": str(tmp_path / "missing.exe")}) is None


@pytest.mark.asyncio
async def test_agy_chat_streams_clean_spoken_text(tmp_path: Path) -> None:
    binary, state = make_fake_agy(tmp_path)
    fallback = LocalFallback()
    model = AgyChatModel(fallback, tmp_path / "data", {}, binary=binary)

    text, kinds = await collect(model, chat_req("你好"))
    assert text == "嗨，我是 SIRO。今天好嗎？"
    assert kinds[-1] == "finished"
    assert fallback.calls == 0
    assert model.last_chat is not None and model.last_chat["route"] == "agy"
    recorded = json.loads(state.read_text(encoding="utf-8").splitlines()[0])
    assert "【SIRO 設定】" in recorded["prompt"]
    assert "主人：你好" in recorded["prompt"]


@pytest.mark.asyncio
async def test_agy_chat_skips_local_only_and_cloud_off_and_background(tmp_path: Path) -> None:
    binary, _ = make_fake_agy(tmp_path)
    fallback = LocalFallback()
    cloud_on = True
    model = AgyChatModel(
        fallback, tmp_path / "data", {}, cloud_enabled=lambda: cloud_on, binary=binary
    )

    text, _ = await collect(model, chat_req("秘密", privacy=Privacy.LOCAL_ONLY))
    assert text == "local fallback"
    assert model.last_fallback is not None
    assert model.last_fallback.get("fallback") == "privacy_local_only"

    cloud_on = False
    text, _ = await collect(model, chat_req("哈囉"))
    assert text == "local fallback"
    assert model.last_fallback is not None
    assert model.last_fallback.get("fallback") == "cloud_switch_off"

    cloud_on = True
    bg = ModelRequest("short summary", "g2", Privacy.CLOUD_ALLOWED, max_output_tokens=128)
    text, _ = await collect(model, bg)
    assert text == "local fallback"
    assert fallback.calls == 3


@pytest.mark.asyncio
async def test_agy_chat_fallbacks_on_error_timeout_empty_and_missing(tmp_path: Path) -> None:
    binary, _ = make_fake_agy(tmp_path)
    fallback = LocalFallback()
    model = AgyChatModel(
        fallback,
        tmp_path / "data",
        {"SIRO_CHAT_AGY_TIMEOUT": "0.3", "SIRO_CHAT_AGY_TOTAL_TIMEOUT": "2"},
        binary=binary,
    )

    text, _ = await collect(model, chat_req("CRASH"))
    assert text == "local fallback"
    assert model.last_fallback and str(model.last_fallback["fallback"]).startswith("cli_error:")

    text, _ = await collect(model, chat_req("EMPTY"))
    assert text == "local fallback"
    assert model.last_fallback is not None
    assert model.last_fallback.get("fallback") == "empty_reply"

    text, _ = await collect(model, chat_req("SLOW"))
    assert text == "local fallback"
    assert model.last_fallback is not None
    assert model.last_fallback.get("fallback") == "timeout"

    missing = AgyChatModel(fallback, tmp_path / "data", {"SIRO_AGY_BIN": str(tmp_path / "no")})
    text, _ = await collect(missing, chat_req("你好"))
    assert text == "local fallback"
    assert missing.last_fallback and missing.last_fallback["fallback"] == "cli_missing"


def test_service_wrap_agy_chat(tmp_path: Path) -> None:
    fallback = LocalFallback()
    wrapped = brain_service.wrap_agy_chat(fallback, tmp_path, {"SIRO_BRAIN_CHAT": "agy"})
    assert isinstance(wrapped, AgyChatModel)
    assert brain_service.wrap_agy_chat(fallback, tmp_path, {"SIRO_BRAIN_CHAT": "local"}) is fallback
