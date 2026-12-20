# ASTRA-RESPONSE（T07 → T16）

Astra，2026-12-20 20:03 Asia/Taipei，`feat/astra-opt`，`/var/tmp/siro-astra-opt`，
base `9dc3122c14d9acff0e0d04d4759583fff848b386`。PARTIAL，LOCAL_ONLY / NOT PUSHED。
依使用者指定以 `/srv/siro.git` 為準，不操作封存 GitHub。

T07 認領 `src/siro/adapters/models/{pups,pups_compact}.py`、`scripts/pups_runtime.py`、
`tests/unit/test_pups_compact.py`、`docs/{STATUS,DECISIONS}.md` 本項、本文件、暫時 CLAIMS 列及
`/var/tmp/siro-astra-pups/runtime/`。目標：相同 Qwen4 35B PTQ1_S、本機、六工具、120 秒，
比較合成兩輪的輸入量、首字與完成時間。只處理可證明重複的空記憶投影與固定說明，
不改持久資料、工具、權限、隱私或來源驗證。接續 T16 隔離合成外放測試，另行認領。
不得使用真實硬體、帳號設定、正式服務、真實 Claude 或正式對話。

T07 實作 `c2ef14952807fd007d72ad71cc41e77e212600c1`。接續 T16 認領
`rust/siro-os/src/audio.rs`、`rust/siro-os/src/audio/{duplex,virtual_room}.rs`、
上述文件與隔離 runtime。用獨立 PipeWire、WirePlumber policy 與合成聲源驗證
播放訊號確實回到虛擬原始輸入、回音不觸發插話、近端訊號觸發暫停並產出有效音訊。

## T07 實機結果

對照[前次流程](ASTRA-PUPS-LATENCY.md)，相同權重、CPU 庫、分詞器、六工具合成情境、
80 個輸出 tokens 上限、`browser`、120 秒期限。不是正式工具清單，不執行工具。
從 worktree 使用原 `.venv`、隔離 HOME 與 pycache，沒有真 Claude 或外部請求。

```sh
r=/var/tmp/siro-astra-pups/runtime
v=/home/jasonliao/文件/Siro/SiroV2/.venv
env -i HOME="$r/test-home" PATH="$v/bin:/usr/bin:/bin" PYTHONPATH="$PWD/src" \
  PYTHONPYCACHEPREFIX="$r/pycache" OPENBLAS_NUM_THREADS=1 OMP_WAIT_POLICY=PASSIVE LANG=C.UTF-8 \
  nice -n 8 timeout -k 10s 1160s python -m scripts.pups_runtime \
  /var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf --library "$r/pups_tile2.so" \
  --tokenizer "$r/tokenizer.json" --threads 8 --gateway --compact-context
```

- 前次獨立程序：預熱 259.50 秒，首字 71.09 / 96.62 秒，完成 78.46 / 101.11 秒。
  扣掉 2691 個靜態 tokens 後分別重算 782 / 1026 個。
- 本次一：含初始化預熱 273.84 秒，輸入 3043 / 3091，各還原 2850，重算 193 / 241；
  首字 20.43 / 22.81 秒，整輪 37.26 / 29.56 秒，峰值 RSS 4023 MiB。
- 本次二：另開程序，僅包裝 `PupsModel.stream` 旁聽合成回答。預熱 284.43 秒，
  輸入 3048 / 3076，各還原 2850，重算 198 / 226；首字 21.88 / 22.83 秒，
  完成 30.59 / 25.60 秒，峰值 RSS 3985 MiB。實際回答為「你好，今天也辛苦了。」
  （另帶表情提示）及「晚安，好好休息。」兩次各兩輪皆 `completed`，無工具提案。
- 兩組預熱期間分別有測試、Rust 編譯等負載；前次數字是歷史樣本，不作嚴格 A/B。
  固定字典多 159 tokens，冷啟動至完成第一輪仍約 311–315 秒；不是即時語音。
  有記憶、工具續輪、格式不符仍帶完整動態內容，且受 8192 預算限制；長對話、
  5 分鐘快取失效重算仍可能逾時。並非所有任務都能複現上述加速。
- 沿用既有 Pups 設定，新增 `SIRO_PUPS_COMPACT_CONTEXT=1` 選用，設 `0` 復原。
  僅影響本機推論輸入，原始訊息、來源校驗、工具及雲端權限都不變。

## T16 實驗方法

從 `rust/siro-os` 執行 `env -u CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER cargo test
--locked -j 1 synthetic_barge_in -- --ignored --nocapture`。此測試自行用 `bwrap`
建立私有 PID、網路、`/dev`、`/tmp` 與 DBus，只有唯讀程式、函式庫及系統設定，
沒有使用者 HOME、桌面音訊 socket 或 `/dev/snd`。不可再套 VRMA 測試的外層
runner，初次嘗試雙重 namespace 已被系統拒絕。WirePlumber 只使用 `policy`。

- 245 Hz 與 413 Hz 調頻、調幅及諧波合成訊號，分別經由實際 Rust `pw-play`
  及近端 `pw-play`，輸出混入虛擬 mic。原始 `pw-record` 正對照旁聽 64000 個
  16 kHz 樣本（此版本到達 `--sample-count` 會回 1，測試要求精確長度、EOF、
  音量與兩種頻率證據）。同時由原生 Rust 路徑透過 WebRTC、VAD、暫停、停口型、
  最終 WAV 收音，確認至少 160 ms 近端訊號保留，尾段外放靜音。
- 修正前只有外放即出現 `Capture::Onset`。加入播放參考比對後，未改 stdio 的
  三次間隔為 300 / 340 / 200 ms。另用獨立虛擬 source 量測，預設 stdout
  一次 4096 bytes、間隔 128 ms；`/usr/bin/stdbuf -o0` 後為 340–342 bytes、
  約 10.7 ms（既有 coreutils-from-uutils 0.10.0）。保留原 150 ms 語音起點要求。
  所報間隔以同一原始 mic 的首個近端到最後一個外放基頻區塊計算，20 ms 解析度；
  不等於實體停播、單獨 VAD 或取消後的 buffer 延遲，亦不等於對話首字。
- `d02240509a03c45ec23d075ba698b639e8e4303d`：開啟 `SIRO_VOICE_DUPLEX=aec`
  時使用目前播放的 WAV 參考，`off` 恢復預設。最終連續執行上述測試 20 次，各自
  新建隔離環境，20/20 通過，純回音誤觸 0/20。實測 160 ms ×3、180 ms ×4、
  200 ms ×11、220 ms ×2；中位數 200 ms，nearest-rank p95 / p99 都是 220 ms。
  部分時間與 Python 回歸及 release 建置重疊。未進行 5 分鐘暖機、100 次穩態效能驗收；
  20 次同一合成情境的尾端估計不穩，不能宣稱符合 SLO。直接數位回灌不含房間殘響。
  播放參考僅支援 8–96 kHz、單／雙聲道、16-bit PCM WAV、最長 120 秒。
  其餘音訊僅有原 WebRTC 處理。弱人聲與強回音同時出現仍可能漏收。

## 回歸與交接

沿用 [ASTRA-DUPLEX 的隔離測試環境與唯讀 VRMA 掛載](ASTRA-DUPLEX.md)。

- `ruff check src tests scripts/pups_runtime.py`、本次四檔 `ruff format --check`、
  `mypy src scripts/pups_runtime.py tests/unit/test_pups_compact.py`（286 檔）通過。
- `pytest -v tests/unit/test_{pups_compact,pups_adapter,pups_assist,prompt_cache_layout}.py
  tests/integration/test_{native_context_budget,context_budget,gateway_main}.py --tb=short`
  77 通過。`timeout -k 10s 1050s pytest -q --tb=short -o faulthandler_timeout=90`
  4097 通過、26 跳過、0 失敗、12 警告，377.78 秒；跳過類別同前次。
- `rustfmt --edition 2024 --check src/audio.rs`、`cargo test --locked -j 1`（21 通過、
  2 ignored，其中虛擬房間已另跑，私人錄音未跑）、`cargo build --release --locked -j 1`
  成功。既有 `timestamp`、`name` 未讀警告。未改 Rust companion、Shell、公開 API 或部署檔。

下一步：在核准的 `siro` 環境驗證不同音量、耳機／喇叭、至少 20 次真人插話、
GSV 併發與實際停播時間。另測已存記憶與長對話的前綴重算、冷機成本。
沒有操作線上 release、部署暫存、標籤或個人設定，總部 main 仍為
`177d0e3cc01ae44b165e416c02da83105a3bb230`。LOCAL_ONLY / NOT PUSHED。
