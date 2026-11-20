"""Persistent MeloTTS worker for SIRO's MeloLocalTTS adapter (runs in the MeloTTS venv).

    ~/.venvs/melotts/bin/python scripts/melo_tts_worker.py CHECKPOINT CONFIG \
        [--device cuda] [--mix 0.8]

Protocol (one JSON object per line):
  worker -> {"ready": true, "device": ..., "sample_rate": ..., "speaker": "siro", "mix": 0.8}
  adapter -> {"text": "<Traditional Chinese>", "speed": 1.0}
  worker -> {"audio": "<base64 WAV PCM16 mono>"}  or  {"error": "<type>: <message>"}

Text is converted to Simplified (opencc t2s) for MeloTTS's Chinese frontend; the
training data was prepared the same way. ``--mix`` blends the speaker embedding at
load time: mix * siro + (1 - mix) * csmsc (0.8 measured cleaner than pure siro).
MeloTTS writes progress to stdout, so the protocol uses the original stdout and
everything else is redirected to stderr.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("checkpoint")
    ap.add_argument("config")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--mix", type=float, default=0.8)
    ap.add_argument("--speaker", default="siro")
    ap.add_argument("--blend-with", default="csmsc")
    args = ap.parse_args()

    protocol = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1, encoding="utf-8")
    sys.stdout = sys.stderr  # library prints must not corrupt the protocol stream
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    import opencc
    import soundfile as sf
    import torch
    from melo.api import TTS

    device = args.device if (args.device != "cuda" or torch.cuda.is_available()) else "cpu"
    tts = TTS(language="ZH", device=device, config_path=args.config, ckpt_path=args.checkpoint)
    spk = tts.hps.data.spk2id
    sid = spk[args.speaker]
    if args.blend_with in spk and args.mix < 1.0:
        with torch.no_grad():
            emb = tts.model.emb_g.weight
            emb[sid] = args.mix * emb[sid] + (1.0 - args.mix) * emb[spk[args.blend_with]]
    t2s = opencc.OpenCC("t2s").convert
    sample_rate = tts.hps.data.sampling_rate
    protocol.write(
        json.dumps(
            {
                "ready": True,
                "device": device,
                "sample_rate": sample_rate,
                "speaker": args.speaker,
                "mix": args.mix,
            }
        )
        + "\n"
    )

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            text = t2s(str(request["text"]))
            speed = min(1.3, max(0.7, float(request.get("speed", 1.0))))
            audio = tts.tts_to_file(text, sid, None, speed=speed, quiet=True)
            buffer = io.BytesIO()
            sf.write(buffer, audio, sample_rate, format="WAV", subtype="PCM_16")
            reply = {"audio": base64.b64encode(buffer.getvalue()).decode()}
        except Exception as exc:
            reply = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        protocol.write(json.dumps(reply) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
