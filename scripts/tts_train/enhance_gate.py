# ruff: noqa: RUF001
"""Quality gate for enhanced SIRO clips: DNSMOS and ASR error rate, before vs after.

Through the scorer wrapper (PATH / CUDA libs):
    SCORER_SCRIPT=enhance_gate.py bash scripts/tts_train/corpus_scorer.sh \
        --ids ~/siro-voice/data/siro-enhanced/gate_ids.txt --enhanced ~/siro-voice/data/siro-enhanced/<tag>/wavs \
        [--diag <dir to copy 10 before/after pairs into>]

Passes when mean DNSMOS OVRL improves by >= 0.15 and mean Whisper+SenseVoice CER
does not get worse by more than 0.01 (the enhancer must not blur words).
Prints the comparison and PASS / FAIL; exit code 0 on pass, 2 on fail.
"""

from __future__ import annotations

import argparse
import csv
import shutil
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import corpus_scorer as cs  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selected", default="~/siro-voice/corpus/siro-sweet-b-v2/selected.csv")
    ap.add_argument("--ids", required=True)
    ap.add_argument("--enhanced", required=True)
    ap.add_argument("--diag", default=None)
    ap.add_argument("--min-gain", type=float, default=0.15)
    ap.add_argument("--max-cer-loss", type=float, default=0.01)
    args = ap.parse_args()

    import librosa
    import torch
    from torchmetrics.functional.audio.dnsmos import (
        deep_noise_suppression_mean_opinion_score as dnsmos,
    )

    ids = Path(args.ids).expanduser().read_text().split()
    rows = {
        r["id"]: r for r in csv.DictReader(open(Path(args.selected).expanduser(), encoding="utf-8"))
    }
    enh = Path(args.enhanced).expanduser()
    scorer = cs.CorpusScorer()

    def measure(wav: str, text: str) -> tuple[float, float]:
        y, _ = librosa.load(wav, sr=16000)
        ovrl = dnsmos(torch.tensor(y), 16000, personalized=False).tolist()[3]
        segs, _ = scorer.whisper.transcribe(wav, language="zh", beam_size=5)
        w = cs.cer(cs.fold(text), cs.fold("".join(s.text for s in segs)))
        sv = scorer.sensevoice.generate(input=wav, language="zh", use_itn=True, disable_pbar=True)[
            0
        ]["text"]
        import re

        s = cs.cer(cs.fold(text), cs.fold(re.sub(r"<\|[^|]+\|>", "", sv)))
        return ovrl, (w + s) / 2

    before, after = [], []
    for i in ids:
        r = rows[i]
        before.append(measure(r["wav"], r["text"]))
        after.append(measure(str(enh / f"{i}.wav"), r["text"]))
    b_q, a_q = statistics.mean(x[0] for x in before), statistics.mean(x[0] for x in after)
    b_c, a_c = statistics.mean(x[1] for x in before), statistics.mean(x[1] for x in after)
    better = sum(a[0] > b[0] for a, b in zip(after, before, strict=True))
    print(
        f"N={len(ids)}  DNSMOS OVRL 前 {b_q:.2f} → 後 {a_q:.2f}（{a_q - b_q:+.2f}，{better}/{len(ids)} 句變好）"
    )
    print(f"        字錯率 (W+S)/2 前 {b_c:.3f} → 後 {a_c:.3f}（{a_c - b_c:+.3f}）")
    if args.diag:
        d = Path(args.diag).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        for i in ids[:10]:
            shutil.copyfile(rows[i]["wav"], d / f"{i}_1_before.wav")
            shutil.copyfile(enh / f"{i}.wav", d / f"{i}_2_after.wav")
        (d / "README.txt").write_text(
            "每句兩個檔：_1_before = 原本的 SIRO 錄音，_2_after = 語音增強後。\n"
            f"DNSMOS 前 {b_q:.2f} → 後 {a_q:.2f}；字錯率 前 {b_c:.3f} → 後 {a_c:.3f}\n",
            encoding="utf-8",
        )
    ok = a_q - b_q >= args.min_gain and a_c - b_c <= args.max_cer_loss
    print("PASS" if ok else "FAIL")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
