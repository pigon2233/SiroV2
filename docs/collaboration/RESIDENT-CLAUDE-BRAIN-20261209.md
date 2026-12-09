# RESIDENT-CLAUDE-BRAIN — 常駐 Claude 主腦（2026-12-09）

- 執行者：Claude（Claude Code）。分支 `feat/resident-claude-brain`，base `0a09836`（已包含 STT 幻覺過濾 `4452a36` 與其後的 kiosk 修正）。
- 主人選方案 B（常駐主腦）。GitHub 帳號停用，無法認領；本檔只是本機紀錄。
- 允許路徑：`src/siro/adapters/models/{claude_resident,router}.py`、`src/siro/ports/models.py`、`src/siro/core/conversation.py`、
  `src/siro/services/presentation/{gateway,integrated}.py`、`tests/unit/test_claude_resident.py`、`config/hosts/laptop.env`、
  `docs/DECISIONS.md`（D85）、`docs/STATUS.md`、本檔。

## 調查

- 主腦每次呼叫都重開 `claude -p`（`--no-session-persistence`、`--tools ""`）：本機實測空問題 3.2–4.8 秒。
- 多步驟交給 `brain.task`：另一支 Claude、另一個 session，線上 227.7 秒才回報，中間無聲。
- 含任務動詞的句子先多一次一次性 Claude 分類（自動規劃），`assistant_started` 前就多約 2.7 秒。
- CLI 2.1.340 的 stream-json 常駐模式：第二輪起約 0.7 秒開始回應；interrupt 控制訊息可停止當前回合並保留 session；
  `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` 讓 `sleep` 等指令在前景完成；`--strict-mcp-config` 與 `ENABLE_CLAUDEAI_MCP_SERVERS=false` 不載入額外 MCP。

## 修改

見 D85。新增 `ResidentClaudeModel`；`ModelRequest.conversation_id`（只有主對話設定）；router 在 `SIRO_CLAUDE_RESIDENT=1`
且 `SIRO_CHAT_ROUTE=claude` 時以常駐模型當 claude provider（一次性 CLI 當旁路與後備）；gateway 準備大腦工作區與權限參數；
integrated 在常駐模式下停用工具預判與自動規劃、回合逾時預設 900 秒。

## 驗證

- `tests/unit/test_claude_resident.py` 10 passed（假程序：共用程序與 session、resume、人格變更重啟、額度錯誤、resume 失敗清除、取消與放棄時 interrupt、去除工具目錄）。
- 全套 pytest：14 failed／3869 passed；14 個皆為改動前就失敗的 launcher、tool_catalog、computer_use_chat_hook、frontend speech（tool_catalog 等 6 個已在 base 上重跑確認）。
  ruff check／format、mypy 通過。
- 真實整合（隔離閘道：埠 8010、暫存資料與大腦目錄、本機已登入的 claude、無 Groq key）：
  打招呼 1.4 秒；查磁碟 2.5 秒；寫 `sysinfo.sh` 並執行 5.8 秒；「繼續」加記憶體用量 11.9 秒；問「剛剛做了哪幾件事」1.9 秒正確列出四件；
  `todo.txt` 建立 2.7 秒、「繼續」修改第二項 2.9 秒，檔案內容正確。工具前的「我先…」約 3.4 秒即串流到前端。
  直接用 adapter 測：關掉程序再開，新程序 `--resume` 後仍記得檔名與內容。
- 有一次首輪 186 秒（之後重跑同樣步驟 4 秒，事件時間線正常），推測是 API 端延遲；未重現。

## 稱呼（同分支追加）

使用者要求不再被叫「主人」，改叫「庫洛米」。新增 `SIRO_OWNER_NAME`（`siro.core.addressing`；未設定時各主機維持原樣），
`laptop.env` 設為庫洛米。稱呼規則加進共用人設（所有聊天路徑與常駐主腦）、一次性 Claude、主動開口、觸摸、感測器、
睡前回顧、brain chat 的提示，Telegram 拒絕陌生人的固定句改為「我只跟庫洛米聊天」。內部提示仍用「主人」當角色名稱，
規則說明那只是角色、不是稱呼。`tests/unit/test_addressing.py` 7 passed；全套失敗集合不變（14 個既有失敗，3877 passed）。
隔離閘道實測：「你都怎麼稱呼我」→「我都叫你庫洛米」，道晚安與轉述 USER.md 時也用庫洛米。
已部署的大腦工作區檔案（CLAUDE.md／SOUL.md／USER.md）不會被覆寫，裡面的「主人」靠規則處理。

## 線上部署（2026-12-09 22:53）

- `v0.1.3-laptop`（`374c980`）：本機裸鏡像 `/var/tmp/siro-deploy-src.git` 當 `--repo`；新版 drop-in（`PrivateTmp=false`）裝上後
  gateway `uid_map` 變成 `0 0 4294967295`，不再在 user namespace 裡。沿用 v0.1.2 的 `siro-runtime`，smoke 通過，模型自動帶過去。
- 但 `SIRO_CLAUDE_RESIDENT`、`SIRO_OWNER_NAME` 沒有進到 gateway：`scripts/launch_companion.py` 只放行 `_ALLOWED_ENV_KEYS`。
  補上這兩個與 `SIRO_CLAUDE_RESIDENT_MODEL`／`_MAX_TURNS`、`SIRO_TURN_TIMEOUT_SECONDS`，並新增測試：
  `config/hosts/*.env` 的每個鍵都必須被啟動器放行。重新部署為 `v0.1.4-laptop`。

- `v0.1.4-laptop`（`ea1a485`，22:55）部署成功：gateway 環境有 `SIRO_CLAUDE_RESIDENT=1`、`SIRO_OWNER_NAME=庫洛米`，
  `uid_map 0 0 4294967295`，`sudo -u siro sudo -n whoami` → root。
- 線上實測（8000 埠，session `s-live-check`）：「怎麼稱呼我」→「庫洛米」1.9 秒；`sudo -n whoami` → root 2.1 秒；
  在大腦工作區建 `live-check.txt` 1.8 秒；「繼續」加一行並念出 2.0 秒，內容正確。`model_actual=claude:sonnet`。
- 小問題：回覆偶爾帶表情符號與反引號（會進語音），待之後收斂。

## 未做

- 部署到 `siro` 帳號（需 sudo 重新部署）；語音端體感。
- SIRO 專屬工具（可見瀏覽器 `browser.*`、畫面操控）以 MCP 橋接給常駐 session。
- 常駐模式下主對話不經 SIRO 工具提案／核准紀錄；工作進度只靠 Claude 先說一句，語音要等整輪結束才念。

狀態：DONE（v0.1.4-laptop 已部署並線上驗證；MCP 橋接等後續另開）。LOCAL_ONLY／NOT PUSHED。
