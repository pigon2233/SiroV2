# ASTRA-PUPS-RUN — T07 本機 35B 文字生成

2026-12-20 Asia/Taipei，Astra，PARTIAL，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `1aa2f0a805f2f58ebcb996a8930b365a590a8929`。
使用者指定僅核對 `/srv/siro.git`（main `177d0e3cc01ae44b165e416c02da83105a3bb230`）
與本機工作區，不存取已停用的 SIRO GitHub。依 [上階段量測](ASTRA-PUPS-IO.md) 續作。

- 範圍：`scripts/pups_runtime.py`、必要時 `scripts/pups_cpu.cpp`、
  `tests/unit/test_pups_runtime.py`、本文件、`docs/STATUS.md` 本項、暫時 CLAIMS 列；
  參考套件及實驗建置限 `/var/tmp/siro-astra-pups/runtime/`，不加入 Git。
- 驗收：指定 PTQ1_S 35B，低記憶體 CPU 文字生成、繁中與工具選擇、效能與取消。
  接線前另行核對認領。只用合成資料，無真實工具執行、私人資料、雲端推論、正式服務、
  個人設定、部署或禁改檔案。
- 17:19 Asia/Taipei，完整 40 層首次繁中生成通過後擴充認領：運算拆到
  `src/siro/adapters/models/pups_runtime.py`，另含同目錄 `pups.py`、`router.py`、
  `src/siro/services/presentation/gateway.py` 的選配精確預算、
  `tests/unit/test_pups_adapter.py` 及 `docs/DECISIONS.md` 本項。
  不改公開 API、其他 provider、工具權限或已部署的設定。

## 可重現建置

同上一階段的固定 GGUF SHA-256。未要求使用者登入；Go 公開模組索引逾時，未取得
PrismML 引擎。僅參考 PyPI `transformers==5.27.1`（Apache-2.0，`qwen4_exp`）
及 `llama-cpp-python==0.3.38`（MIT，內含 `conversion/qwen4exp.py`、`src/models/qwen4exp.cpp`）
的計算和排列規則，沒有安裝這些套件、執行下載的 Python 或散布上游原始碼。
使用已鎖定環境內 NumPy、Jinja、tokenizers，不修改依賴。Linux x86-64，需 AVX2/FMA/F16C、
G++、OpenMP。只載入自己建置且路徑可信的 `.so`；不能用他人可寫目錄部署。

在隔離 worktree，PATH 指向專案 `.venv/bin`。下列 `r` 為本次已備妥的實驗資產；
[原版 tokenizer.json](https://huggingface.co/LoyalAI/Pack-of-Pups/resolve/0fd0bfd5114e9bb85a1423a2908c6eac22ccdc66/tokenizer.json)
SHA-256 `acfb8b5f1aefe5b6705cb33f4bd82e0525efcd6c26658f26a15397696983262e`。

```sh
r=/var/tmp/siro-astra-pups/runtime
g++ -std=c++17 -O3 -ffast-math -mavx2 -mf16c -mfma -fopenmp -fPIC -shared -Wall -Wextra -Werror scripts/pups_cpu.cpp -o "$r/pups_prefill.so"
PYTHONPATH=src OPENBLAS_NUM_THREADS=1 OMP_WAIT_POLICY=PASSIVE nice -n 10 python -B -m scripts.pups_runtime \
  /var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf --library "$r/pups_prefill.so" --tokenizer "$r/tokenizer.json"
```

三次合成請求走真實模型選擇器，無網路服務、無工具執行。`SIRO_PUPS_ENABLED=1`
搭配絕對路徑 `SIRO_PUPS_MODEL`、`SIRO_PUPS_CPU_LIBRARY`、`SIRO_PUPS_TOKENIZER`，
`SIRO_PUPS_THREADS=6`（1–8）。未設定開關時不載入模型。失敗時不送其他模型。
啟用時務必讓 `SIRO_CONTEXT_WINDOW_TOKENS` 不大於 8192，並包含回覆預留。
不更改正式 env。回退：關閉此開關／不採用本分支；沒有資料庫或 API 遷移。

## 第一階段結果

- 40 層全量文字路徑：F32、Q8_0、PTQ1_0、PTQ1_S，真實 256 選 8 加共享專家，
  PLE、超連接、Gated Delta、RoPE、KV。初版錯用 SiLU 輸出亂碼，依 Qwen4 專用
  `output_gate_type=sigmoid` 更正後繁中正確。未使用 GPU、替代模型或預製回答。
- 64-token 分批版：43-token 繁中轉換首事件冷 37.70 秒（含權重校驗）、暖 11.67 秒，
  正常結束且逐字符合；231-token 測試只提出一次 `read_note(id="T-17")`，
  75.25 秒、讀盤 12402.86 MiB。四路點積與 192-token 分批版同樣三項通過，冷 38.78、
  暖 11.99 秒，工具 71.58 秒、讀盤 9911.66 MiB，程序峰值 RSS 3331.37 MiB。
  單次觀測，頁快取和並行工作影響耗時。工具完整驗證後才發出，不能當成工具首 token 時間。
- 初測 candidate 僅「你好」已有 3612 tokens（含 6 工具、2784-token system）加 1536 回覆；
  2048 上限如期拒絕。新增 4-token 池化 QSA、8192 上限、768-token 專家合批，
  未刪減提示。最終長請求與全套回歸待收尾，不將上述短輸入當實時可用。
- `ruff check src tests scripts/pups_runtime.py`、`mypy src scripts/pups_runtime.py tests/unit/test_pups_adapter.py tests/unit/test_pups_runtime.py`
  通過（285 檔）。初次相關回歸 14 例缺 GPT-OSS 測試資產；認領隔離 `.siro-data/tokenizers/gpt-oss-20b/`
  後用 `python -B scripts/setup_context_tokenizer.py` 核對固定公開資料，未下載其他模型權重。
  `pytest -v tests/unit/test_pups_adapter.py tests/unit/test_pups_runtime.py tests/unit/test_pups_experts.py tests/unit/test_qwen4_pups_probe.py tests/unit/test_model_router.py tests/integration/test_native_context_budget.py tests/integration/test_context_budget.py tests/integration/test_gateway_main.py`
  109 passed，含 mock Gateway、AVX2 與合成數值，非真實工具呼叫。無 Rust／shell／API 欄位變動。
