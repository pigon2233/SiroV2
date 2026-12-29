"""Local SIRO voice from the fine-tuned MeloTTS model (2026-11 mix-v2 training).

``MeloLocalTTS`` keeps one ``scripts/melo_tts_worker.py`` process alive in the
separate MeloTTS venv and exchanges one JSON line per sentence (see the worker's
docstring). ``FallbackTTS`` renders with a primary synthesizer and falls back to
a second one (the existing Qwen voice) when the primary fails.

Selected in the gateway with ``SIRO_TTS_ENGINE=melo`` (default) or ``qwen``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Protocol

from siro.services.audio.tts import prepare_spoken_text

logger = logging.getLogger(__name__)

WARM_TEXT = "你好。"
MAX_REPLY_BYTES = 64 * 1024 * 1024


class _Renderer(Protocol):
    async def render(self, text: str, *, rate: float, pitch: float, energy: float) -> bytes: ...


class MeloLocalTTS:
    """Persistent MeloTTS worker speaking as speaker ``siro`` (optionally blended)."""

    def __init__(
        self,
        python: Path,
        worker: Path,
        checkpoint: Path,
        config: Path,
        *,
        device: str = "cuda",
        mix: float = 0.8,
        cwd: Path | None = None,
        startup_timeout: float = 300,
        render_timeout: float = 60,
    ) -> None:
        required = (python, worker, checkpoint, config)
        if any(not path.exists() for path in required):
            raise FileNotFoundError(next(path for path in required if not path.exists()))
        if not 0.0 <= mix <= 1.0:
            raise ValueError("speaker mix must be between 0 and 1")
        if device not in {"cuda", "cpu"}:
            raise ValueError("device must be cuda or cpu")
        self._command = (
            str(python),
            str(worker),
            str(checkpoint),
            str(config),
            "--device",
            device,
            "--mix",
            f"{mix:g}",
        )
        self._cwd = cwd
        self._startup_timeout = startup_timeout
        self._render_timeout = render_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self.ready_info: dict[str, object] = {}

    async def _ensure_worker(self) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is None:
            return self._process
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=self._cwd,
            # One reply line is a whole base64 WAV (~350 KB for 3 s at 44.1 kHz). The default
            # 64 KB line limit raised ValueError on every normal sentence (2026-11-20).
            limit=MAX_REPLY_BYTES,
        )
        try:
            ready = await self._read_json(self._process, self._startup_timeout)
        except Exception:
            await self._kill()
            raise
        if ready.get("ready") is not True:
            await self._kill()
            raise RuntimeError("Melo worker did not become ready")
        self.ready_info = ready
        logger.info("melo worker ready device=%s mix=%s", ready.get("device"), ready.get("mix"))
        return self._process

    @staticmethod
    async def _read_json(process: asyncio.subprocess.Process, timeout: float) -> dict[str, object]:
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), timeout)
        if not line:
            raise RuntimeError("Melo worker exited")
        value = json.loads(line)
        if not isinstance(value, dict):
            raise RuntimeError("invalid Melo worker reply")
        return value

    async def render(
        self, text: str, *, rate: float = 1.0, pitch: float = 0.0, energy: float = 0.5
    ) -> bytes:
        del pitch, energy
        spoken = prepare_spoken_text(text)
        async with self._lock:
            process = await self._ensure_worker()
            assert process.stdin is not None
            process.stdin.write((json.dumps({"text": spoken, "speed": rate}) + "\n").encode())
            await process.stdin.drain()
            try:
                reply = await self._read_json(process, self._render_timeout)
            except Exception:
                await self._kill()  # a stuck or broken worker is restarted on the next request
                raise
        if "audio" not in reply:
            raise RuntimeError(f"Melo render failed: {reply.get('error', 'unknown')}")
        audio = base64.b64decode(str(reply["audio"]))
        if not audio.startswith(b"RIFF"):
            raise RuntimeError("Melo render returned no WAV")
        return audio

    async def warm(self) -> None:
        """Load the model and run one short sentence (the first one is slow)."""
        with contextlib.suppress(Exception):
            await self.render(WARM_TEXT)

    async def _kill(self) -> None:
        process, self._process = self._process, None
        if process is not None and process.returncode is None:
            process.kill()
            with contextlib.suppress(Exception):
                await process.wait()

    async def close(self) -> None:
        process = self._process
        if process is not None and process.returncode is None and process.stdin is not None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                await self._kill()
        self._process = None


class FallbackTTS:
    """Render with ``primary``; on any failure use ``fallback`` (if given).

    After a primary failure the circuit stays open for ``cooldown_seconds`` so a
    broken primary is not retried on every utterance.
    """

    def __init__(
        self,
        primary: _Renderer,
        fallback: _Renderer | None = None,
        *,
        cooldown_seconds: float = 30.0,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._open_until = 0.0

    async def render(
        self, text: str, *, rate: float = 1.0, pitch: float = 0.0, energy: float = 0.5
    ) -> bytes:
        now = time.monotonic()
        if self.fallback is not None and now < self._open_until:
            return await self.fallback.render(text, rate=rate, pitch=pitch, energy=energy)
        try:
            audio = await self.primary.render(text, rate=rate, pitch=pitch, energy=energy)
        except Exception as error:
            if self.fallback is None:
                raise
            self._open_until = time.monotonic() + self.cooldown_seconds
            logger.warning("primary speech failed (%s); using fallback voice", type(error).__name__)
            return await self.fallback.render(text, rate=rate, pitch=pitch, energy=energy)
        self._open_until = 0.0
        return audio

    async def warm(self) -> None:
        warm = getattr(self.primary, "warm", None)
        if callable(warm):
            await warm()

    async def close(self) -> None:
        for synthesizer in (self.primary, self.fallback):
            close = getattr(synthesizer, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    await close()


def melo_from_env(home: Path, project_root: Path) -> MeloLocalTTS | None:
    """Build the Melo adapter from SIRO_MELO_* settings; None when its files are missing."""
    base = home / "siro-voice" / "baselines" / "mix-v2-39000"
    python = Path(
        os.environ.get("SIRO_MELO_PYTHON", str(home / ".venvs" / "melotts" / "bin" / "python"))
    )
    checkpoint = Path(os.environ.get("SIRO_MELO_CHECKPOINT", str(base / "G_39000.pth")))
    config = Path(os.environ.get("SIRO_MELO_CONFIG", str(checkpoint.parent / "config.json")))
    worker = project_root / "scripts" / "melo_tts_worker.py"
    melo_root = Path(os.environ.get("SIRO_MELO_ROOT", str(home / "siro-voice" / "MeloTTS")))
    if not all(path.exists() for path in (python, checkpoint, config, worker)):
        return None
    return MeloLocalTTS(
        python,
        worker,
        checkpoint,
        config,
        # CPU by default: a resident 1.3 GB GPU worker pushed the 6.6 GB chat model out of the
        # 8 GB card, so every reply waited 70-110 s for an Ollama reload (2026-11-20).
        # CPU synthesis is ~4x real time (about 1 s per sentence).
        device=os.environ.get("SIRO_MELO_DEVICE", "cpu"),
        mix=float(os.environ.get("SIRO_MELO_SPEAKER_MIX", "0.8")),
        cwd=melo_root if melo_root.exists() else None,
    )
