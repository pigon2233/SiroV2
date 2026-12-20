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

三次合成請求及一次預填取消走真實模型選擇器，無網路服務、無工具執行。`SIRO_PUPS_ENABLED=1`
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
  未刪減提示。長請求及回歸見下，不將上述短輸入當實時可用。
- `ruff check src tests scripts/pups_runtime.py`、`mypy src scripts/pups_runtime.py tests/unit/test_pups_adapter.py tests/unit/test_pups_runtime.py`
  通過（285 檔）。初次相關回歸 14 例缺 GPT-OSS 測試資產；認領隔離 `.siro-data/tokenizers/gpt-oss-20b/`
  後用 `python -B scripts/setup_context_tokenizer.py` 核對固定公開資料，未下載其他模型權重。
  `pytest -v tests/unit/test_pups_adapter.py tests/unit/test_pups_runtime.py tests/unit/test_pups_experts.py tests/unit/test_qwen4_pups_probe.py tests/unit/test_model_router.py tests/integration/test_native_context_budget.py tests/integration/test_context_budget.py tests/integration/test_gateway_main.py`
  109 passed，含 mock Gateway、AVX2 與合成數值，非真實工具呼叫。無 Rust／shell／API 欄位變動。

## 第二階段：長提示

2026-12-20 17:32 Asia/Taipei，Astra，第一階段本機提交暨續作 base
`c1db893e3a38ecc7bbd2dab674c97f2465ad2c02`。同一分支及 worktree，重新認領上述
CPU、CLI、`pups*.py`（不含 router、gateway）、兩份單元測試、狀態、決策及交接文件。
目的：降低真實長提示首次與重複預填成本，確認隔離的 Gateway 實測、全套測試與退回方式。

- `SIRO_PUPS_PREFIX_CACHE=1` 另行選用，預設關閉。只存一份同對話及 privacy 的開頭，
  每次逐 token 比對，最多 3072 tokens。取出後在新 Session 複製，不能共用可變陣列，
  不保留執行緒、請求、未初始化的 KV 或後續 user、assistant、tool 輪。閒置 300 秒
  釋放，不序列化；這不是安全抹除或防止 OS swap 的保證。失敗／取消的推論不回填。
  對話 ID 空白或前綴少於 128 tokens 不使用；遇 `[SIRO_LIVE_CONTEXT]` 就截住快取，
  切點以分詞器的字元位置取得，不變更輸入。沒有分界時只取模板第一段工具和設定。
  先以 mock 回覆和真分詞器重播三輪：初測共同 3083 tokens，但此範圍含動態內容；
  加上分界後另測輸入 3628、3864、4084，三輪均僅重用相同的前 2849 tokens。
- 保留原四路點積。一版 6×16 的 FMA 分塊在 192×2048×2048 合成矩陣的五輪中位數
  34.11 → 33.25 ms，但 96 筆反而 7.04 → 10.21 ms；不採用，也不計為實機加速。
  新增 193 筆跨分批邊界的數值測試。載入 CPU 程式庫前檢查 AVX2/FMA/F16C。
  只接受請求中宣告的工具名，補支援 `browser.navigate+read` 的 `+`。
- 驗收 CLI 在上述命令尾端加 `--cache-prefix` 會額外重複一次合成工具提案，
  最後於暖機後長提示開始 0.5 秒時取消，區分串流結束和工作執行緒釋放。
  不在常駐中覆寫已映射 `.so`，本次相同原始碼及編譯選項另輸出 `pups_verified.so`。
- 最終 CLI 單獨實測 `--cache-prefix` 五項通過。43-token 繁中轉換冷首字 34.15 秒、
  暖首字 6.72 秒，總計 36.19、8.70 秒；這段太短，不會命中前綴快取。
  231-token 工具提示兩次均只提案一次 `read_note(id="T-17")`，完成時間
  44.45 → 19.33 秒，讀盤 5772.38 → 2180.65 MiB，整體峰值 RSS 3646.14 MiB。
  取消到串流返回 0.32 ms、到可接受下一請求 433 ms，輸出 0 個 chunk。
  這是單次測量，包括作業系統頁快取，非長時間分位數或語音延遲。

### Gateway 路徑與限制

獨立 HOME、臨時 SIRO_DATA_DIR、`TestClient` 攔截 `uvicorn.run`，不綁服務埠；
`SIRO_RUNTIME_PROFILE=candidate SIRO_TTS_WARM=0 SIRO_CLAUDE_ENABLED=0`
及上述本機設定，`SIRO_MODEL_MAX_OUTPUT_TOKENS=80`。在 `PupsModel._infer` 的 send
回呼拒絕任何 tool_call 並量首個 text；真實推論，沒有執行動作。
透過 `/v1/session` 取得測試 session，POST `/v1/conversations/A/turns`，
GET `/v1/agent-runs/A` 驗證 backend、state、error。只在測試延長逾時，未修改預設值。

- 第一階段 `SIRO_TURN_TIMEOUT_SECONDS=1200`，與全套 pytest 並行，輸入
  「妳好，請只用繁體中文回答一句簡短的問候，不用工具。」共 3613 tokens、6 工具；
  768 / 1536 / 2304 / 3072 / 3613 的累計秒數 201.00 / 362.70 / 536.93 / 718.26 /
  836.25，最後一次預填時峰值 RSS 3751 MiB。836.3 秒首字，845.0 秒輸出完
  「你好，今天也請多多指教。」及 `[[g:wave]]`。讀狀態沿用舊憑證，缺 `state`，
  未記錄 HTTP 碼，不能據此判定 Gateway 完成。
- 第二階段另測 `SIRO_TURN_TIMEOUT_SECONDS=1500 SIRO_PUPS_PREFIX_CACHE=1
  SIRO_WORKSPACE_ENABLED=0`，保持沒有工作區執行工具的六工具測試情境（工具目錄描述
  及長度會變，不能把兩次冷啟動直接視為同條件）。每輪送出後以原 session 及新取的
  session 各讀一次，採後者驗收；第二輪同一 A 對話輸入「再用繁體中文說一句簡短的晚安，
  不用工具。」記錄 `Session.restore` 收到的前綴長度。兩輪都要回 HTTP 200 且
  `state=completed`、無錯誤，並只還原一次。Gateway 量測與回歸並行，非獨占跑分。
- 兩輪均通過，backend `pups:qwen4-35b-a3b-ptq1_s`、`local_only`、POST 200、
  新 session GET 200、completed、error=None。第一輪 3464 tokens，779.39 秒首字、
  793.53 秒完成「你好，今天也辛苦啦。」附 `[[e:happy:0.5]]`，舊 session GET 401。
  第二輪 3724 tokens 確實還原 2691，只需預填 1033，153.50 秒首字、158.14 秒完成
  「晚安，願你今晚好好休息。」舊 session GET 200。第二輪預填後峰值 RSS 4078 MiB
  （含映射及快照，非 VRAM 或系統總記憶體）。新舊 session 都是測試取得，不代表
  已測過 Rust 自動續期。兩次輸入、負載及冷暖程度不同，不能把差值全算成快取收益。
  首輪、次輪均超過非 resident 路徑 120 秒預設逾時；未達即時或常駐驗收。

### 回歸環境

首次完整 `pytest -q --tb=short` 為 4052 通過、17 失敗、27 跳過。精簡 PATH 找不到
uv、Claude CLI 可用性及 cargo，且新 worktree 缺兩個工作區執行檔和 telemetry；
沒有修改既有測試、工具許可或測試門檻。使用隔離 HOME、Cargo 快取及既有鎖檔，
顯式指定 target（預設建置快取不在測試所找目錄）。沒有安裝到系統或改變個人設定。

```sh
cargo build --locked -j 2 -p siro-runtime -p siro-deploy --target-dir "$PWD/target"
(cd rust/siro-companion && cargo build --locked -j 2 --bin siro-telemetry-report --target-dir "$PWD/target")
cargo test --locked -j 2 -p siro-runtime -p siro-deploy
(cd rust/siro-companion && cargo test --locked -j 2)
```

Rust `siro-runtime` 24、`siro-deploy` 7、`siro-companion` 16 通過。Rust 殼及
啟動腳本均未修改，未跑殼的 release 建置或桌面硬體驗收。工具執行檔只供測試，部署
測試僅使用 pytest 臨時倉庫。沒有對 SIRO 的 main、標籤、正式服務或部署目錄操作。

Python 使用既有 `.venv`，`r` 同上，`v` 為原專案 `.venv` 絕對路徑、`bin` 為 uv
所在的使用者本機 bin 路徑。用 `env -i` 排除帳密及桌面連線，沒有開啟付費 provider
測試。先備 GPT-OSS 測試資產見第一階段。完整回歸：

```sh
env -i HOME="$r/test-home" PATH="$v/bin:$bin:/usr/bin:/bin" UV_NO_SYNC=1 UV_OFFLINE=1 \
  UV_PROJECT_ENVIRONMENT="$v" PYTHONPATH="$PWD/src" PYTHONPYCACHEPREFIX="$r/pycache" \
  OPENBLAS_NUM_THREADS=1 LANG=C.UTF-8 pytest -q --tb=short
```

並行第二次全套（上述 pytest 加 `nice -n 5`）為 4072 通過、2 失敗、26 跳過。
兩項皆在 `test_qwen_lifecycle.py` 合成語音 worker 的 150 ms 啟動期限逾時。
該檔獨立用普通優先序 `pytest -v` 32 通過，沒有調整門檻。
停掉推論後首次單跑在第 1082 項語音歸屬 WebSocket 等待超過 11 分鐘，中斷該次；
`test_speech_owner_moves_to_pet_and_back_to_web` 獨立重跑通過。這些偶發等待仍需注意。
最終獨立全套用 `timeout -k 10s 1050s pytest -q --tb=short -o faulthandler_timeout=90`
加診斷、不刪測試：**4074 通過、0 失敗、26 跳過、12 警告**，327.03 秒。跳過：
NATS 2、動捕 3、VRM 渲染器 14、外部模型及語音 5、Windows PowerShell 1、
不再適用的遊戲提示探針 1。另跑第一階段列出的相關 8 檔，113 項通過。
`ruff check src tests scripts/pups_runtime.py` 通過，5 個本階段 Python 檔
`ruff format --check` 通過，第一階段所列 `mypy` 命令通過（285 檔）。

### 交接

`feat/astra-opt` 本機實作：第一階段 `c1db893e3a38ecc7bbd2dab674c97f2465ad2c02`，
第二階段 `40a1c74d80d6b990115f909443fe633168540ba2`。後續此筆僅補交接 SHA。

PARTIAL，LOCAL_ONLY / NOT PUSHED。`SIRO_PUPS_ENABLED` 和 `SIRO_PUPS_PREFIX_CACHE`
預設皆關，回退只需維持關閉。未將 GGUF、分詞器或建置產物加入 Git。
下一步先針對靜態工具描述、動態輸入及 CPU 預填做分段剖析，在保留權限、
記憶來源與工具語義的前提下降低每輪重算量，再以預設期限驗證連續多輪、語音與長時耗電。
尚未將背景任務切到本機模型，也未證實整機自主常駐。現在不建議發布。
