# ASTRA-LOCAL-FOLLOWUP / T20

Astra，2026-12-20 Asia/Taipei，`feat/astra-opt`，`/var/tmp/siro-astra-opt`，
base `42f68d649ba4dc48edef9793e51580aa46d5bb68`。PARTIAL，LOCAL_ONLY / NOT PUSHED。
使用者指定 `/srv/siro.git`，不聯絡封存 GitHub。接續既有 Agenda、主動念頭、
候選對話日誌與 T07 本機前景優先。僅做 T20 已有主動流程的本機子切片，非整卡驗收。

範圍：`src/siro/agenda/{core,initiative,followup}.py`、
`src/siro/services/{agent/runs,presentation/gateway,presentation/integrated}.py`、
`tests/{unit/test_local_followup,integration/test_local_followup_gateway}.py`、
`scripts/pups_followup.py`、`docs/{STATUS,DECISIONS}.md` 本項、本文件、暫時 CLAIMS 列、
隔離 runtime。驗收：本機模型可選擇提問或不開口，無有效來源不呼叫、不外送、
不替使用者執行動作、前景及暫停優先、同一來源重啟不重問、七天合成情境。
只用合成對話與臨時 DB；不改正式服務、個人檔案、API 欄位或部署。

## 收尾與驗證（2026-12-20）

- 修正 `src/siro/agenda/initiative.py` 的 `last: datetime | None` 型別註解與
  `src/siro/services/presentation/integrated.py` 行長。
- 補齊 `tests/integration/test_local_followup_gateway.py`（4 項：SQLite 來源與
  記憶修訂截斷、`IntegratedCompanion` 單次注入與跨會話隔離、`gateway` 啟用條件）。
- 驗證：`ruff check src tests scripts/pups_followup.py`、`mypy src scripts/pups_followup.py`
  （286 檔）通過；針對性 `pytest` 63 通過；全套 `pytest` 4138 通過、24 跳過，
  `test_gateway_main.py` 補設 `UV_PROJECT_ENVIRONMENT` 後 8/8 通過（0 失敗）。
- 限制：`scripts/pups_followup.py` 實機 35B 推論與實機長期桌面驗收尚未執行，仍維持 PARTIAL。
