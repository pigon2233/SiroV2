# ruff: noqa: RUF001
"""GsvLocalTTS adapter against a fake worker, path conversion, and env discovery."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import wave
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.types import Message, Scope

from siro.services.audio.gsv_tts import (
    GsvLocalTTS,
    _to_worker_arg,
    gsv_from_env,
    gsv_ram_trim_enabled,
    gsv_worker_environment,
    is_git_lfs_pointer,
)
from siro.services.audio.melo_tts import FallbackTTS
from siro.services.presentation.gateway_hub import GatewayState
from siro.services.presentation.routes_audio import register_audio_routes

FAKE_WORKER = r"""
import base64, io, json, sys, wave
ready = {"ready": True, "device": "cuda", "sample_rate": 32000, "version": "v2ProPlus"}
print(json.dumps(ready), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["text"].startswith("壞"):
        print(json.dumps({"error": "ValueError: bad text"}), flush=True)
        continue
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(32000)
        w.writeframes(b"\0\0" * int(3200 * len(req["text"]) / float(req["speed"])))
    print(json.dumps({"audio": base64.b64encode(buf.getvalue()).decode()}), flush=True)
"""


def make_tts(tmp_path: Path, worker_source: str = FAKE_WORKER) -> GsvLocalTTS:
    worker = tmp_path / "worker.py"
    worker.write_text(worker_source, encoding="utf-8")
    gsv_root = tmp_path / "GPT-SoVITS"
    gsv_root.mkdir(exist_ok=True)
    for name in ("siro.ckpt", "siro.pth", "ref.wav"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    return GsvLocalTTS(
        Path(sys.executable),
        worker,
        gsv_root,
        tmp_path / "siro.ckpt",
        tmp_path / "siro.pth",
        tmp_path / "ref.wav",
        ref_text="參考音檔文字。",
        version="v2ProPlus",
        device="cuda",
        startup_timeout=30,
        render_timeout=30,
    )


def frames(audio: bytes) -> int:
    with wave.open(io.BytesIO(audio)) as reader:
        return int(reader.getnframes())


def test_render_returns_wav_and_reuses_one_worker(tmp_path: Path) -> None:
    tts = make_tts(tmp_path)

    async def run() -> tuple[bytes, bytes, int | None]:
        first = await tts.render("你好。")
        pid = tts._process.pid if tts._process else None
        second = await tts.render("你好。", rate=2.0)
        assert tts._process is not None and tts._process.pid == pid
        await tts.close()
        return first, second, pid

    first, second, _ = asyncio.run(run())
    assert first.startswith(b"RIFF") and second.startswith(b"RIFF")
    assert frames(second) < frames(first)
    assert tts.ready_info["version"] == "v2ProPlus"


def test_long_sentence_reply_larger_than_64kb_is_read(tmp_path: Path) -> None:
    tts = make_tts(tmp_path)

    async def run() -> bytes:
        audio = await tts.render("我剛剛幫你把行程整理好了，明天早上九點要開會喔。" * 2)
        await tts.close()
        return audio

    audio = asyncio.run(run())
    assert len(audio) * 4 / 3 > 2 * 64 * 1024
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
            await tts.render("你好。")

    asyncio.run(run())


@pytest.mark.asyncio
async def test_disconnect_reaps_only_the_active_gsv_worker(tmp_path: Path) -> None:
    tts = make_tts(
        tmp_path,
        FAKE_WORKER.replace(
            'if req["text"].startswith("壞"):',
            'if req["text"].startswith("舊"):\n'
            '        print("in-flight", file=sys.stderr, flush=True)\n'
            "        import time; time.sleep(0.2)\n"
            '    if req["text"].startswith("壞"):',
        ),
    )
    state = GatewayState()
    state.routes["tts"] = "local:gsv-v2proplus:siro-v3+fallback:local:synthetic"
    app = FastAPI()
    register_audio_routes(
        app,
        gateway_state=state,
        require_origin=lambda _: None,
        require_token=lambda _: None,
        speech_to_text=None,
        fallback_speech_to_text=None,
        text_to_speech=FallbackTTS(tts),
    )
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/audio/speech",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    sent = False
    disconnected = asyncio.Event()

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": json.dumps({"text": "舊語音"}).encode()}
        if disconnected.is_set():
            return {"type": "http.disconnect"}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        pytest.fail(f"unexpected response {message['type']}")

    task = asyncio.create_task(app(scope, receive, send))
    try:
        async with asyncio.timeout(5):
            while "in-flight" not in tts._stderr_tail:
                await asyncio.sleep(0.005)
            worker = tts._process
            queued = asyncio.create_task(tts.render("排隊"))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            assert worker is not None and worker.returncode is None
            disconnected.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            # Cancel drains the in-flight reply and keeps the warm worker alive.
            assert worker is not None and worker.returncode is None and tts._process is worker
            fresh = await tts.render("新語音")
            assert fresh.startswith(b"RIFF")
            assert tts._process is worker
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await tts.close()


def test_settings_are_validated(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="device"):
        GsvLocalTTS(
            Path(sys.executable),
            Path(sys.executable),
            tmp_path,
            Path(sys.executable),
            Path(sys.executable),
            Path(sys.executable),
            ref_text="ref",
            device="tpu",
        )
    with pytest.raises(FileNotFoundError):
        GsvLocalTTS(
            tmp_path / "missing",
            Path(sys.executable),
            tmp_path,
            Path(sys.executable),
            Path(sys.executable),
            Path(sys.executable),
            ref_text="ref",
        )


def test_gsv_ram_trim_is_opt_in_and_sets_malloc_arena_max() -> None:
    assert gsv_ram_trim_enabled({}) is False
    env = gsv_worker_environment({"PATH": "/usr/bin"})
    assert "MALLOC_ARENA_MAX" not in env
    trimmed = gsv_worker_environment({"SIRO_GSV_RAM_TRIM": "1", "PATH": "/usr/bin"})
    assert trimmed["MALLOC_ARENA_MAX"] == "2"
    preserved = gsv_worker_environment(
        {"SIRO_GSV_RAM_TRIM": "1", "MALLOC_ARENA_MAX": "4", "PATH": "/usr/bin"}
    )
    assert preserved["MALLOC_ARENA_MAX"] == "4"


def test_gsv_worker_malloc_trim_is_safe_noop_when_disabled_or_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "scripts" / "gsv_tts_worker.py"
    spec = importlib.util.spec_from_file_location("gsv_tts_worker", path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    monkeypatch.delenv("SIRO_GSV_RAM_TRIM", raising=False)
    assert worker.ram_trim_enabled() is False
    assert worker.malloc_trim() is False
    monkeypatch.setenv("SIRO_GSV_RAM_TRIM", "1")
    monkeypatch.setattr(worker.os, "name", "nt")
    assert worker.malloc_trim() is False
    monkeypatch.setattr(worker.os, "name", "posix")

    def missing_libc(_name: str) -> None:
        raise OSError("libc missing")

    monkeypatch.setattr(worker.ctypes, "CDLL", missing_libc)
    assert worker.malloc_trim() is False


def test_wsl_to_windows_path_conversion() -> None:
    target = Path("/mnt/e/siro-gsv-v3/wavs/s0002.wav")
    assert _to_worker_arg(target, windows_python=True) == r"E:\siro-gsv-v3\wavs\s0002.wav"
    assert _to_worker_arg(target, windows_python=False) == str(target)


def test_gsv_from_env_is_none_without_model_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "SIRO_GSV_PYTHON",
        "SIRO_GSV_ROOT",
        "SIRO_GSV_GPT_WEIGHTS",
        "SIRO_GSV_SOVITS_WEIGHTS",
        "SIRO_GSV_REF_AUDIO",
    ):
        monkeypatch.setenv(key, str(tmp_path / "missing"))
    assert gsv_from_env(tmp_path, Path(__file__).parents[2]) is None


def test_gsv_from_env_rejects_git_lfs_pointer_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 12\n"
    gpt = tmp_path / "gpt.ckpt"
    sovits = tmp_path / "sovits.pth"
    ref = tmp_path / "ref.wav"
    gpt.write_text(pointer, encoding="utf-8")
    sovits.write_text(pointer, encoding="utf-8")
    ref.write_bytes(b"RIFF")
    python = tmp_path / "python"
    python.write_text("x", encoding="utf-8")
    root = tmp_path / "GPT-SoVITS"
    root.mkdir()
    monkeypatch.setenv("SIRO_GSV_PYTHON", str(python))
    monkeypatch.setenv("SIRO_GSV_ROOT", str(root))
    monkeypatch.setenv("SIRO_GSV_GPT_WEIGHTS", str(gpt))
    monkeypatch.setenv("SIRO_GSV_SOVITS_WEIGHTS", str(sovits))
    monkeypatch.setenv("SIRO_GSV_REF_AUDIO", str(ref))
    assert is_git_lfs_pointer(gpt)
    assert gsv_from_env(tmp_path, Path(__file__).parents[2]) is None
    with pytest.raises(FileNotFoundError, match="Git LFS pointer"):
        GsvLocalTTS(python, Path(__file__), root, gpt, sovits, ref)


@pytest.mark.asyncio
async def test_cancelled_render_keeps_worker_and_does_not_leak_audio(tmp_path: Path) -> None:
    delayed = FAKE_WORKER.replace(
        'if req["text"].startswith("壞"):',
        'if req["text"].startswith("慢"):\n'
        '        print("slow-start", file=sys.stderr, flush=True)\n'
        "        import time; time.sleep(0.25)\n"
        '    if req["text"].startswith("壞"):',
    )
    tts = make_tts(tmp_path, delayed)
    first = asyncio.create_task(tts.render("慢吞吞"))
    async with asyncio.timeout(5):
        while "slow-start" not in tts._stderr_tail:
            await asyncio.sleep(0.005)
    worker = tts._process
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert worker is not None and worker.returncode is None
    second = await tts.render("下一句")
    assert second.startswith(b"RIFF")
    assert tts._process is worker
    await tts.close()
