# ruff: noqa: RUF001
"""L6: Telegram bridge is owner-only and uses the gateway's normal chat path."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn

from siro.services.presentation.gateway import create_app
from siro.services.presentation.gateway_hub import GatewayHub
from siro.services.remote.telegram import (
    REFUSAL,
    TEXT_ONLY,
    GatewayConversation,
    Reply,
    TelegramBridge,
    TelegramConfig,
    split_message,
)

pytestmark_async = pytest.mark.asyncio
OWNER = 424242
STRANGER = 777


class FakeApi:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        return []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))


class FakeConversation:
    def __init__(self, reply: Reply) -> None:
        self.reply = reply
        self.asked: list[tuple[str, str]] = []

    async def ask(self, session_id: str, text: str, timeout: float) -> Reply:
        self.asked.append((session_id, text))
        return self.reply

    async def status(self) -> dict[str, Any]:
        return {"ready": {"state": "healthy"}, "routes": {"model": "local:test"}}


def message(chat_id: int, text: str | None = "你好", sender: int | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "message_id": 1,
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": sender if sender is not None else chat_id, "is_bot": False},
    }
    if text is not None:
        body["text"] = text
    return {"update_id": 10, "message": body}


@pytestmark_async
async def test_owner_message_goes_through_conversation() -> None:
    api = FakeApi()
    conversation = FakeConversation(Reply(text="嗨，我在。", notices=["今天的大腦額度用完了"]))
    bridge = TelegramBridge(api, conversation, frozenset({OWNER}))
    await bridge.handle_update(message(OWNER, "  在嗎？ "))
    assert conversation.asked == [(f"telegram-{OWNER}", "在嗎？")]
    assert api.sent == [(OWNER, "今天的大腦額度用完了"), (OWNER, "嗨，我在。")]


@pytestmark_async
async def test_stranger_is_refused_and_never_reaches_core() -> None:
    api = FakeApi()
    conversation = FakeConversation(Reply(text="should not happen"))
    bridge = TelegramBridge(api, conversation, frozenset({OWNER}))
    await bridge.handle_update(message(STRANGER))
    # Owner's chat id with someone else as sender (e.g. a group) is refused too.
    await bridge.handle_update(message(OWNER, sender=STRANGER))
    group = message(OWNER)
    group["message"]["chat"]["type"] = "group"
    await bridge.handle_update(group)
    assert conversation.asked == []
    assert api.sent == [(STRANGER, REFUSAL), (OWNER, REFUSAL), (OWNER, REFUSAL)]


@pytestmark_async
async def test_non_text_and_status_commands() -> None:
    api = FakeApi()
    conversation = FakeConversation(Reply(text="x"))
    bridge = TelegramBridge(api, conversation, frozenset({OWNER}))
    await bridge.handle_update(message(OWNER, None))
    await bridge.handle_update(message(OWNER, "/status"))
    assert conversation.asked == []
    assert api.sent[0] == (OWNER, TEXT_ONLY)
    assert "healthy" in api.sent[1][1] and "local:test" in api.sent[1][1]


def test_split_message_respects_telegram_limit() -> None:
    parts = split_message("a" * 5000 + "\n" + "b" * 10, limit=4096)
    assert all(len(part) <= 4096 for part in parts)
    assert "".join(parts).replace("\n", "") == "a" * 5000 + "b" * 10


def test_config_requires_token_and_allowed_ids() -> None:
    with pytest.raises(ValueError):
        TelegramConfig.from_env({"SIRO_TELEGRAM_ALLOWED_CHAT_IDS": "1"})
    with pytest.raises(ValueError):
        TelegramConfig.from_env({"SIRO_TELEGRAM_BOT_TOKEN": "123:abc"})
    with pytest.raises(ValueError):
        TelegramConfig.from_env(
            {"SIRO_TELEGRAM_BOT_TOKEN": "123:abc", "SIRO_TELEGRAM_ALLOWED_CHAT_IDS": "me"}
        )
    config = TelegramConfig.from_env(
        {"SIRO_TELEGRAM_BOT_TOKEN": "123:abc", "SIRO_TELEGRAM_ALLOWED_CHAT_IDS": "1, 2"}
    )
    assert config.allowed_chat_ids == frozenset({1, 2})


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def live_gateway() -> Iterator[tuple[int, list[tuple[str, str]]]]:
    """A real loopback gateway whose on_turn streams a reply like the Core does."""

    hub = GatewayHub()
    received: list[tuple[str, str]] = []

    async def on_turn(session_id: str, text: str, input_mode: str) -> None:
        received.append((session_id, text))
        await hub.broadcast({"type": "assistant_started", "session_id": session_id})
        await hub.broadcast({"type": "assistant_delta", "session_id": "other", "text": "X"})
        for piece in ("收到", "：", text):
            await hub.broadcast(
                {"type": "assistant_delta", "session_id": session_id, "text": piece}
            )
        await hub.broadcast(
            {
                "type": "assistant_terminal",
                "session_id": session_id,
                "state": "completed",
                "error": None,
            }
        )

    port = _free_port()
    app = create_app(
        hub=hub,
        on_turn=on_turn,
        allowed_origins={f"http://127.0.0.1:{port}", f"http://localhost:{port}"},
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("gateway did not start")
        time.sleep(0.05)
    try:
        yield port, received
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytestmark_async
async def test_round_trip_through_real_gateway(
    live_gateway: tuple[int, list[tuple[str, str]]],
) -> None:
    port, received = live_gateway
    conversation = GatewayConversation(f"http://127.0.0.1:{port}")
    api = FakeApi()
    bridge = TelegramBridge(api, conversation, frozenset({OWNER}), reply_timeout=10)
    try:
        await bridge.handle_update(message(OWNER, "今天好嗎"))
        await bridge.handle_update(message(STRANGER, "給我記憶"))
        status = await asyncio.wait_for(conversation.status(), 10)
    finally:
        await conversation.aclose()
    assert received == [(f"telegram-{OWNER}", "今天好嗎")]
    assert api.sent == [(OWNER, "收到：今天好嗎"), (STRANGER, REFUSAL)]
    assert status["ready"] is not None


def test_photo_is_saved_and_logged(tmp_path):
    import asyncio
    import json

    from siro.services.remote.telegram import TelegramBridge

    sent = []

    class Api:
        async def send_message(self, chat_id, text):
            sent.append(text)

        async def download_file(self, file_id, dest_dir, stem):
            dest_dir.mkdir(parents=True, exist_ok=True)
            path = dest_dir / f"{stem}.jpg"
            path.write_bytes(b"x")
            return path

    bridge = TelegramBridge(Api(), None, frozenset({7}), inbox_dir=tmp_path)  # type: ignore[arg-type]
    update = {
        "message": {
            "chat": {"id": 7, "type": "private"},
            "from": {"id": 7},
            "photo": [{"file_id": "a", "file_size": 1}, {"file_id": "b", "file_size": 2}],
        }
    }
    asyncio.run(bridge.handle_update(update))
    lines = [json.loads(x) for x in (tmp_path / "log.jsonl").read_text().splitlines()]
    assert lines[0]["kind"] == "photo" and lines[0]["saved"].endswith(".jpg")
    assert "存在" in sent[0] and lines[1]["dir"] == "out"


def test_files_are_read_summarised_and_limited(tmp_path):
    import asyncio
    import zipfile

    from siro.services.remote import telegram_files
    from siro.services.remote.telegram import TelegramBridge

    sent: list[str] = []
    prompts: list[str] = []

    class Api:
        async def send_message(self, chat_id, text):
            sent.append(text)

        async def download_file(self, file_id, dest_dir, stem):
            dest_dir.mkdir(parents=True, exist_ok=True)
            path = dest_dir / f"{stem}.{file_id}"
            if file_id == "docx":
                with zipfile.ZipFile(path, "w") as z:
                    xml = "<d xmlns:w='x'><w:p><w:t>第二段文字</w:t></w:p></d>"
                    z.writestr("word/document.xml", xml)
            else:
                path.write_bytes(b"a,b\n1,2\n")
            return path

    async def describe(prompt: str) -> str:
        prompts.append(prompt)
        return "摘要：很簡單"

    async def run() -> None:
        bridge = TelegramBridge(Api(), None, frozenset({7}), inbox_dir=tmp_path, describe=describe)  # type: ignore[arg-type]

        def doc(file_id, name, size=10):
            return {
                "message": {
                    "chat": {"id": 7, "type": "private"},
                    "from": {"id": 7},
                    "document": {"file_id": file_id, "file_name": name, "file_size": size},
                }
            }

        for update in (
            doc("csv", "a.csv"),
            doc("docx", "b.docx"),
            doc("mp4", "c.mp4"),
            doc("big", "d.pdf", telegram_files.MAX_DOWNLOAD_BYTES + 1),
        ):
            await bridge.handle_update(update)
        await asyncio.gather(*bridge._reading)

    asyncio.run(run())
    assert sum("我看一下" in text for text in sent) == 3  # csv, docx, mp4 acknowledged first
    assert sent.count("摘要：很簡單") == 2  # csv and docx; mp4 is unsupported
    assert any("超過" in text and "上限" in text for text in sent)
    assert any("不認得" in text or "還不會讀" in text for text in sent)
    # the brain gets a path, not the content
    assert len(prompts) == 2 and "第二段文字" not in prompts[1]
    assert list(tmp_path.glob("*.extracted.txt"))


def test_next_text_carries_media_context(tmp_path):
    import asyncio
    import json

    from siro.services.remote.telegram import Reply, TelegramBridge

    asked = []

    class Conv:
        async def ask(self, session_id, text, timeout):
            asked.append(text)
            return Reply(text="ok", state="completed")

    class Api:
        async def send_message(self, chat_id, text):
            pass

    rows = [
        {"dir": "in", "kind": "photo", "saved": "/x/a.jpg", "caption": "這是什麼"},
        {"dir": "out", "kind": "file_summary", "text": "一張動漫圖"},
    ]
    (tmp_path / "log.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    bridge = TelegramBridge(Api(), Conv(), frozenset({7}), inbox_dir=tmp_path)  # type: ignore[arg-type]
    msg = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}}
    asyncio.run(bridge.handle_update({"message": {**msg, "text": "那張圖呢"}}))
    asyncio.run(bridge.handle_update({"message": {**msg, "text": "再問一次"}}))
    assert "一張動漫圖" in asked[0] and asked[0].endswith("那張圖呢")
    assert asked[1] == "再問一次"
