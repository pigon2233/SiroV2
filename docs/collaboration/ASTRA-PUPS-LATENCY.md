# ASTRA-PUPS-LATENCY / T07 35B 輸入延遲

2026-12-20 18:50 Asia/Taipei，Astra，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `d3eee74ee90de1a0016b7a4bdf5251f943301503`。
依使用者指定以 `/srv/siro.git` main `177d0e3cc01ae44b165e416c02da83105a3bb230`
為準，不接觸封存 GitHub。接續 [本機 35B 驗收](ASTRA-PUPS-RUN.md)。

認領範圍：`scripts/pups_cpu.cpp`、`scripts/pups_runtime.py`、`scripts/benchmark_pups_prefill.py`、
`src/siro/adapters/models/{pups,pups_runtime}.py`、`tests/unit/test_pups_{adapter,runtime}.py`、
`docs/{STATUS,DECISIONS}.md` 本項、本交接與臨時 CLAIMS 列、`/var/tmp/siro-astra-pups/runtime/` 實驗。
目標：同一模型及完整提示下先量出瓶頸，再降低長提示重算及單輪延遲，保留取消、
工具與記憶分界，以 120 秒原期限分開報告冷、暖機結果。只用合成測資，
不改正式服務、個人設定、工具權限、模型或線上版本。

18:55 擴充認領 `src/siro/services/presentation/{gateway,integrated}.py`，
僅組裝同一靜態前綴並選配背景預熱。不得呼叫聊天、回憶、派送工具或寫入對話。

## 方法及數值

- `scripts/benchmark_pups_prefill.py` 固定 seed 2026、768 tokens、前八層、6 執行緒。
  使用[上次固定雜湊與建置](ASTRA-PUPS-RUN.md)，從 worktree 執行以下命令，
  `python` 指專案既有 `.venv`。務必使用自己建置的可信 `.so`，不要覆寫已載入的檔案。

```sh
r=/var/tmp/siro-astra-pups/runtime
m=/var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf
g++ -std=c++17 -O3 -ffast-math -mavx2 -mf16c -mfma -fopenmp -fPIC -shared -Wall -Wextra -Werror scripts/pups_cpu.cpp -o "$r/pups_tile2.so"
export OPENBLAS_NUM_THREADS=1 OMP_WAIT_POLICY=PASSIVE PYTHONPATH=src
nice -n 8 python -B -m scripts.benchmark_pups_prefill "$m" --library "$r/pups_tile2.so" --layers 8
nice -n 8 python -B -m scripts.pups_runtime "$m" --library "$r/pups_tile2.so" --tokenizer "$r/tokenizer.json" --threads 8 --gateway
nice -n 8 python -B -m scripts.pups_runtime "$m" --library "$r/pups_tile2.so" --tokenizer "$r/tokenizer.json" --threads 8 --cache-prefix
```

- 基線 24.366 秒（不含 SHA 與 embed），其中 recurrent 8.219、experts 7.301、
  mix 4.223、lexical 2.695、attention 1.748。矩陣計時已含在各段內，不能重複加總。
  CPU 第一版用 3×4 AVX2 暫存器分塊、分頭分列遞迴、原地 Hadamard，
  前八層 16.956 秒；各層輸出加總均與原版一致，單元測試逐值比較。
  再加常規 exp/reciprocal sigmoid、PLE 去重並行讀及因果區塊縮短，12.227 秒。
  sigmoid 浮點捨入不同，未宣稱所有生成逐字相同。最後另加量化四元組並行解碼：
  51 輪交錯測試，32×2048 → 512 的 PTQ1_S 矩陣中位數由原版 1.108 ms
  降至 0.662 ms，單筆 0.201 → 0.145 ms。微基準不等同完整回合。

## 真實 Gateway 驗收

`SIRO_PUPS_ENABLED=1`、`SIRO_PUPS_PREFIX_CACHE=1`、`SIRO_PUPS_WARM_SESSION=browser`
及上述可信權重／分詞器／CPU 庫絕對路徑。背景預熱預設停用。沿用上輪的 candidate
六工具測試設定（`SIRO_WORKSPACE_ENABLED=0`，不代表正式工具清單）、80 tokens 輸出上限、
獨立 HOME 與暫存資料庫，`TestClient` 不開網路埠，不執行真實工具。這次將 session
改成 Rust 殼使用的 `browser`，固定 120 秒期限，CPU 6 → 8 線，未使用 GPU。
啟動時只準備靜態身分、政策與可用工具。正式回合仍組裝完整動態記憶及對話，
前綴逐 token 相同才可還原。前景若提早到達，等待時間也算入 120 秒。

### 本機結果

- 直接在 TestClient 計時並記錄每段 forward；`--gateway` 是相同流程的重跑入口。
  Gateway startup 回傳 0.24 秒；含初始化與權重完整驗證的背景預熱 255.69 秒，
  兩批分別 1536、1155 tokens。前半段與相關 pytest 並行，兩輪前景推論無 pytest 負載。
- 預熱後第一輪 3470 tokens，還原 2691，首字 69.20 秒，76.14 秒完成
  「你好，今天也請多多指教。」附 `[[g:wave]]`。第二輪 3717 tokens，還原 2691，
  首字 91.41 秒，95.74 秒完成「晚安，願你今晚好好休息。」兩輪 POST / GET 皆 200、
  `completed`、`error=None`，後端 `pups:qwen4-35b-a3b-ptq1_s`。
  從冷啟動到首輪完成合計約 332 秒，不是 76 秒。前次相近情境 793.53、158.14 秒，
  CPU 線數、輸入 token 數、背景負載不同，不能據此斷言精確的單項加速比。
  第二輪預填時程序峰值 RSS 4210 MiB（前次 4078），含檔案映射而非顯存。
- 獨立程序 `--gateway` 重跑成功：啟動和預熱 259.50 秒，兩輪 3473、3717 tokens，
  各還原 2691。首字 71.09、96.62 秒，完成 78.46、101.11 秒；從冷啟動到首輪
  完成約 338 秒。程序峰值 RSS 4284 MiB。這是兩次各兩輪的短對話，並非連續四輪。
- `--cache-prefix` 獨立五項通過：43-token 繁中「測試電腦與軟體」冷首字 33.60 秒、
  暖首字 5.84 秒；231-token 工具提示兩次只提案 `read_note(id="T-17")`，
  39.12、19.84 秒。後一數值未優於前次 19.33 秒。實機取消到串流結束約 0.24 ms、
  釋放推論槽 209 ms（前次 433 ms），沒有殘留輸出。均為單次觀測。

### 驗證

以原專案既有 `.venv`，沿用前次隔離 HOME、uv offline/no-sync、臨時 pycache、
已校驗的分詞器測試資產與本 worktree 的測試用 Rust 執行檔。

- `ruff check src tests scripts/benchmark_pups_prefill.py scripts/pups_runtime.py`、
  `ruff format --check` 本次 8 份 Python 原始碼與測試、
  `mypy src scripts/benchmark_pups_prefill.py scripts/pups_runtime.py tests/unit/test_pups_adapter.py tests/unit/test_pups_runtime.py`
  通過（286 檔）。
- `pytest -v tests/unit/test_pups_adapter.py tests/unit/test_pups_runtime.py tests/unit/test_pups_experts.py tests/unit/test_qwen4_pups_probe.py tests/unit/test_model_router.py tests/integration/test_native_context_budget.py tests/integration/test_context_budget.py tests/integration/test_gateway_main.py`
  120 通過，含合成預熱、取消、關閉、實際編譯 C++ 核心和數值回歸。
- 沿用前次隔離環境，推論停止後單跑
  `timeout -k 10s 1050s pytest -q --tb=short -o faulthandler_timeout=90`：
  4081 通過、26 跳過、0 失敗、12 警告，370.06 秒。跳過為 NATS 2、
  動捕 3、VRM 渲染器 14、外部模型與語音 5、PowerShell 1、舊遊戲提示探針 1。
  本輪未改 Rust、Shell 或公開 API；未重跑 cargo、殼 release 建置或桌面語音驗收。

## 交接

PARTIAL，LOCAL_ONLY / NOT PUSHED，`feat/astra-opt`：

- CPU 核心、量測與回歸：`4aa926198393013c2e59ebb0b3a8b3018a653a73`。
- 模型與 Gateway 預熱、重跑工具和契約：`efafd98289ec7330d0ef0e12f10e1d18a5e612e5`。

預熱只在啟動時做一次；前綴閒置 300 秒失效、切換對話或工具變更後，
下次前景可能得重算，若整輪被取消也不會保留未完成的快取。冷機立刻送出、
長對話和長回答仍可能超過 120 秒。未驗證真實桌面、同時收音或播放語音時的負載，
背景工作仍未改用本機 35B。下一步先測閒置後重返及連續長對話，量出動態提示中
可避免重算的部分，不延長記憶保存、不移除權限檢查、不放寬逾時。

移除 `SIRO_PUPS_WARM_SESSION` 即可停用啟動預熱；清除 `SIRO_PUPS_ENABLED` 則恢復原路由。
本輪沒有更動正式環境、部署目錄、main 或標籤。GGUF、分詞器及 `.so` 均未納入 Git。
