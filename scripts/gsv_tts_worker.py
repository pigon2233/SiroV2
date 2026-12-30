"""Persistent GPT-SoVITS v2ProPlus worker for SIRO's GsvLocalTTS adapter.

    python scripts/gsv_tts_worker.py GSV_ROOT GPT_WEIGHTS SOVITS_WEIGHTS REF_AUDIO \
        --ref-text "..." [--version v2ProPlus] [--device cuda]

Protocol (one JSON object per line, matching melo_tts_worker.py):
  worker  -> {"ready": true, "device": ..., "sample_rate": 32000, "version": "v2ProPlus"}
  adapter -> {"text": "<Traditional or Simplified Chinese>", "speed": 1.0}
  worker  -> {"audio": "<base64 WAV PCM16 mono>"}  or  {"error": "<type>: <message>"}

Sets ``CUDAGraph=0`` before loading GPT-SoVITS to avoid Windows static CUDA graph stalls,
and translates WSL ``/mnt/<drive>/...`` paths when executed via Windows Python.

``SIRO_GSV_RAM_TRIM=1`` is opt-in: the parent should set ``MALLOC_ARENA_MAX`` before
spawn, and this worker calls glibc ``malloc_trim(0)`` after load and after each
synthesis. The trim is a no-op on Windows or non-glibc libcs. The worker stays
loaded; this flag does not unload GPT-SoVITS on idle.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import io
import json
import os
import re
import sys
from collections.abc import Mapping

_WSL_MNT = re.compile(r"^/mnt/([a-zA-Z])/(.*)$")
_RAM_TRIM_TRUE = {"1", "true", "yes", "on"}


def ram_trim_enabled(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return values.get("SIRO_GSV_RAM_TRIM", "").strip().lower() in _RAM_TRIM_TRUE


def malloc_trim() -> bool:
    """Return unused glibc heap pages; False when disabled or unavailable."""
    if not ram_trim_enabled() or os.name == "nt":
        return False
    try:
        libc = ctypes.CDLL("libc.so.6")
        trim = libc.malloc_trim
    except (AttributeError, OSError):
        return False
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    trim(0)
    return True


def _normalize_path(value: str) -> str:
    if os.name == "nt":
        match = _WSL_MNT.match(value)
        if match:
            drive = match.group(1).upper()
            rest = match.group(2).replace("/", "\\")
            return f"{drive}:\\{rest}"
    return value


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("gsv_root")
    ap.add_argument("gpt_weights")
    ap.add_argument("sovits_weights")
    ap.add_argument("ref_audio")
    ap.add_argument("--ref-text", required=True)
    ap.add_argument("--version", default="v2ProPlus")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--temperature", type=float, default=0.8)
    ap.add_argument("--top-k", type=int, default=15)
    args = ap.parse_args()

    protocol = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1, encoding="utf-8")
    sys.stdout = sys.stderr  # library prints must not corrupt the protocol stream
    os.environ["CUDAGraph"] = "0"  # noqa: SIM112 (upstream checks exact case)
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    gsv_root = _normalize_path(args.gsv_root)
    gpt_weights = _normalize_path(args.gpt_weights)
    sovits_weights = _normalize_path(args.sovits_weights)
    ref_audio = _normalize_path(args.ref_audio)

    sys.path.insert(0, gsv_root)
    sys.path.insert(0, os.path.join(gsv_root, "GPT_SoVITS"))
    os.chdir(gsv_root)

    import opencc
    import soundfile as sf
    import torch
    import torchaudio

    _orig_torchaudio_load = torchaudio.load

    def _safe_torchaudio_load(uri, *largs, **lkwargs):
        try:
            return _orig_torchaudio_load(uri, *largs, **lkwargs)
        except (ImportError, OSError):
            data, sr = sf.read(str(uri), dtype="float32", always_2d=True)
            return torch.from_numpy(data.T.copy()), int(sr)

    torchaudio.load = _safe_torchaudio_load
    from TTS_infer_pack.TTS import TTS, TTS_Config

    device = args.device if (args.device != "cuda" or torch.cuda.is_available()) else "cpu"
    cfg = TTS_Config(os.path.join(gsv_root, "GPT_SoVITS", "configs", "tts_infer.yaml"))
    cfg.device = device
    cfg.is_half = device == "cuda"
    cfg.version = args.version
    cfg.t2s_weights_path = gpt_weights
    cfg.vits_weights_path = sovits_weights
    tts = TTS(cfg)
    malloc_trim()
    t2s = opencc.OpenCC("t2s").convert
    sample_rate = 32000

    protocol.write(
        json.dumps(
            {
                "ready": True,
                "device": device,
                "sample_rate": sample_rate,
                "version": args.version,
            }
        )
        + "\n"
    )

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            text = t2s(str(request["text"])).strip()
            if not text:
                raise ValueError("empty text")
            speed = min(1.3, max(0.7, float(request.get("speed", 1.0))))
            gen = tts.run(
                {
                    "text": text,
                    "text_lang": "zh",
                    "ref_audio_path": ref_audio,
                    "prompt_text": args.ref_text,
                    "prompt_lang": "zh",
                    "top_k": args.top_k,
                    "top_p": 1.0,
                    "temperature": args.temperature,
                    "text_split_method": "cut5",
                    "parallel_infer": True,
                    "speed_factor": speed,
                }
            )
            sr, audio = next(gen)
            buffer = io.BytesIO()
            sf.write(buffer, audio, sr, format="WAV", subtype="PCM_16")
            reply = {"audio": base64.b64encode(buffer.getvalue()).decode()}
        except Exception as exc:
            reply = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        malloc_trim()
        protocol.write(json.dumps(reply) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
