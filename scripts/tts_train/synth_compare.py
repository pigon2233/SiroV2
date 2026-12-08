"""Listening comparison for a mix checkpoint: SIRO, SIRO blended with the CSMSC speaker, CSMSC.

MeloTTS venv, run from ~/siro-voice/MeloTTS (CPU, safe while training runs):
    ~/.venvs/melotts/bin/python scripts/tts_train/synth_compare.py
Writes ~/siro-voice/runs/mix-v2/diag/listen/ (+ README.txt). The blend mixes the speaker
embedding at inference time only (no retraining): w * siro + (1 - w) * csmsc.
"""

import glob, os, re, shutil, sys

sys.argv = [sys.argv[0]]
import opencc, torch
from melo.api import TTS

run = os.path.expanduser("~/siro-voice/runs/mix-v2")
ck = (
    f"{run}/G_30000.pth"
    if os.path.exists(f"{run}/G_30000.pth")
    else max(
        glob.glob(f"{run}/G_*.pth"), key=lambda p: int(re.findall(r"\d+", os.path.basename(p))[0])
    )
)
out = f"{run}/diag/listen"
os.makedirs(out, exist_ok=True)
t2s = opencc.OpenCC("t2s").convert
tts = TTS(language="ZH", device="cpu", config_path=f"{run}/config.json", ckpt_path=ck)
spk = tts.hps.data.spk2id
emb = tts.model.emb_g.weight.data
orig = emb[spk["siro"]].clone()
texts = [
    "你回來啦！今天過得怎麼樣？",
    "我剛剛幫你把行程整理好了，明天早上九點要開會喔。",
    "這首歌的旋律好療癒，我們一起聽聽看吧～",
]
for name, w in (("1_siro_100", 1.0), ("2_siro_80_csmsc_20", 0.8), ("3_siro_60_csmsc_40", 0.6)):
    emb[spk["siro"]] = w * orig + (1 - w) * emb[spk["csmsc"]]
    for i, t in enumerate(texts, 1):
        tts.tts_to_file(t2s(t), spk["siro"], f"{out}/{name}_{i}.wav", quiet=True)
emb[spk["siro"]] = orig
for i, t in enumerate(texts, 1):
    tts.tts_to_file(t2s(t), spk["csmsc"], f"{out}/4_csmsc_only_{i}.wav", quiet=True)
for i, f in enumerate(
    sorted(glob.glob(os.path.expanduser("~/siro-voice/data/mix-v2/wavs/siro/*.wav")))[:2], 1
):
    shutil.copyfile(f, f"{out}/0_training_data_siro_{i}.wav")
open(f"{out}/README.txt", "w", encoding="utf-8").write(
    f"checkpoint: {os.path.basename(ck)}\n"
    "0_ = SIRO 訓練資料原檔（Qwen 生成，用來對照上限）\n"
    "1_ = 目前模型 SIRO 聲音\n2_ = SIRO 80% + 真人 20%（合成時混合說話人特徵，不用重訓）\n"
    "3_ = SIRO 60% + 真人 40%\n4_ = 真人（CSMSC）聲音\n句子：\n" + "\n".join(texts) + "\n"
)
print(out)
