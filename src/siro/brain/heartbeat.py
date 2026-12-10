# ruff: noqa: RUF001
"""Daily brain heartbeat: wake the brain once a day to run the workspace's HEARTBEAT.md.

Off unless SIRO_BRAIN_HEARTBEAT=1. After SIRO_BRAIN_HEARTBEAT_HOUR (local, default 3) it runs
the checklist once a day when the brain is free, then records the date. It never speaks to
the owner and never interrupts a running brain task; a failed run is retried after
``RETRY_SECONDS``, not in a tight loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Protocol

from siro.brain.runner import BrainResult

FLAG = "SIRO_BRAIN_HEARTBEAT"
HOUR_FLAG = "SIRO_BRAIN_HEARTBEAT_HOUR"
STATE_FILE = "brain-heartbeat.json"
CHECK_SECONDS = 1800.0
RETRY_SECONDS = 2 * 3600
RUN_TIMEOUT = 900.0

PROMPT = (
    "（系統定時巡檢，不是使用者交辦的事）請讀 HEARTBEAT.md，照清單做。"
    "做完在 memory/{today}.md 追加一小段（做了什麼、有沒有驗證）。"
    "只做清單上的事，不要打擾使用者。最後只回覆一行：OK 加一句摘要；沒有變化就回 OK。"
)

log = logging.getLogger(__name__)


class _Runner(Protocol):
    @property
    def busy(self) -> bool: ...

    def available(self) -> bool: ...

    async def run(self, task: str, *, timeout: float | None = None) -> BrainResult: ...


def enabled(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FLAG, "0") == "1"


class BrainHeartbeat:
    def __init__(
        self,
        runner: _Runner,
        data_dir: Path,
        *,
        hour: int = 3,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if not 0 <= hour <= 23:
            raise ValueError(f"{HOUR_FLAG} must be between 0 and 23")
        self.runner = runner
        self.hour = hour
        self._path = data_dir / STATE_FILE
        self._now = now or (lambda: datetime.now().astimezone())
        self.state = "idle"  # idle | running | done | failed | skipped

    @classmethod
    def from_env(
        cls, runner: _Runner, data_dir: Path, env: Mapping[str, str] | None = None
    ) -> BrainHeartbeat | None:
        values = os.environ if env is None else env
        if not enabled(values):
            return None
        try:
            hour = int(values.get(HOUR_FLAG, "3"))
        except ValueError as error:
            raise ValueError(f"{HOUR_FLAG} must be an integer") from error
        return cls(runner, data_dir, hour=hour)

    # ---- persisted state: only what is needed to avoid running twice a day ----

    def _read(self) -> dict[str, str]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}

    def _write(self, record: dict[str, str]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.warning("brain heartbeat state unavailable", exc_info=True)

    def due(self, moment: datetime | None = None) -> bool:
        moment = moment or self._now()
        record = self._read()
        if moment.hour < self.hour or record.get("done_date") == moment.date().isoformat():
            return False
        attempted = record.get("attempted_at")
        if attempted:
            try:
                last = datetime.fromisoformat(attempted)
            except ValueError:
                return True
            if (moment - last).total_seconds() < RETRY_SECONDS:
                return False
        return True

    async def tick(self) -> str:
        """Run the heartbeat if it is due and the brain is free. Returns the new state."""
        moment = self._now()
        if not self.due(moment):
            return self.state
        if self.runner.busy or not self.runner.available():
            self.state = "skipped"  # not an attempt: look again at the next check
            return self.state
        record = self._read()
        record["attempted_at"] = moment.isoformat(timespec="seconds")
        self._write(record)
        self.state = "running"
        try:
            result = await self.runner.run(
                PROMPT.format(today=moment.date().isoformat()), timeout=RUN_TIMEOUT
            )
        except Exception:  # a heartbeat must never take the gateway down
            log.warning("brain heartbeat failed", exc_info=True)
            self.state = "failed"
            return self.state
        if result.ok:
            record["done_date"] = moment.date().isoformat()
            record["summary"] = result.text.strip()[:200]
            self._write(record)
            self.state = "done"
        else:
            self.state = "failed"
        return self.state

    async def run_forever(self, check_seconds: float = CHECK_SECONDS) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("brain heartbeat tick failed", exc_info=True)
            await asyncio.sleep(check_seconds)
