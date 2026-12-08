"""Clean up the SIRO training clips with Resemble Enhance (denoise + bandwidth extension to 44.1 kHz).

Own venv (~/.venvs/enhance: resemble-enhance, torch cu121); never touches the source files:
    ~/.venvs/enhance/bin/python scripts/tts_train/enhance_siro.py --out ~/siro-voice/data/siro-enhanced \
        [--ids-file ids.txt] [--lambd 0.5] [--nfe 64] [--tag default]

Reads siro-sweet-b-v2/selected.csv (the chosen clip per sentence), writes
<out>/<tag>/wavs/<id>.wav (44.1 kHz mono 16-bit) and reports progress to
~/siro-voice/data/prep_progress.json for SIRO-Monitor's data-prep view.
Resumable: existing outputs are skipped.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TPE = timezone(timedelta(hours=8))
PROGRESS = Path("~/siro-voice/data/prep_progress.json").expanduser()


def write_progress(state: dict) -> None:
    state["updated"] = datetime.now(TPE).isoformat(timespec="seconds")
    tmp = PROGRESS.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(PROGRESS)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selected", default="~/siro-voice/corpus/siro-sweet-b-v2/selected.csv")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tag", default="default")
    ap.add_argument("--ids-file", default=None, help="only these ids (one per line)")
    ap.add_argument("--lambd", type=float, default=0.5, help="denoise strength 0..1")
    ap.add_argument("--tau", type=float, default=0.5, help="prior temperature")
    ap.add_argument("--nfe", type=int, default=64)
    # resemble-enhance's own downloader needs git-lfs (not installed in WSL); the same HF repo is
    # fetched with huggingface_hub.snapshot_download("ResembleAI/resemble-enhance", local_dir=...).
    ap.add_argument("--run-dir", default="~/siro-voice/models/resemble-enhance/enhancer_stage2")
    args = ap.parse_args()

    import soundfile as sf
    import torch
    import torchaudio
    from resemble_enhance.enhancer.inference import enhance

    rows = list(csv.DictReader(open(Path(args.selected).expanduser(), encoding="utf-8")))
    if args.ids_file:
        keep = set(Path(args.ids_file).expanduser().read_text().split())
        rows = [r for r in rows if r["id"] in keep]
    out = Path(args.out).expanduser() / args.tag / "wavs"
    out.mkdir(parents=True, exist_ok=True)
    (out.parent / "settings.json").write_text(
        json.dumps({"lambd": args.lambd, "tau": args.tau, "nfe": args.nfe}), encoding="utf-8"
    )
    state = {
        "stage": f"語音增強（{args.tag}）",
        "done": 0,
        "total": len(rows),
        "errors": 0,
        "last_error": None,
        "started": datetime.now(TPE).isoformat(timespec="seconds"),
        "finished": False,
        "failed": None,
    }
    write_progress(state)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    last = 0.0
    for n, r in enumerate(rows, 1):
        dst = out / f"{r['id']}.wav"
        if not dst.exists():
            try:
                wav, sr = torchaudio.load(r["wav"])
                wav = wav.mean(dim=0)
                hwav, new_sr = enhance(
                    wav,
                    sr,
                    device,
                    nfe=args.nfe,
                    solver="midpoint",
                    lambd=args.lambd,
                    tau=args.tau,
                    run_dir=Path(args.run_dir).expanduser(),
                )
                sf.write(dst, hwav.cpu().numpy().clip(-1, 32767 / 32768), new_sr, subtype="PCM_16")
            except Exception as exc:  # noqa: BLE001 - record and continue
                state["errors"] += 1
                state["last_error"] = f"{r['id']}: {exc!r}"[:300]
        state["done"] = n
        if time.monotonic() - last > 3 or n == len(rows):
            write_progress(state)
            last = time.monotonic()
    state["finished"] = True
    state["stage"] = f"語音增強（{args.tag}）完成"
    write_progress(state)
    print(f"enhanced {len(rows)} -> {out} errors={state['errors']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
