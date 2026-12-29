# ruff: noqa: RUF001
"""MeloLocalTTS adapter against a fake worker, and FallbackTTS behaviour."""

from __future__ import annotations

import asyncio
import io
import sys
import wave
from pathlib import Path

import pytest

from siro.services.audio.melo_tts import FallbackTTS, MeloLocalTTS, melo_from_env

FAKE_WORKER = r"""
import base64, io, json, sys, wave
ready = {"ready": True, "device": "cpu", "sample_rate": 16000, "mix": float(sys.argv[-1])}
print(json.dumps(ready), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["text"].startswith("壞"):
        print(json.dumps({"error": "ValueError: bad text"}), flush=True)
        continue
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\0\0" * int(1600 * len(req["text"]) / float(req["speed"])))
    print(json.dumps({"audio": base64.b64encode(buf.getvalue()).decode()}), flush=True)
"""


def make_tts(tmp_path: Path, worker_source: str = FAKE_WORKER) -> MeloLocalTTS:
    worker = tmp_path / "worker.py"
    worker.write_text(worker_source, encoding="utf-8")
    for name in ("G.pth", "config.json"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    return MeloLocalTTS(
        Path(sys.executable),
        worker,
        tmp_path / "G.pth",
        tmp_path / "config.json",
        device="cpu",
        mix=0.8,
        startup_timeout=30,
        render_timeout=30,
    )


def frames(audio: bytes) -> int:
    with wave.open(io.BytesIO(audio)) as reader:
        return reader.getnframes()


def test_render_returns_wav_and_reuses_one_worker(tmp_path: Path) -> None:
    tts = make_tts(tmp_path)

    async def run() -> tuple[bytes, bytes, int | None]:
        first = await tts.render("你好。")
        pid = tts._process.pid if tts._process else None
        second = await tts.render("你好。", rate=2.0)  # speed is passed through (worker clamps)
        assert tts._process is not None and tts._process.pid == pid
        await tts.close()
        return first, second, pid

    first, second, _ = asyncio.run(run())
    assert first.startswith(b"RIFF") and second.startswith(b"RIFF")
    assert frames(second) < frames(first)
    assert tts.ready_info["mix"] == 0.8


def test_long_sentence_reply_larger_than_64kb_is_read(tmp_path: Path) -> None:
    # A real 3 s sentence at 44.1 kHz is a ~350 KB reply line; asyncio's default
    # 64 KB line limit made every such sentence fail over to the Qwen fallback.
    tts = make_tts(tmp_path)

    async def run() -> bytes:
        audio = await tts.render("我剛剛幫你把行程整理好了，明天早上九點要開會喔。" * 2)
        await tts.close()
        return audio

    audio = asyncio.run(run())
    assert len(audio) * 4 / 3 > 2 * 64 * 1024  # the base64 reply line was > 128 KB
    assert audio.startswith(b"RIFF")


def test_worker_error_raises_and_fallback_is_used(tmp_path: Path) -> None:
    tts = make_tts(tmp_path)
    calls: list[str] = []

    class Backup:
        async def render(self, text: str, *, rate: float, pitch: float, energy: float) -> bytes:
            calls.append(text)
            return b"RIFFbackup"

    async def run() -> bytes:
        with pytest.raises(RuntimeError, match="bad text"):
            await tts.render("壞掉的句子")
        audio = await FallbackTTS(tts, Backup()).render("壞掉的句子")
        await tts.close()
        return audio

    assert asyncio.run(run()) == b"RIFFbackup"
    assert calls == ["壞掉的句子"]


def test_worker_that_dies_is_restarted(tmp_path: Path) -> None:
    dying = FAKE_WORKER.replace(
        "for line in sys.stdin:", "sys.stdin.readline(); sys.exit(1)\nfor line in sys.stdin:"
    )
    tts = make_tts(tmp_path, dying)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="exited"):
            await tts.render("你好。")
        assert tts._process is None
        with pytest.raises(RuntimeError, match="exited"):
            await tts.render("你好。")  # a new worker was started for the second request

    asyncio.run(run())


def test_fallback_circuit_breaker_skips_broken_primary_during_cooldown() -> None:
    calls = {"primary": 0, "fallback": 0}

    class Broken:
        async def render(self, text: str, *, rate: float, pitch: float, energy: float) -> bytes:
            calls["primary"] += 1
            raise OSError("no device")

    class Backup:
        async def render(self, text: str, *, rate: float, pitch: float, energy: float) -> bytes:
            calls["fallback"] += 1
            return b"RIFFbackup"

    tts = FallbackTTS(Broken(), Backup(), cooldown_seconds=30)

    async def run() -> None:
        assert await tts.render("一") == b"RIFFbackup"
        assert await tts.render("二") == b"RIFFbackup"

    asyncio.run(run())
    assert calls["primary"] == 1
    assert calls["fallback"] == 2


def test_fallback_without_backup_reraises() -> None:
    class Broken:
        async def render(self, text: str, *, rate: float, pitch: float, energy: float) -> bytes:
            raise OSError("no device")

    with pytest.raises(OSError):
        asyncio.run(FallbackTTS(Broken()).render("你好。"))


def test_settings_are_validated(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        MeloLocalTTS(
            Path(sys.executable),
            Path(sys.executable),
            Path(sys.executable),
            Path(sys.executable),
            mix=1.5,
        )
    with pytest.raises(FileNotFoundError):
        MeloLocalTTS(
            tmp_path / "missing", Path(sys.executable), Path(sys.executable), Path(sys.executable)
        )


def test_melo_from_env_is_none_without_model_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("SIRO_MELO_PYTHON", "SIRO_MELO_CHECKPOINT", "SIRO_MELO_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    assert melo_from_env(tmp_path, Path(__file__).parents[2]) is None
