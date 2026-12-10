# CONTEXT-OVERFLOW-TRIM — 對話太長導致每輪「回覆未完成」（2026-12-10）

- 執行者：Claude（Claude Code）。分支 `fix/context-overflow-trim-20261210`，base `ceda579`（main）。
- 主人要求找最佳解並修正。GitHub 帳號停用，無法認領；本檔只是本機紀錄。
- 允許路徑：`src/siro/services/agent/context.py`、`tests/integration/test_context_summary.py`、
  `docs/DECISIONS.md`（D86）、`docs/STATUS.md`、本檔。

## 調查（線上 v0.1.4-laptop）

- 常駐主腦紀錄每輪 `ok: True`，00:57 後沒有新回合。
- `/v1/activities/changes`：00:59:32、00:59:52、01:00:00、01:00:08、01:03:27 五輪皆在約 40 ms 內 `failed`，
  phase `ContextBudgetExceeded`，請求沒有送到 Claude。
- 原因：48 則歷史 × 500–700 字回覆 > 65536 bytes；摘要門檻 1024 字，縮不到；之後每輪同樣失敗。

## 修改

見 D86。`ContextBudgetModel._compact`：先摘要，仍超過則依序在較舊的 user 訊息處切掉前段（保留所有 system 訊息），
本輪不可切；全部無效才丟出原錯誤。

## 驗證

- 新增 3 個測試（中長回覆溢位時丟最舊回合且保留本輪、本輪工具配對完整、關閉摘要時嚴格失敗、單獨本輪過大仍失敗）；
  context 相關 4 個測試檔 119 passed。
- 全套 pytest：14 failed／3884 passed／10 skipped；14 個失敗以未修改的 main（`ceda579`）重跑完全相同，屬既有問題。
- ruff check／format、mypy 通過。
- 未做：線上部署與真機重現（需主人以 sudo 部署新版；部署時閘道重開，目前卡住的對話也會恢復）。

LOCAL_ONLY／NOT PUSHED。

## 與 SIRO 線上自改的整合（2026-12-10）

- 第一次部署 `v0.1.5-laptop` 失敗：線上 release 有 SIRO 大腦自己的 6 個 commit（`69f54f8`…`256cfc4`，sway kiosk、記憶摘錄、
  每日巡檢），部署鏡像沒有這些物件，`git diff` 失敗被當成 runtime 變更，無 cargo 而中止（舊版已重啟）。
- 以 git bundle 取回為 `siro/live-v014-20261210`，合併進本分支（STATUS 兩邊新增段落都保留）。
  合併後全套 14 failed／3892 passed／10 skipped（同一組既有失敗），ruff／format／mypy 通過，`bash -n` start-kiosk／kiosk-session 通過。
