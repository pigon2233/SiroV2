# STT-HALLUCINATION — 語音辨識吐出「廣告／字幕」內容（2026-12-09）

- 執行者：Claude（Claude Code）。分支 `fix/stt-hallucination-filter`，base `98a04b6`。
- 允許路徑：`src/siro/services/audio/{hallucination,stt,whisper_worker}.py`、`tests/unit/test_stt_hallucination.py`、本檔。
- 症狀：主人回報語音輸入混入像廣告置入的句子（Whisper 對靜音／雜音的典型幻覺，如
  「請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目」「字幕由Amara.org社群提供」）。
- 原因：本機 faster-whisper worker 已有 VAD／no_speech／logprob 過濾，但雲端 `GroqWhisper`
  直接回傳整段 `text`，沒有任何過濾，也沒帶繁中提示。`laptop.env` 未設 `SIRO_WHISPER_MODEL_DIR`，推測線上走 Groq（未讀 siro 的 .env.local 證實）。
- 修改：新增純 stdlib 的 `hallucination.py`（共用門檻、繁中提示、字幕／頻道結尾詞過濾）；
  Groq 改用 verbose_json 的 segments 逐段過濾並送 `prompt`；本機 worker 也加上詞句過濾。
- 驗證：`tests/unit/test_stt_hallucination.py`＋`test_local_whisper.py` 34 passed；ruff／mypy 通過；
  `-k "stt or whisper or speech or audio"` 失敗的 8 個 frontend speech 測試在改動前一樣失敗。
- 未驗：真 Groq 實機（需重新部署到 siro）。

狀態：DONE（本機）。LOCAL_ONLY／NOT PUSHED。
