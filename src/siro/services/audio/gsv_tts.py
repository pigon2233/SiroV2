"""Local SIRO voice from the fine-tuned GPT-SoVITS v2ProPlus model (2026-12 corpus-v3).

``GsvLocalTTS`` keeps one ``scripts/gsv_tts_worker.py`` process alive (using the
GPT-SoVITS venv, including cross-WSL Windows Python when configured) and exchanges
one JSON line per sentence. Selected in the gateway with ``SIRO_TTS_ENGINE=gsv``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path

from siro.services.audio.tts import prepare_spoken_text

logger = logging.getLogger(__name__)

WARM_TEXT = "你好。"
MAX_REPLY_BYTES = 64 * 1024 * 1024
DEFAULT_REF_TEXT = "这部电影的配乐像是时光机，带我回到青春。"  # noqa: RUF001
_WSL_MNT = re.compile(r"^/mnt/([a-zA-Z])/(.*)$")
_LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
_RAM_TRIM_TRUE = {"1", "true", "yes", "on"}


def gsv_ram_trim_enabled(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return values.get("SIRO_GSV_RAM_TRIM", "").strip().lower() in _RAM_TRIM_TRUE


def gsv_worker_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy the parent environment and apply opt-in glibc arena limits before spawn."""
    worker_env = dict(os.environ if base is None else base)
    if Path("/usr/share/nltk_data").is_dir() and not worker_env.get("NLTK_DATA"):
        worker_env["NLTK_DATA"] = "/usr/share/nltk_data"
    if gsv_ram_trim_enabled(worker_env):
        worker_env.setdefault("MALLOC_ARENA_MAX", "2")
        worker_env["SIRO_GSV_RAM_TRIM"] = "1"
    return worker_env


def is_git_lfs_pointer(path: Path) -> bool:
    """True when ``path`` is a Git LFS pointer rather than the real weight bytes."""
    try:
        with path.open("rb") as handle:
            return handle.read(len(_LFS_POINTER_PREFIX)) == _LFS_POINTER_PREFIX
    except OSError:
        return False


def is_usable_weight_file(path: Path) -> bool:
    return path.is_file() and not is_git_lfs_pointer(path)


def _to_worker_arg(path: Path, *, windows_python: bool) -> str:
    raw = str(path)
    if windows_python:
        match = _WSL_MNT.match(raw)
        if match:
            drive = match.group(1).upper()
            rest = match.group(2).replace("/", "\\")
            return f"{drive}:\\{rest}"
    return raw


class GsvLocalTTS:
    """Persistent GPT-SoVITS worker speaking as the fine-tuned SIRO v3 voice."""

    def __init__(
        self,
        python: Path,
        worker: Path,
        gsv_root: Path,
        gpt_weights: Path,
        sovits_weights: Path,
        ref_audio: Path,
        *,
        ref_text: str = DEFAULT_REF_TEXT,
        version: str = "v2ProPlus",
        device: str = "cuda",
        cwd: Path | None = None,
        startup_timeout: float = 300,
        render_timeout: float = 60,
    ) -> None:
        required = (python, worker, gsv_root, gpt_weights, sovits_weights, ref_audio)
        if any(not path.exists() for path in required):
            raise FileNotFoundError(next(path for path in required if not path.exists()))
        for weight in (gpt_weights, sovits_weights):
            if is_git_lfs_pointer(weight):
                raise FileNotFoundError(f"Git LFS pointer is not a usable weight file: {weight}")
        if device not in {"cuda", "cpu"}:
            raise ValueError("device must be cuda or cpu")
        win_py = str(python).lower().endswith(".exe")
        self._command = (
            str(python),
            _to_worker_arg(worker, windows_python=win_py),
            _to_worker_arg(gsv_root, windows_python=win_py),
            _to_worker_arg(gpt_weights, windows_python=win_py),
            _to_worker_arg(sovits_weights, windows_python=win_py),
            _to_worker_arg(ref_audio, windows_python=win_py),
            "--ref-text",
            ref_text,
            "--version",
            version,
            "--device",
            device,
        )
        self._cwd = cwd
        self._startup_timeout = startup_timeout
        self._render_timeout = render_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: str = ""
        self._lock = asyncio.Lock()
        self.ready_info: dict[str, object] = {}

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            self._stderr_tail = (self._stderr_tail + chunk.decode("utf-8", errors="replace"))[
                -1000:
            ]

    async def _ensure_worker(self) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is None:
            return self._process
        worker_env = gsv_worker_environment()
        self._stderr_tail = ""
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self._cwd,
            env=worker_env,
            limit=MAX_REPLY_BYTES,
        )
        if self._process.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(self._process.stderr))
        try:
            ready = await self._read_json(self._process, self._startup_timeout)
        except Exception:
            if self._stderr_task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._stderr_task, 1.0)
            if self._stderr_tail.strip():
                logger.warning("gsv worker startup stderr: %s", self._stderr_tail[-400:].strip())
            await self._kill()
            raise
        if ready.get("ready") is not True:
            await self._kill()
            raise RuntimeError("GSV worker did not become ready")
        self.ready_info = ready
        logger.info(
            "gsv worker ready device=%s version=%s", ready.get("device"), ready.get("version")
        )
        return self._process

    @staticmethod
    async def _read_json(process: asyncio.subprocess.Process, timeout: float) -> dict[str, object]:
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), timeout)
        if not line:
            raise RuntimeError("GSV worker exited")
        value = json.loads(line)
        if not isinstance(value, dict):
            raise RuntimeError("invalid GSV worker reply")
        return value

    async def render(
        self, text: str, *, rate: float = 1.0, pitch: float = 0.0, energy: float = 0.5
    ) -> bytes:
        del pitch, energy
        spoken = prepare_spoken_text(text)
        async with self._lock:
            process: asyncio.subprocess.Process | None = None
            sent = False
            try:
                process = await self._ensure_worker()
                assert process.stdin is not None
                process.stdin.write((json.dumps({"text": spoken, "speed": rate}) + "\n").encode())
                # Mark the request in flight before drain: cancellation during drain
                # still leaves a reply that the next render would otherwise consume.
                sent = True
                await process.stdin.drain()
                reply = await self._read_json(process, self._render_timeout)
            except asyncio.CancelledError:
                # Keep the warm worker: drain the in-flight reply so it cannot become
                # the next utterance. Shield the drain so a second cancel cannot skip it.
                if sent and process is not None and process.returncode is None:
                    await self._drain_cancelled_reply(process)
                elif self._process is not None and not self.ready_info:
                    await self._kill()
                raise
            except Exception:
                await self._kill()
                raise
        if "audio" not in reply:
            raise RuntimeError(f"GSV render failed: {reply.get('error', 'unknown')}")
        audio = base64.b64decode(str(reply["audio"]))
        if not audio.startswith(b"RIFF"):
            raise RuntimeError("GSV render returned no WAV")
        return audio

    async def _drain_cancelled_reply(self, process: asyncio.subprocess.Process) -> None:
        drain = asyncio.create_task(self._read_json(process, self._render_timeout))
        try:
            await asyncio.shield(drain)
        except asyncio.CancelledError:
            try:
                await drain
            except Exception:
                await self._kill()
            raise
        except Exception:
            await self._kill()

    async def warm(self) -> None:
        """Load the model and run one short sentence to prefill reference caches."""
        with contextlib.suppress(Exception):
            await self.render(WARM_TEXT)

    async def _kill(self) -> None:
        process, self._process = self._process, None
        task, self._stderr_task = self._stderr_task, None
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def close(self) -> None:
        process = self._process
        task, self._stderr_task = self._stderr_task, None
        if process is not None and process.returncode is None and process.stdin is not None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                await self._kill()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._process = None


def gsv_from_env(home: Path, project_root: Path) -> GsvLocalTTS | None:
    """Build the GPT-SoVITS adapter from SIRO_GSV_* settings; None when its files are missing."""
    del home
    default_root = Path("/mnt/e/GPT-SoVITS") if os.name != "nt" else Path(r"E:\GPT-SoVITS")
    default_work = Path("/mnt/e/siro-gsv-v3") if os.name != "nt" else Path(r"E:\siro-gsv-v3")
    repo_weights = project_root / "models" / "siro-gsv-v3"
    gsv_root = Path(os.environ.get("SIRO_GSV_ROOT", str(default_root)))
    win_py = gsv_root / ".venv" / "Scripts" / "python.exe"
    posix_py = gsv_root / ".venv" / "bin" / "python"
    default_py = win_py if win_py.exists() or not posix_py.exists() else posix_py
    python = Path(os.environ.get("SIRO_GSV_PYTHON", str(default_py)))
    default_gpt = (
        repo_weights / "siro_v3-e12.ckpt"
        if is_usable_weight_file(repo_weights / "siro_v3-e12.ckpt")
        else default_work / "GPT_weights" / "siro_v3-e12.ckpt"
    )
    default_sovits = (
        repo_weights / "siro_v3_e8_s7248.pth"
        if is_usable_weight_file(repo_weights / "siro_v3_e8_s7248.pth")
        else default_work / "SoVITS_weights" / "siro_v3_e8_s7248.pth"
    )
    default_ref = (
        repo_weights / "s0002.wav"
        if (repo_weights / "s0002.wav").is_file()
        else default_work / "wavs" / "s0002.wav"
    )
    gpt_weights = Path(os.environ.get("SIRO_GSV_GPT_WEIGHTS", str(default_gpt)))
    sovits_weights = Path(os.environ.get("SIRO_GSV_SOVITS_WEIGHTS", str(default_sovits)))
    ref_audio = Path(os.environ.get("SIRO_GSV_REF_AUDIO", str(default_ref)))
    worker = project_root / "scripts" / "gsv_tts_worker.py"
    required = (python, worker, gsv_root, gpt_weights, sovits_weights, ref_audio)
    if not all(p.exists() for p in required):
        return None
    if not is_usable_weight_file(gpt_weights) or not is_usable_weight_file(sovits_weights):
        return None
    return GsvLocalTTS(
        python,
        worker,
        gsv_root,
        gpt_weights,
        sovits_weights,
        ref_audio,
        ref_text=os.environ.get("SIRO_GSV_REF_TEXT", DEFAULT_REF_TEXT),
        version=os.environ.get("SIRO_GSV_VERSION", "v2ProPlus"),
        device=os.environ.get("SIRO_GSV_DEVICE", "cuda"),
    )
