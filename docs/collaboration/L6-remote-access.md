# L6 遠端入口：Telegram、網頁、SSH — 交接

- 任務：《Siro 筆電常駐計劃書》L6（來源 `https://siro-qttb.pages.grok.bot/`，2026-12-07 版，
  頁面需瀏覽器 iframe 標頭才讀得到，摘錄見下）
- 執行者：Claude（Opus 5.5），2026-12-08
- 分支：`feat/l6-remote`，base `901b2ba`（L5 已 fast-forward 合入本機 `main`）
- 狀態：**PARTIAL**：程式與自動化測試完成；三條驗收都需要真機、真 token、真手機，尚未執行
- 遠端：**LOCAL_ONLY / NOT PUSHED**（GitHub 帳號不可用，未 push、未開 PR）

## 計劃書 L6 原文摘錄

目標：不在筆電前也能跟她聊、看狀態、維修。

1. Telegram 轉接（要新寫）：文字走和網頁聊天同一條 Core 路徑，只接受你的 chat id，token 只放筆電 `.env.local`。
2. 網頁介面走 Tailscale：閘道只綁 127.0.0.1；用 `tailscale serve` 轉到 loopback，並把 tailnet 網址加進允許清單。
3. 遠端要有真正的驗證：`/v1/session` 帶 Origin 就拿 token，開給 tailnet 不夠。
4. SSH：只允許金鑰登入，Tailscale 內網連線。

驗收：
- 手機 Telegram 傳訊息，她回覆，且別的帳號傳訊被拒絕
- 手機用 Tailscale 網址開得到介面，沒登入就看不到內容
- 從 Windows 用 SSH 連進筆電，不需密碼

## 做了什麼

| 檔案 | 內容 |
|---|---|
| `src/siro/services/presentation/remote_access.py` | 新增 ASGI 中介層（HTTP＋WebSocket）。帶 `X-Forwarded-For`／`X-Forwarded-Host`／`Forwarded`／`Tailscale-User-Login`，或 Host 是 `*.ts.net`／設定的遠端主機者，視為遠端。遠端未設定時一律 403。設定後要先在 `/remote/login` 輸入密碼，拿到 HttpOnly＋Secure＋SameSite=Strict cookie（12 小時），才看得到任何頁面、API、WS。連錯 5 次鎖 60 秒；登入 POST 要求 tailnet Origin。 |
| `src/siro/services/presentation/gateway.py` | `create_app(remote_access=…)`；遠端 origin 併入允許清單；最外層掛中介層；`main()` 讀 `SIRO_REMOTE_PASSWORD`＋`SIRO_REMOTE_ORIGINS`。仍綁 `127.0.0.1`。 |
| `src/siro/services/remote/telegram.py` | Telegram 轉接器：獨立程序，當成本機閘道的普通客戶端（`/v1/session` → `/ws/control` → `POST /v1/conversations/telegram-<chat_id>/turns`），所以走的就是網頁聊天的 Core 路徑。只收私訊，而且 chat id 與 sender id 都要在 `SIRO_TELEGRAM_ALLOWED_CHAT_IDS` 內，其他人回固定拒絕句、不進 Core。轉發 `assistant_route_notice`（L3 額度用完的說明）。提供 `/status`。只收文字。409（token 被別的程式輪詢）會記錄並 30 秒後重試。httpx log 壓到 WARNING，避免 URL 裡的 token 寫進 log；不記錄訊息內容。 |
| `scripts/launch_telegram.py` | 用與閘道相同的 `load_host_env` 載入 `.env.local`／主機設定後啟動。 |
| `config/remote/siro-telegram.service` | systemd user unit 範本（`__SIRO_ROOT__`＝`SIRO_LAPTOP_ROOT`，預設 `~/siro`）。 |
| `config/remote/sshd-siro.conf` | sshd drop-in：只允許公鑰登入，禁止 root 與密碼登入。 |
| `scripts/setup-remote-access` | 預設只印指令；加 `--apply` 才執行：`tailscale serve --bg --https=443`（不開 Funnel）、安裝 sshd drop-in＋`sshd -t`、ufw 只放行 tailscale0 的 22 埠、安裝並啟用 Telegram 服務。 |
| `tests/integration/test_l6_remote_access.py` | 15 項：本機行為不變、未設定時遠端 403、偽造 loopback Origin 透過代理拿不到 token、未登入頁面 303／API 401／WS 1008、登入後頁面＋session＋WS 都能用、登出、Origin 檢查、鎖定、過期、設定驗證、遠端判定。 |
| `tests/integration/test_l6_telegram_bridge.py` | 6 項：主人訊息進 Core 並回覆、陌生人／群組／冒用 sender 被拒且不進 Core、非文字與 `/status`、4096 字分段、設定驗證；另有一項真 uvicorn 閘道的 HTTP＋WS 來回測試。 |

## 驗證（2026-12-08，本機 Ubuntu，mock／真 loopback gateway，非真 Telegram／Tailscale）

- `pytest tests/integration/test_l6_remote_access.py tests/integration/test_l6_telegram_bridge.py`：**21 passed**
- 全套 `pytest`：**3832 passed / 14 failed / 10 skipped**（425.7s）。14 個失敗在 L6 前的 `main`（`901b2ba`）暫時工作區重跑，同樣 14 個失敗（`test_companion_launcher` 2、`test_computer_use_chat_hook` 1、`test_frontend_speech_*` 8、`test_tool_catalog` 3），屬既有問題，非 L6 引入。
- `ruff check src`、`mypy src`（255 檔）：通過。`bash -n scripts/setup-remote-access` 通過；`--dry-run` 輸出已檢視。
- `scripts/launch_telegram.py` 沒有 token 時明確報錯並停止。

## 你要做的（真機驗收）

1. 在 `.env.local`（不進 Git）填入：
   `SIRO_TELEGRAM_BOT_TOKEN`、`SIRO_TELEGRAM_ALLOWED_CHAT_IDS`（你的數字 id）、
   `SIRO_REMOTE_ORIGINS=https://<機器名>.<tailnet>.ts.net`、`SIRO_REMOTE_PASSWORD`（至少 12 字）。
2. 先確認 @SiroTheBot 目前沒有別的程式在輪詢（計劃書風險表）。
3. `scripts/setup-remote-access` 看過指令，再用 `--apply` 執行；在 Tailscale 管理頁設存取規則，只允許你的裝置。
4. 依上面三條驗收實測，結果記到本文件。

## 限制與已知風險

- `tailscale serve` 會不會帶 `X-Forwarded-For`，是依 Tailscale 文件與原始碼判斷，**沒有在真機驗證**；不過 Host 是 `*.ts.net` 也會判成遠端，兩者是雙重保險。真機請確認：沒登入打開網址時，會被導到 `/remote/login`。
- 本機程序原本就可以拿 session token（既有的 loopback 信任），這點不變。
- 登入 session 只存在記憶體，閘道重啟後要重新登入。
- Telegram 只收文字（計劃書待決：要不要支援語音）。回覆也會照常在筆電上出聲／顯示，因為走的是同一條 Core 路徑。
- 一次只處理一則 Telegram 訊息（序列化），回覆逾時是 180 秒。
- ufw 規則只有在 ufw 已啟用時才生效；改 sshd 時請保留一個已登入的工作階段。

## 回滾

`git revert` 這個 commit，或拿掉 `.env.local` 裡的 `SIRO_REMOTE_*`（遠端請求會變成一律 403），再停用 `siro-telegram.service`。
本機使用不受影響。
