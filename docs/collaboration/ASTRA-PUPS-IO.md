# ASTRA-PUPS-IO — T07 低記憶體專家讀取實驗

2026-12-20 Asia/Taipei，Astra，專家實驗通過、T07 真推論 PARTIAL，LOCAL_ONLY / NOT PUSHED。
`feat/astra-opt`，`/var/tmp/siro-astra-opt`，base `69ce78761602c28191199527342cadbf4be9d8e3`。
沿用 [ASTRA-QWEN4-PUPS](ASTRA-QWEN4-PUPS.md) 隔離工作區、權重和模型校驗器；
使用者指定不依賴外部引擎繼續。僅核對本機 `/srv/siro.git`、worktree 和 CLAIMS，不使用外部 SIRO GitHub。

- 認領：`scripts/benchmark_pups_experts.py`、`tests/unit/test_pups_experts.py`、本文件、
  `docs/STATUS.md` 本項；`docs/collaboration/CLAIMS.md` 只暫時登記。
- 使用現有環境的 NumPy 與已下載的指定 GGUF。只讀權重，不使用私人資料、雲端模型、
  真實工具、正式服務或全域快取控制。不改 provider、API、系統、release 或禁改檔案。
- 驗收：完整 SHA-256、合成與獨立參考數值測試、40 層相同路由的讀取一致性、
  實際 CPU 專家分支計算、讀盤耗時和程序峰值 RSS。非對話能力或 tokens/s 驗收。

## 權重與重跑

先前交接的未完成下載已續傳完成。`pack-of-pups-PTQ1_S.gguf` 實測 17,131,740,704 bytes，
SHA-256 `fa440f1d8db19c5491043fb1da62724f89e71c013e25bee4cf3ea3c965036335`。
僅適用上一份交接的指定版本；先對同一個已開啟的檔案做完整校驗，才使用固定目錄位置。
解碼依據：該封裝 `runtime/pack-of-pups-ptq1s-prism.patch` 的 PTQ1_S 排列、
[Loyal 原始設定和 unpack.py](https://huggingface.co/LoyalAI/Pack-of-Pups/tree/0fd0bfd5114e9bb85a1423a2908c6eac22ccdc66)。
不需要安裝 PrismML，未將權重、第三方補丁或二進位檔加入 Git。

在隔離工作區使用專案原有 `.venv/bin` 的 Python 3.14.4、NumPy 2.5.3：

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 nice -n 10 python -B -m scripts.benchmark_pups_experts \
  /var/tmp/siro-astra-pups/pack-of-pups-PTQ1_S.gguf
```

## Linux 實機（合成輸入、真權重）

Ryzen 9 5900HX，CPU-only。seed 35；40 層各自使用相同合成向量，真 F32 router
各選 8/256；沒有沿 transformer 傳遞隱狀態，並非真實對話路由分布。
每步 960 個矩陣、有效資料 270 MiB。對齊後以 `O_DIRECT` 讀取，無 buffered fallback。
每層讀完才進下一層；時間含 dispatch、複製與等待，排除路由、驗檔、payload 雜湊與專家計算。
三種讀法依序重播同一條 trace，資料 SHA-256 一致：
`1e62f633e4a71eb52d1532c13a5bbc045059c30c256bd68dd5b789781c15f3ff`。

- 最終版單次樣本：初始輸入逐筆 851.15 ms、四線 310.13 ms、四線填快取 365.73 ms，
  三者 `/proc/self/io` 讀取均 273.75 MiB。冷填快取有額外成本。
- 第二步 `0.8*x + 0.6*noise`：逐筆 826.65 ms、四線 304.96 ms、四線快取 194.44 ms；
  每層只保留前一步選擇，命中 390/960，讀盤由 273.75 降至 162.54 MiB。
  初版同一步分別 815.24、305.77、192.01 ms。第三步刻意完全重複，命中 960/960、
  0 MiB、0.35 ms，僅作上界對照。程序峰值 RSS 328.99 MiB，非總系統 RAM 或完整模型需求。
- 第 0 層 8 個專家（不含讀盤）：旋轉、解碼、SwiGLU、依 top-8 softmax 加權，
  逐筆 372.26 ms、四線含建池 104.30 ms，輸出逐值相同，L2 11.378275。
  額外以 `tests.unit.test_pups_experts.scalar_block` 核對第一個輸入第 0、19、39 層
  每個入選矩陣首尾各 36 bytes，共 144 blocks / 18,432 數值，`rtol=2e-6` 通過，
  最大絕對誤差 5.29e-9。這只驗證 PTQ1_S 解碼，不是整層對上游的等價證明。

## 驗證與後續

- `ruff check --no-cache src tests scripts/benchmark_pups_experts.py`、新增兩檔 `ruff format --check`、
  `mypy src`（280 檔）、新增兩檔 mypy 均 exit 0。工具啟動中斷後已補跑。
- `pytest -v tests/unit/test_pups_experts.py tests/unit/test_qwen4_pups_probe.py`：
  22 passed，合成、mock 和本機 loopback；不需下載。未改 Rust、shell 或 API，未跑其測試。
- 尚未驗證共享專家、注意力、逐層查表、完整生成、繁中、工具選擇、swap 長時間負載或語音共存。
  下一步先以相同輸入對照完整單層參考輸出，再評估融合解碼與矩陣乘法；不把單層外推為 tokens/s。
- 暫停後重新核對本機 main、總部與認領，再延長原登記。提交前僅上述範圍有變更，
  暫時認領清回原狀。回退：不採用本實驗分支；不影響 SIRO 服務。
  本次提交完整 SHA 可用 `git log -1 --format=%H -- scripts/benchmark_pups_experts.py` 查閱。
