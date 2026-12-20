# ASTRA-PUPS-BATCH / T07

Astra，2026-12-20 20:29 Asia/Taipei，PARTIAL，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `982d16ba05216ebd0e9d0ece2ad48651de719d55`。
依使用者規定只核對 `/srv/siro.git`，不連封存 GitHub。接續 [ASTRA-RESPONSE](ASTRA-RESPONSE.md)。

範圍：`scripts/{pups_cpu.cpp,benchmark_pups_prefill.py,pups_runtime.py}`、
`src/siro/adapters/models/pups_runtime.py`、`tests/unit/test_pups_runtime.py`、
`docs/{STATUS,DECISIONS}.md` 本項、本文件、臨時 CLAIMS 及 `/var/tmp/siro-astra-pups/runtime/`。
目標：保持 Qwen4 35B A3B PTQ1_S、原 token、前綴、工具、模型參數與 120 秒期限，
量測合批是否減少首字等待。驗證數值、取消、舊庫相容與實機；僅合成輸入，
不做真實工具、帳號或系統變更，不操作正式服務、不外送、不用 Claude。

合批提交 `7f18c5dacecf4240be0f0599eb01eec3c898a153`。T07 續認領
`src/siro/adapters/models/pups.py`、`src/siro/services/presentation/gateway.py`、
`tests/unit/test_pups_adapter.py`、`scripts/pups_runtime.py` 和本項文件。只為成功的
啟動預熱加入選配記憶體保留，驗證一般前景 TTL 不變、取消與關閉釋放、逾 300 秒重返。
另續認領 `scripts/benchmark_pups_prefill.py`，對同一層輸入交錯量測已驗證權重的專家輸出。
靜態快照與新增驗收提交 `519724c78fed3654a7ed53a82827674f2eb25f53`。

## 重跑

既有權重與 tokenizer 見[模型驗收](ASTRA-PUPS-RUN.md)。從本 worktree 執行，
`pups_tile2.so` 是上輪可信基準庫，`pups_group2.so` 是這輪的編譯輸出；
重跑請換新檔名，不覆寫使用中的 `.so`。模型及動態庫均未入 Git。

```sh
r=/var/tmp/siro-astra-pups/runtime
m=/var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf
v=/home/jasonliao/文件/Siro/SiroV2/.venv
lib="$r/pups_group2.so"
g++ -std=c++17 -O3 -ffast-math -mavx2 -mf16c -mfma -fopenmp -fPIC -shared \
  -Wall -Wextra -Werror scripts/pups_cpu.cpp -o "$lib"
probe() {
  env -i HOME="$r/test-home" PATH="$v/bin:/usr/bin:/bin" PYTHONPATH="$PWD/src" \
    PYTHONPYCACHEPREFIX="$r/pycache" OPENBLAS_NUM_THREADS=1 OMP_WAIT_POLICY=PASSIVE \
    LANG=C.UTF-8 nice -n 8 timeout -k 10s 1740s python -m "$1" "$m" \
    --library "$lib" --threads 8 "${@:2}"
}
probe scripts.benchmark_pups_prefill --tokens 208 --layers 8
probe scripts.benchmark_pups_prefill --tokens 208 --layers 8 --compare-experts "$r/pups_tile2.so"
probe scripts.pups_runtime --tokenizer "$r/tokenizer.json" --gateway --compact-context
probe scripts.pups_runtime --tokenizer "$r/tokenizer.json" --gateway --compact-context --follow-up --idle-resume
probe scripts.pups_runtime --tokenizer "$r/tokenizer.json" --cache-prefix
```

## 效能與適用範圍

- 同一層 8 路專家排序後，最多合併 32 個矩陣、512 次 token 指派，單一專家可達
  1536。共用 OpenMP 工作組，AVX2 合併量化查表索引，保留逐專家遞增回加。
  新庫由 `SIRO_PUPS_CPU_LIBRARY` 指向才生效；改回可信舊庫會走單專家分支。
- 合成 PTQ1_S、seed 42、8 線、27 次交錯，逐值一致。每專家 7 筆、32 專家，
  2048 → 512 中位數 10.187 → 5.040 ms；反向 7.769 → 4.241 ms。每專家 1 筆、
  8 專家分別 1.027 → 0.812、1.238 → 1.038 ms。只計矩陣，不代表整輪。
- 種子 2026、208 tokens、前八層，不計驗證與 embed。舊庫原程式單次 3.608 秒，
  新庫單次 4.081 秒，其中專家 2.085 / 2.088 秒，實體讀取 1359.54 / 776.80 MiB。
  各層加總相同，末層 -977.4308035428371。分開啟動的結果有波動，不能宣稱每次都快。
- `--compare-experts` 使用同一檔案描述符、同一層輸入及新 Python 分派。每層首次呼叫
  不算入比較，新舊庫各再跑四次，順序 AB / BA / BA / AB；64 份輸出逐值一致。
  各層專家中位數加總舊 1.783 秒、新 1.536 秒（-13.9%）。這包含路由、共享專家與讀取，
  不含注意力、其他網路和首字生成。此次在另一個 Gateway 閒置期間執行。
- 本機 35B 六工具、`browser`、合成問候和晚安、每輪 120 秒、最多輸出 80 tokens，
  不開埠、不執行工具。與[前輪第二組](ASTRA-RESPONSE.md)同為 3048 / 3076 tokens，
  各還原 2850。預熱 284.43 → 250.82 秒，首字 21.88 / 22.83 → 19.18 / 19.61 秒，
  完成 30.59 / 25.60 → 27.64 / 22.62 秒，峰值 RSS 3997 MiB（含映射）。
  兩輪文字與前次一致，皆成功。不同時段的實測樣本，不是控制背景負載的比較。
- `SIRO_PUPS_KEEP_WARM=1` 需搭配本機 Pups、`SIRO_PUPS_PREFIX_CACHE=1`、
  `SIRO_PUPS_WARM_SESSION=browser` 及 candidate Gateway；`SIRO_PUPS_COMPACT_CONTEXT=1`
  為本次量測的另一個獨立選項。只在啟動靜態請求成功時保留一份 marker 前的快照，
  包含固定身分設定、政策與工具說明，不含歷史、動態觀測或記憶。只在同 session、
  本機隱私、前綴 token 全等時複製使用。前景新建快照仍為 300 秒，程序關閉即釋放；
  設 `SIRO_PUPS_KEEP_WARM=0` 重啟恢復原期限。不會消除首次預熱成本。
- `--follow-up --idle-resume` 全部 `completed`，另一次啟動及預熱 261.10 秒；
  第一輪結束後實際停發前景請求 305 秒。四輪總輸入 3045 / 3097 / 3130 / 3162，
  每輪還原 2850 tokens，首字 18.41 / 19.04 / 21.45 / 27.14 秒，
  完成 34.25 / 24.88 / 22.53 / 29.42 秒。第三輪設定虛構船名，第四輪只問名稱，
  回覆「藍松果。」屬同一段對話，不是持久記憶驗收。快照 NumPy 陣列合計 188.34 MiB
  （非整體 RAM 增量），程序峰值 RSS 4301 MiB。預熱期間有相關測試，兩輪間有其他實驗。
  閒置期間另觀測到一次 355 tokens、零工具請求，下一輪已重置計時與文字緩衝。
  之後驗收程式加上 `foreground` 標記並只記錄 browser 文字，不改產品推論。
- 獨立 `--cache-prefix` 端口實測（非完整 Gateway）：43 tokens 繁中轉換冷／暖首事件
  31.51 / 5.30 秒；231 tokens `read_note(T-17)` 提案兩次皆正確，完成 35.39 / 18.28 秒，
  未執行工具。另一個合成請求進行 0.5 秒後取消，0 個輸出片段，串流結束 0.59 ms、
  CPU 工作槽可重用 369 ms（各自從取消時算起，單次樣本）。這不是麥克風到停播延遲。

## 回歸

沿用 [ASTRA-DUPLEX](ASTRA-DUPLEX.md) 的隔離 HOME、既有唯讀 `.venv` 與離線測試環境。

- 嚴格 C++ 建置、`ruff check src tests scripts/pups_runtime.py scripts/benchmark_pups_prefill.py`、
  七檔 `ruff format --check`、`mypy src scripts/{pups_runtime,benchmark_pups_prefill}.py
  tests/unit/test_pups_{runtime,adapter}.py`（288 檔）通過。
- `pytest -v tests/unit/test_pups_{runtime,adapter,assist,experts,compact}.py
  tests/integration/test_{native_context_budget,context_budget}.py --tb=short`
  98 通過、1 個 FastAPI TestClient 相依項棄用警告。
- 探針修改後另用 mock `PupsModel._infer` 插入四次交錯背景輸出，四輪前景皆未混入
  背景文字。`timeout -k 10s 1050s pytest -q --tb=short -o faulthandler_timeout=90`
  全套 4101 通過、26 跳過、0 失敗、12 警告（367.65 秒）。
- 未改 Rust、Shell、公開 API 或部署設定，未重跑 Cargo、腳本或真人音訊驗收。
  未操作正式服務、部署暫存或標籤。`/srv/siro.git` main 仍為
  `177d0e3cc01ae44b165e416c02da83105a3bb230`，LOCAL_ONLY / NOT PUSHED。

下一步：對有來源記憶、較長對話及 GSV 併發實測，分離動態輸入重算和權重讀取成本。
在獲准的 `siro` 環境驗證真人插話。尚非即時連續對話，未達部署建議門檻。
