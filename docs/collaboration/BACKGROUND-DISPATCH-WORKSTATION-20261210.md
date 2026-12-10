# 主腦派工＋kiosk 背景工作站（D87）交接 — 2026-12-10

狀態：LOCAL_ONLY／NOT PUSHED。分支 `feat/background-dispatch-workstation-20261210`（自 `fix/context-overflow-trim-20261210` 的 `87e2a2d` 分出）。

## 問題
- 主人回報主腦「被叫去被佔用不給我回覆」。activities：06:40 一輪跑 9 分鐘；06:49 新訊息讓它 `cancelled/superseded`，新一輪又開始做。
- 主腦是單一 `claude -p` stream-json 程序＋鎖；前景 subagent 仍佔住該輪；背景任務被 `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` 關閉。

## 改動
- `src/siro/adapters/models/claude_resident.py`：`RESIDENT_PROMPT` 新增派工規則（`resident_prompt()` 依 `SIRO_GATEWAY_PORT` 填網址）；
  `post_background_note()`／`<background_results>`；`assistant`／`user` 事件交給 telemetry；回合開始／結束記主腦狀態。
- `src/siro/brain/service.py`：`brain.task` 排隊（`MAX_QUEUE=3`）；完成後 `_tell_resident`；`GET /v1/brain/workstation`。
- `src/siro/brain/runner.py`：stream-json＋`--verbose`，逐行讀並記 telemetry，`_result_line` 取最後的 result 事件；記背景狀態（去掉時間／「主人透過 SIRO 交辦」前綴）。
- `src/siro/brain/telemetry.py`（新）：`Telemetry`（環形 200 筆、遮罩、不拋錯）與 `ProcessSampler`（psutil，1 秒快取，同 uid 的 `claude -p` 及其子程序）。
- `src/siro/services/presentation/static/workstation.{js,css}`（新）＋`gateway.py` 只在 `/kiosk` 注入。

## 驗證
- `tests/unit/test_workstation_telemetry.py` 7 項、`tests/integration/test_kiosk_mode.py` 新增 1 項；brain／resident／heartbeat／chat 相關 54 passed。
- 全套 3901 passed、14 failed（frontend speech queue／cancel、tool_catalog、companion_launcher、computer_use_chat_hook，與先前既有失敗相同）。
- ruff check／format、mypy 通過；`node --check` 通過；無頭 Chrome 假資料截圖確認版面（無頭截圖不推進 CSS 動畫，關動畫後顯示正確）。

## 未驗證／注意
- 未部署；未在實機 kiosk 看過；主腦是否會照規則派工要實際對話確認。
- 部署前先確認 SIRO 是否又在 live release 內 commit（上次需 bundle 合併）。
- 背景大腦權限沿用 `SIRO_BRAIN_SKIP_PERMISSIONS`（laptop=1）。
