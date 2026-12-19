# ASTRA-QWEN4-PUPS — T07 本機推論隔離驗證

2026-12-19 21:39 至 12-20 01:17 Asia/Taipei，Astra，PARTIAL，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `177d0e3cc01ae44b165e416c02da83105a3bb230`。
依使用者指示僅對照 `/srv/siro.git` main、worktree 和 CLAIMS；外部 SIRO GitHub 已停用。

- 範圍：`scripts/probe_qwen4_pups.py`、`tests/unit/test_qwen4_pups_probe.py`、本文件、
  `docs/STATUS.md` 本項與 `docs/collaboration/CLAIMS.md` 暫時認領列。
- 依賴：Ryzen AVX2、NVMe、LoyalAI 35B 的 PTQ1_S GGUF 與對應 PrismML 修補版；
  實驗資產在 `/var/tmp/siro-astra-pups`，不進 Git。只用合成資料，不接真工具或 Claude。
- 驗收：確認權重及引擎版本、受限 CPU 推論、繁中回答、結構化工具選擇、延遲與記憶體；
  單元測試和實機證據分開。不得改實際服務、帳號設定、release 或推送部署。

## 來源與實驗邊界

- [LoyalAI 原模型](https://huggingface.co/LoyalAI/Pack-of-Pups)（Apache-2.0，純文字）；
  [DogukanUrker 重封裝](https://huggingface.co/DogukanUrker/Pack-of-Pups-PTQ1_S-GGUF/tree/e74a73f399dfdd0e0c3d4223dfedf2ba6eb0043d)
  （Apache-2.0），`pack-of-pups-PTQ1_S.gguf` 17,131,740,704 bytes；SHA-256
  `fa440f1d8db19c5491043fb1da62724f89e71c013e25bee4cf3ea3c965036335`。
- [PrismML llama.cpp](https://github.com/PrismML-Eng/llama.cpp/tree/751851bfd6e0cb217eadcb5d086b5affc391db66)
  加同一封裝的 `runtime/pack-of-pups-ptq1s-prism.patch`（下載檔 SHA-256
  `4d9cc05ce06de3e019626d4a3fdca18a63e4c72b6facf8325f5b0032daee1853`）。
  標準 llama.cpp 不支援此專家格式；不使用 BF16 展開、不改用裁剪版。
  暫用 Ubuntu gh 2.46.0（deb 校驗通過）在隔離 HOME 執行 `gh repo clone` 要求登入，exit 4。
  未取得或編譯引擎，未使用私人登入資料。未新增 SIRO 執行期依賴。
- 跨日核對 `main`、總部與 CLAIMS 無其他認領後延長本工作區登記。單線轉分段後一段連線失敗；
  重新續傳，合併前綴 3,164,422,144 bytes，另有已下載區段。完整 SHA-256 仍待確認。
  `resume.py` 是隔離目錄的一次性下載工具，續跑前先確認沒有其他同檔下載程序。
- 局部真實檔頭：GGUF v3，`qwen4exp`，40 層，每層 256 選 8，`explicit-post`。
  張量目錄中 type 146 共 120 個、9,059,696,640 bytes，type 143 查表 4,480,100,352 bytes；
  其餘張量含對齊約 3,415 MiB。無快取且每個選中專家讀一次時，專家資料量
  `9,059,696,640 × 8 / 256 / 2^20 = 270 MiB/token`。非實測 I/O、RSS 或推論速度。

## 重跑與結果

在 worktree 使用原專案 `.venv/bin`（`PYTHONDONTWRITEBYTECODE=1`）：

- `ruff check src tests`、`mypy src`（280 檔）exit 0；
  `ruff check scripts/probe_qwen4_pups.py tests/unit/test_qwen4_pups_probe.py` 與兩檔 mypy 通過。
- `pytest -v tests/unit/test_qwen4_pups_probe.py` 13 passed，含合成權重、HTTP mock 和真 loopback
  子程序搭配假回覆；不把自述、錯誤參數、重複或截斷當成功。
- `python scripts/probe_qwen4_pups.py /var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf`
  對部分檔案如預期 exit 1、`verified=false, inference=not_run`。無 `--server` 時只驗檔。
- 待驗：完整檔案通過後先審查補丁、編譯 CPU 版與上游 `test-ptq1_s`。再於隔離、無外網、
  有記憶體上限的實驗環境加 `--server /絕對路徑/llama-server`；腳本本身不是沙箱。
  4 threads、單 slot、2048 context，驗收合成繁簡轉換與單一指定工具及參數，不執行工具。
  `total_ms` 非首字時間，驗檔可能暖頁快取，`read_bytes` 為兩次請求合計，非冷啟動讀盤量。
  另須測首字延遲、長時間 swap、VRM 與語音共存，均未跑。無 Rust、shell、正式 API 或部署變更。
- 回退：不採用此分支即可；實驗資產不在版本庫內。停止下載後可獨立處置，勿動正式服務。
