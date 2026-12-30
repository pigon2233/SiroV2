# ruff: noqa: RUF001
"""L6 Telegram bridge: owner-only chat with SIRO through Telegram.

The bridge is a separate process and a plain client of the loopback gateway. Each
Telegram text goes to `POST /v1/conversations/<session>/turns`, the same Core path the
web chat uses, and the reply is read from the `/ws/control` event stream. The bridge
holds no business logic, never logs message text, and keeps the bot token out of logs.

Environment (put secrets in the laptop's .env.local, never in Git):
  SIRO_TELEGRAM_BOT_TOKEN         bot token from @BotFather
  SIRO_TELEGRAM_ALLOWED_CHAT_IDS  comma-separated numeric ids allowed to talk to her
  SIRO_GATEWAY_PORT               loopback gateway port (default 8000)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import websockets

from siro.core.addressing import owner_name
from siro.services.remote import telegram_files

LOGGER = logging.getLogger("siro.telegram")
TELEGRAM_TEXT_LIMIT = 4096


REFUSAL = "抱歉，我只跟我的主人聊天。"


def refusal() -> str:
    name = owner_name()
    return f"抱歉，我只跟{name}聊天。" if name else REFUSAL


TEXT_ONLY = "我現在只看得懂文字訊息喔。"
BUSY_FAILURE = "我這邊連不上自己的大腦服務，等一下再試試看。"
TIMEOUT_NOTICE = "我想太久了，這次先停在這裡。"
HELP = "直接傳文字給我就可以聊天。/status 看我的狀態。"


class GatewayError(Exception):
    """The loopback gateway refused or failed the request."""


@dataclass(frozen=True)
class TelegramConfig:
    token: str
    allowed_chat_ids: frozenset[int]
    gateway_port: int = 8000
    reply_timeout_seconds: float = 180.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> TelegramConfig:
        token = environ.get("SIRO_TELEGRAM_BOT_TOKEN", "").strip()
        if not token or ":" not in token:
            raise ValueError("SIRO_TELEGRAM_BOT_TOKEN is missing or malformed")
        ids_text = environ.get("SIRO_TELEGRAM_ALLOWED_CHAT_IDS", "")
        try:
            ids = frozenset(int(item) for item in ids_text.split(",") if item.strip())
        except ValueError as error:
            raise ValueError("SIRO_TELEGRAM_ALLOWED_CHAT_IDS must be numeric ids") from error
        if not ids:
            raise ValueError("SIRO_TELEGRAM_ALLOWED_CHAT_IDS must list at least one chat id")
        port = int(environ.get("SIRO_GATEWAY_PORT", "8000"))
        return cls(token=token, allowed_chat_ids=ids, gateway_port=port)


@dataclass
class Reply:
    text: str = ""
    notices: list[str] = field(default_factory=list)
    state: str | None = None
    error: str | None = None


class Conversation(Protocol):
    async def ask(self, session_id: str, text: str, timeout: float) -> Reply: ...

    async def status(self) -> dict[str, Any]: ...


class TelegramApi(Protocol):
    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]: ...

    async def send_message(self, chat_id: int, text: str) -> None: ...


ControlConnect = Callable[[str, str], Awaitable[Any]]


async def _default_connect(url: str, origin: str) -> Any:
    return await websockets.connect(url, origin=origin, max_size=2**20)  # type: ignore[arg-type]


class GatewayConversation:
    """Talk to the loopback gateway exactly like the web page does."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        connect: ControlConnect = _default_connect,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.origin = self.base_url
        self._client = client or httpx.AsyncClient(base_url=self.base_url, timeout=30)
        self._connect = connect
        self._clock = clock
        self._token: str | None = None
        self._renew_at = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _session_token(self) -> str:
        if self._token is not None and self._clock() < self._renew_at:
            return self._token
        response = await self._client.post("/v1/session", headers={"Origin": self.origin})
        if response.status_code != 200:
            raise GatewayError(f"session bootstrap failed: HTTP {response.status_code}")
        data = response.json()
        ttl = float(data["expires_in_seconds"])
        self._token = str(data["token"])
        self._renew_at = self._clock() + ttl - min(ttl * 0.1, 15.0)
        return self._token

    async def status(self) -> dict[str, Any]:
        ready = await self._client.get("/health/ready")
        token = await self._session_token()
        runtime = await self._client.get(
            "/v1/runtime", headers={"Authorization": f"Bearer {token}"}
        )
        result: dict[str, Any] = {"ready": ready.json() if ready.status_code == 200 else None}
        if runtime.status_code == 200:
            data = runtime.json()
            result["routes"] = data.get("routes", {})
            result["kill_switches"] = data.get("kill_switches", {})
        return result

    async def ask(self, session_id: str, text: str, timeout: float) -> Reply:
        token = await self._session_token()
        ws_url = "ws" + self.base_url.removeprefix("http") + "/ws/control"
        reply = Reply()
        try:
            async with asyncio.timeout(timeout):
                socket = await self._connect(ws_url, self.origin)
                try:
                    await socket.send(json.dumps({"type": "authenticate", "token": token}))
                    # The hub registers the channel before its first (snapshot) message;
                    # posting earlier could miss the start of the reply.
                    await socket.recv()
                    posting = asyncio.create_task(
                        self._client.post(
                            f"/v1/conversations/{session_id}/turns",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"text": text, "input_mode": "text"},
                            timeout=timeout,
                        )
                    )
                    try:
                        await self._collect(socket, session_id, reply, posting)
                    finally:
                        if not posting.done():
                            posting.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await posting
                finally:
                    with contextlib.suppress(Exception):
                        await socket.close()
        except TimeoutError:
            reply.state = "timeout"
        return reply

    @staticmethod
    async def _collect(
        socket: Any, session_id: str, reply: Reply, posting: asyncio.Task[httpx.Response]
    ) -> None:
        receiving: asyncio.Task[Any] = asyncio.create_task(socket.recv())
        posted = False
        try:
            while True:
                waiting: set[asyncio.Future[Any]] = {receiving}
                if not posted:
                    waiting.add(posting)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if not posted and posting in done:
                    posted = True
                    response = posting.result()
                    if response.status_code != 200:
                        raise GatewayError(f"turn rejected: HTTP {response.status_code}")
                if receiving not in done:
                    continue
                try:
                    raw = receiving.result()
                except Exception as error:
                    raise GatewayError("control channel closed before the reply") from error
                receiving = asyncio.create_task(socket.recv())
                if _apply_event(raw, session_id, reply):
                    return
        finally:
            receiving.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await receiving


def _apply_event(raw: Any, session_id: str, reply: Reply) -> bool:
    """Fold one control event into the reply; True once the turn has finished."""

    try:
        event = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(event, dict) or event.get("session_id") != session_id:
        return False
    kind = event.get("type")
    text = event.get("text")
    if kind == "assistant_delta" and isinstance(text, str):
        reply.text += text
    elif kind == "assistant_route_notice" and isinstance(text, str):
        if text not in reply.notices:
            reply.notices.append(text)
    elif kind == "assistant_terminal":
        reply.state = str(event.get("state"))
        error = event.get("error")
        reply.error = None if error is None else str(error)
        return True
    return False


class BotApi:
    """Minimal Telegram Bot API client over httpx (long polling, text replies)."""

    def __init__(self, token: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=f"https://api.telegram.org/bot{token}", timeout=60
        )
        self._file_base = f"https://api.telegram.org/file/bot{token}/"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": '["message"]'}
        if offset is not None:
            params["offset"] = offset
        response = await self._client.get("/getUpdates", params=params, timeout=timeout + 10)
        if response.status_code == 409:
            raise TelegramConflict
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError("Telegram getUpdates returned ok=false")
        result = data.get("result", [])
        return [item for item in result if isinstance(item, dict)]

    async def send_message(self, chat_id: int, text: str) -> None:
        response = await self._client.post("/sendMessage", json={"chat_id": chat_id, "text": text})
        response.raise_for_status()

    async def download_file(self, file_id: str, dest_dir: Path, stem: str) -> Path:
        """Fetch a Telegram file into dest_dir (never logs the token-bearing URL)."""

        response = await self._client.get("/getFile", params={"file_id": file_id})
        response.raise_for_status()
        remote = str(response.json()["result"]["file_path"])
        data = await self._client.get(self._file_base + remote, timeout=120)
        data.raise_for_status()
        suffix = Path(remote).suffix
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"{stem}{suffix}"
        path.write_bytes(data.content)
        return path


class BrainDescriber:
    """Ask the background brain (Claude, loopback only) to open a saved file and summarise it."""

    def __init__(self, port: int, timeout: float = 240.0) -> None:
        self._url = f"http://127.0.0.1:{port}/v1/brain/task"
        self._timeout = timeout

    async def __call__(self, prompt: str) -> str:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(self._url, json={"task": prompt, "wait": True})
        if response.status_code != 200:
            raise GatewayError(f"brain task rejected: HTTP {response.status_code}")
        data = response.json()
        if data.get("kind") != "done":
            raise GatewayError(f"brain did not finish: {data.get('kind')}")
        return str(data.get("text", ""))


class TelegramConflict(Exception):
    """Another program is polling the same bot token."""


def split_message(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    text = text.strip()
    if not text:
        return []
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def format_status(status: Mapping[str, Any]) -> str:
    ready = status.get("ready") or {}
    lines = [f"服務狀態：{ready.get('state', '連不上')}"]
    routes = status.get("routes") or {}
    if routes.get("model"):
        lines.append(f"目前的大腦：{routes['model']}")
    switches = status.get("kill_switches") or {}
    off = [name for name, enabled in switches.items() if enabled is False]
    if off:
        lines.append("已關閉：" + "、".join(sorted(off)))
    return "\n".join(lines)


class TelegramBridge:
    def __init__(
        self,
        api: TelegramApi,
        conversation: Conversation,
        allowed_chat_ids: frozenset[int],
        *,
        reply_timeout: float = 180.0,
        inbox_dir: Path | None = None,
        describe: Callable[[str], Awaitable[str]] | None = None,
    ) -> None:
        self.inbox_dir = inbox_dir
        self.describe = describe
        self._reading: set[asyncio.Task[None]] = set()
        self.api = api
        self.conversation = conversation
        self.allowed = allowed_chat_ids
        self.reply_timeout = reply_timeout
        self._lock = asyncio.Lock()

    def authorized(self, message: Mapping[str, Any]) -> bool:
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        return (
            chat.get("type") == "private"
            and chat.get("id") in self.allowed
            and sender.get("id") in self.allowed
            and not sender.get("is_bot", False)
        )

    def _record(self, direction: str, **fields: Any) -> None:
        """Append one line to <inbox>/log.jsonl; never raises, never stores the token."""

        if self.inbox_dir is None:
            return
        entry = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "dir": direction}
        entry.update(fields)
        try:
            self.inbox_dir.mkdir(parents=True, exist_ok=True)
            with (self.inbox_dir / "log.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            LOGGER.warning("could not write the telegram log")

    def _media_context(self, limit: int = 3000) -> str:
        """Notes about files sent / summaries given since the last typed message.

        Those never go through the chat turn, so the model would not remember them; the
        next typed message carries them in front. Read from log.jsonl, so it survives
        a bridge restart.
        """

        if self.inbox_dir is None:
            return ""
        try:
            lines = (self.inbox_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()[-60:]
        except OSError:
            return ""
        notes: list[str] = []
        for raw in reversed(lines):
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if entry.get("dir") == "in" and entry.get("kind") == "text":
                break
            if entry.get("dir") == "in" and entry.get("saved"):
                caption = entry.get("caption") or ""
                notes.append(f"庫洛米傳了{entry.get('kind')}（{entry['saved']}）{caption}")
            elif entry.get("dir") == "out" and entry.get("kind") == "file_summary":
                notes.append(f"我（SIRO）看完後回覆：{str(entry.get('text'))[:1200]}")
        if not notes:
            return ""
        body = "\n".join(reversed(notes))[:limit]
        return f"[Telegram 前情，不是庫洛米打的字：\n{body}\n]\n\n"

    async def _say(self, chat_id: int, text: str, *, kind: str = "reply") -> None:
        try:
            await self.api.send_message(chat_id, text)
        except Exception as error:
            self._record("out", kind=kind, text=text, ok=False, error=type(error).__name__)
            raise
        self._record("out", kind=kind, text=text, ok=True)

    async def _handle_media(self, chat_id: int, message: Mapping[str, Any]) -> None:
        """Save a photo/file/voice/video into the inbox and tell the owner where it went."""

        kind = file_id = name = None
        size = None
        if message.get("photo"):
            best = message["photo"][-1]
            kind, file_id, size = "photo", best.get("file_id"), best.get("file_size")
        else:
            media_keys = (
                "document",
                "voice",
                "audio",
                "video",
                "video_note",
                "animation",
                "sticker",
            )
            for key in media_keys:
                item = message.get(key)
                if isinstance(item, dict):
                    kind, file_id = key, item.get("file_id")
                    name, size = item.get("file_name"), item.get("file_size")
                    break
        caption = message.get("caption") if isinstance(message.get("caption"), str) else None
        if isinstance(size, int) and size > telegram_files.MAX_DOWNLOAD_BYTES:
            self._record(
                "in",
                kind=kind,
                name=name,
                size=size,
                caption=caption,
                saved=None,
                error="too large",
            )
            max_mb = telegram_files.MAX_DOWNLOAD_BYTES // 2**20
            await self._say(
                chat_id,
                f"這個檔案有 {size // 2**20}MB，超過 {max_mb}MB 上限，我沒收。",
                kind="notice",
            )
            return
        if kind is None or not isinstance(file_id, str) or self.inbox_dir is None:
            self._record("in", kind=kind or "unsupported", caption=caption, saved=None)
            await self._say(chat_id, TEXT_ONLY, kind="notice")
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = f"{stamp}-{kind}"
        try:
            path = await self.api.download_file(file_id, self.inbox_dir, stem)  # type: ignore[attr-defined]
        except Exception as error:
            self._record(
                "in",
                kind=kind,
                name=name,
                size=size,
                caption=caption,
                saved=None,
                error=type(error).__name__,
            )
            await self._say(
                chat_id,
                f"我收到你傳的{kind}了，但存檔失敗（{type(error).__name__}），可能是網路不穩，再傳一次看看。",
                kind="notice",
            )
            return
        self._record("in", kind=kind, name=name, size=size, caption=caption, saved=str(path))
        note = f"收到了，{kind} 存在 {path}。"
        if kind in ("voice", "audio", "video_note"):
            note += "語音我暫時不能轉成文字，先幫你存起來。"
        elif self.describe is None:
            note += "我之後可以請背景大腦看。"
        else:
            note = "收到，我看一下（大概要半分鐘到一分鐘）。"
        await self._say(chat_id, note, kind="notice")
        if kind not in ("voice", "audio", "video_note") and self.describe is not None:
            task = asyncio.create_task(self._read_saved(chat_id, path, caption or ""))
            self._reading.add(task)
            task.add_done_callback(self._reading.discard)

    async def _read_saved(self, chat_id: int, path: Path, caption: str) -> None:
        """Have the background brain open the saved file and answer with a summary."""

        try:
            item = await asyncio.to_thread(telegram_files.prepare, path)
            if item.path is None:
                text = f"{item.note}。檔案存在 {path}。"
            else:
                assert self.describe is not None
                text = (await self.describe(telegram_files.brain_prompt(item, caption))).strip()
                text = text or "我看了，但沒有得到內容。"
        except Exception as error:
            LOGGER.warning("reading a Telegram file failed: %s", type(error).__name__)
            text = f"這個檔案我沒讀成功（{type(error).__name__}），檔案還在 {path}。"
        for part in split_message(text):
            await self._say(chat_id, part, kind="file_summary")

    async def handle_update(self, update: Mapping[str, Any]) -> None:
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat_id = (message.get("chat") or {}).get("id")
        if not isinstance(chat_id, int):
            return
        if not self.authorized(message):
            LOGGER.warning("refused a Telegram message from an unauthorised chat")
            self._record("in", kind="refused")
            await self.api.send_message(chat_id, refusal())
            return
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            await self._handle_media(chat_id, message)
            return
        context = self._media_context()
        self._record("in", kind="text", text=text.strip()[:32_768])
        command = text.strip().split()[0].split("@")[0].lower()
        if command in ("/start", "/help"):
            await self.api.send_message(chat_id, HELP)
            return
        if command == "/status":
            try:
                status = await self.conversation.status()
            except Exception:
                LOGGER.exception("status lookup failed")
                status = {}
            await self.api.send_message(chat_id, format_status(status))
            return
        async with self._lock:
            try:
                reply = await self.conversation.ask(
                    f"telegram-{chat_id}",
                    (context + text.strip())[:32_768],
                    self.reply_timeout,
                )
            except Exception as error:
                LOGGER.warning("gateway turn failed: %s", type(error).__name__)
                self._record("error", stage="gateway turn", error=type(error).__name__)
                await self._say(chat_id, BUSY_FAILURE, kind="failure")
                return
        if reply.state not in (None, "completed") or reply.error:
            self._record("error", stage="reply", state=reply.state, error=reply.error)
        for notice in reply.notices:
            await self._say(chat_id, notice, kind="notice")
        parts = split_message(reply.text)
        if reply.state == "timeout":
            parts.append(TIMEOUT_NOTICE)
        elif not parts and reply.state not in (None, "completed"):
            parts.append(BUSY_FAILURE)
        for part in parts:
            await self._say(chat_id, part)

    async def run(self, stop: asyncio.Event, *, poll_timeout: int = 30) -> None:
        offset: int | None = None
        while not stop.is_set():
            try:
                updates = await self.api.get_updates(offset, poll_timeout)
            except TelegramConflict:
                LOGGER.error(
                    "another program is polling this bot token; stop it first (retrying in 30s)"
                )
                await _sleep_or_stop(stop, 30)
                continue
            except Exception as error:
                LOGGER.warning("Telegram polling failed: %s", type(error).__name__)
                await _sleep_or_stop(stop, 5)
                continue
            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    offset = update_id + 1
                try:
                    await self.handle_update(update)
                except Exception as error:
                    LOGGER.warning("Telegram update failed: %s", type(error).__name__)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def serve(config: TelegramConfig) -> None:
    api = BotApi(config.token)
    conversation = GatewayConversation(f"http://127.0.0.1:{config.gateway_port}")
    bridge = TelegramBridge(
        api,
        conversation,
        config.allowed_chat_ids,
        reply_timeout=config.reply_timeout_seconds,
        describe=BrainDescriber(config.gateway_port),
        inbox_dir=Path(
            os.environ.get("SIRO_TELEGRAM_INBOX_DIR", "/home/siro/siro/brain/inbox/telegram")
        ),
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    LOGGER.info("Telegram bridge started for %d allowed chat(s)", len(config.allowed_chat_ids))
    try:
        await bridge.run(stop)
    finally:
        await api.aclose()
        await conversation.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs full request URLs at INFO; the Telegram URL contains the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(serve(TelegramConfig.from_env(os.environ)))


if __name__ == "__main__":
    main()
