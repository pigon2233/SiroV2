"""Long-lived siro-hands.exe process: one JSON request per line, one JSON reply per line."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

BIN_ENV = "SIRO_HANDS_BIN"
REQUEST_TIMEOUT = 10.0


class HandsError(RuntimeError):
    pass


def default_binary() -> Path:
    root = Path(__file__).resolve().parents[4]
    return root / "tools" / "siro-hands" / "target" / "release" / "siro-hands.exe"


def binary_from_env(env: dict[str, str] | None = None) -> Path:
    values = os.environ if env is None else env
    return Path(values[BIN_ENV]) if values.get(BIN_ENV) else default_binary()


class HandsClient:
    def __init__(self, binary: Path, *, timeout: float = REQUEST_TIMEOUT) -> None:
        self._binary = binary
        self._timeout = timeout
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return self._binary.is_file()

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._process is None or self._process.returncode is not None:
            self._process = await asyncio.create_subprocess_exec(
                str(self._binary),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=8 * 1024 * 1024,  # a big tree is one long line
            )
        return self._process

    async def request(self, op: str, **fields: Any) -> dict[str, Any]:
        async with self._lock:
            process = await self._ensure()
            assert process.stdin is not None and process.stdout is not None
            line = json.dumps({"op": op, **fields}, ensure_ascii=False) + "\n"
            try:
                process.stdin.write(line.encode("utf-8"))
                await process.stdin.drain()
                raw = await asyncio.wait_for(process.stdout.readline(), self._timeout)
            except (TimeoutError, ConnectionError, BrokenPipeError) as error:
                await self.close()
                raise HandsError(f"siro-hands did not answer {op}") from error
            if not raw:
                await self.close()
                raise HandsError("siro-hands exited")
            reply = json.loads(raw.decode("utf-8", "replace"))
            if not isinstance(reply, dict):
                raise HandsError("siro-hands sent a non-object reply")
            if not reply.get("ok"):
                raise HandsError(str(reply.get("error", "unknown error")))
            return reply

    async def close(self) -> None:
        process, self._process = self._process, None
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
