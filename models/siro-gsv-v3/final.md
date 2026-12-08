# SIRO 語音小模型 v3 驗收報告（GPT-SoVITS v2ProPlus）

日期：2026-12-07
工作目錄：`E:\siro-gsv-v3`（獨立隔離，未改動 `E:\GPT-SoVITS` 既有權重或 `~/.venvs/sirov2`）
備份路徑：`~/siro-voice/baselines/gsv-v3/`

## 1. 語料篩選（corpus-v3，CosyVoice3 老師音）

- 來源：`~/siro-voice/corpus-v3/cand/`（2,172 句 × 2 次 = 4,344 候選）
- 自動評分門檻：`ifd <= 0.200`、`DNSMOS OVRL >= 2.8`（短於 2.5s 為 `>= 2.6`）、`Whisper CER <= 0.10`（含英文 `<= 0.15`）
- 結果：選中 **1,964 句**（平均 `ifd 0.180`、`OVRL 3.25`、`CER 0.011`、總長 `2.23 h`）
- 進 GPT-SoVITS 訓練：排除 152 句含英文字母後共 **1,812 句純中文（2.05 h）**

## 2. 訓練設定與產出

- 官方底模：`s2Gv2ProPlus.pth`、`s2Dv2ProPlus.pth`（含預訓練判別器）、`s1v3.ckpt`
- 硬體：RTX 3050 8 GB，`fp16`，`batch_size=2`
- SoVITS v2ProPlus：8 epochs → `siro_v3_e8_s7248.pth`（165 MB）
- GPT (`s1v3`)：12 epochs（`top_3_acc_epoch=0.922`）→ `siro_v3-e12.ckpt`（149 MB）
- 參考音：`s0002.wav`（4.44s，`ifd=0.1590`，`OVRL=3.45`，`CER=0.000`）

## 3. 品質與資源對照（6 句未見新句）

| 指標 | GPT-SoVITS v2ProPlus (`siro_v3`) | CosyVoice3 老師原檔 | 舊版 MeloTTS (`mix-v2`) |
|---|---|---|---|
| 破音分 `ifd`（低＝好，門檻 ≤ 0.200） | **0.1834**（6/6 達標） | 0.180 | 0.196–0.214 |
| DNSMOS OVRL / SIG | **3.15 / 3.49** | 3.25 / 3.49 | ~3.00 |
| Whisper CER | **0.062**（e01/e04 = 0.000） | 0.011 | — |
| 推論顯存峰值（fp16） | **1.81 GB**（reserved 1.92 GB） | 4.4 GB | 1.3 GB（CPU 0 GB） |

### 逐句量測

| 句子 ID | `ifd` | `DNSMOS OVRL` | `DNSMOS SIG` | `Whisper CER` | 時長 |
|---|---:|---:|---:|---:|---:|
| e01 | 0.1834 | 3.21 | 3.47 | 0.000 | 4.64s |
| e02 | 0.2000 | 3.12 | 3.47 | 0.050 | 4.76s |
| e03 | 0.1841 | 3.09 | 3.35 | 0.062 | 4.64s |
| e04 | 0.1811 | 3.20 | 3.49 | 0.000 | 4.00s |
| e05 | 0.1913 | 3.02 | 3.54 | 0.125 | 4.44s |
| e06 | 0.1604 | 3.25 | 3.62 | 0.133 | 4.48s |

## 4. 試聽檔與後續待辦

- 唯一試聽檔：`E:\siro-gsv-v3\eval\siro_v3_preview.wav`（10.56 秒，32 kHz）
- 待處理：評測腳本在 `parallel_infer=True` 下單句耗時偏慢（約 35–65 秒），主人試聽確認音質過關後，接進 SIRO worker 前須排查並調整推論參數（關閉 `parallel_infer`／串流模式）以達到即時回應。
