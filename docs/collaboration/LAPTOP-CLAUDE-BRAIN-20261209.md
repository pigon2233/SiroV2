# LAPTOP-CLAUDE-BRAIN — 筆電以 Claude CLI 為主腦（2026-12-09）

- 執行者：Claude（Claude Code），主人當面授權本機 commit／merge，不 push。
- 分支：`feat/laptop-claude-main-brain`，base `910d20d`（已 fast-forward 進本機 `main`）。
- 允許路徑：`src/siro/adapters/models/router.py`、`src/siro/adapters/models/claude_cli.py`、
  `tests/unit/test_model_router.py`、`config/hosts/laptop.env`、`docs/MODEL_ROUTING.md`、
  `docs/DECISIONS.md`（D83）、`docs/STATUS.md`、本檔。未碰電腦操控與 Windows 專用檔。
- GitHub 帳號停用，無法認領；本檔只是本機紀錄，不是鎖。

## 調查（線上 8000 埠，改動前）

- `/v1/runtime`：`runtime_profile=candidate`、`routes.model=cloud:router`（無本機 provider）、
  `host_capabilities.claude=available`；`brain.task` 在工具清單，`available: true`、`model_visible: true`。
- `/v1/brain/status`：`chat_route=local`、`model=sonnet`、`last_run=null`（從沒被呼叫）。
- 實送「幫我看一下這台電腦現在的磁碟剩多少空間」：有叫 `computer.execute df -h`，回答者
  `groq:openai/gpt-oss-20b`。所以不是 qwen3:4b 攔截，而是 Groq 20B 當主腦、Claude 只在寫程式／規劃字樣才進來。
- `SIRO_BRAIN_CHAT=claude` 是 `--tools ""`／`--max-turns 1` 的純文字路徑，會丟掉工具，不適合當主腦。

## 修改

見 D83。router 新增 `SIRO_CHAT_ROUTE=claude`；Claude 系統提示刪「不要修改檔案」並要求直接用工具／`brain.task`；
`laptop.env` 改 `SIRO_CHAT_ROUTE=claude`、額度 120／5h、400／日。

## 驗證

- 全套 pytest：3836 passed／15 failed→修正 `test_l3_brain_routing` 的額度斷言後剩 14 個，皆在改動前 `910d20d` 同樣失敗（launcher、tool_catalog、computer_use_chat_hook、frontend speech）。
- `pytest tests/unit/test_model_router.py tests/integration/test_chat_route_memory_privacy.py tests/unit/test_brain_chat.py` 通過；
  `ruff check`／`ruff format --check`／`mypy src/siro/adapters/models` 通過。
- 真實整合（隔離閘道：本工作區、埠 8010、暫存資料目錄、主人帳號已登入的 claude、真 Groq）：
  1. 磁碟空間 → Claude 叫 `computer.execute df -h` 並回答。
  2. 「寫 sysinfo.sh 並執行」→ 改提示前 Claude 拒絕寫檔；改後 Claude 叫 `brain.task`，大腦 8.3 秒寫好並執行，
     檔案實際存在、內容正確，結果主動回報。
  3. 「查 Python 最新穩定版」→ Claude 叫 `browser.navigate+read` python.org 回答。
  4. 閒聊兩句：整輪 3.3／2.3 秒；7 輪共 14 次 Claude 呼叫。
- 未驗：部署到 `siro` 帳號的線上服務（需 sudo 重新部署）、語音／桌寵端體感、額度用完時的退回提示實機。

## 線上部署 v0.1.1-laptop（2026-12-09 09:58）

- 第一次：部署前備份回 `data_in_use`（服務開著），失敗、未切換。第二次：先停服務，但 `siro` 沒有 cargo，建置失敗；
  補跑腳本的 ERR trap 在函式內沒有觸發（沒設 `set -E`），服務一度離線。第三次：沿用 v0.1.0 的 `siro-runtime`
  （runtime 原始碼未變）＋`--skip-build`，smoke 通過，`current → v0.1.1-laptop`，gateway／telegram active。
- 線上實測（8000 埠）：查磁碟 → Claude 叫 `computer.execute`（整輪 13.1 秒）；寫 `sysinfo.sh` 並執行 → Claude 叫 `brain.task`，
  大腦 227.7 秒完成（ok），檔案為 siro 擁有、可執行，再請她執行得到正確輸出；`sudo -n whoami` → `PermissionError`（見 D84）。

## D84 後續（v0.1.2-laptop）

`SIRO_PRIVILEGED_EXEC`、drop-in 與 `siro-deploy` 修正見 D84；`tests/integration/test_privileged_exec.py` 4 passed，
`cargo test/clippy -p siro-deploy` 通過。線上部署待主人以 sudo 執行。

狀態：PARTIAL。LOCAL_ONLY／NOT PUSHED。
