# PROACTIVE-INITIATIVE 主動開口（念頭層）

- Task：讓 SIRO 自己決定要不要主動開口。計畫書 [docs/proactive/PLAN.md](../proactive/PLAN.md)，本次只做 P1。
- Owner／session：SIRO 常駐大腦（Claude Sonnet 5.5），2026-12-10，主人要求。
- Base SHA：`87e2a2d`。Branch：`feat/proactive-initiative`。Worktree：`/home/siro/siro/dev-proactive`。
- 允許修改：`src/siro/agenda/`、`src/siro/brain/think.py`、`src/siro/services/presentation/{gateway,integrated}.py`、
  `scripts/launch_companion.py`、`tests/unit/test_initiative.py`、`docs/`。
- 排除：`models/`、設定檔與機密、部署。不 push。

## 行為
- `SIRO_INITIATIVE=1` 才啟用（預設關）；`SIRO_INITIATIVE_MODEL` 預設 haiku。需要 `SIRO_BRAIN` 與 agenda。
- 思考用唯讀的一次性 claude 呼叫（只有 Read／Glob／Grep，不接續也不覆寫主腦 session）。
- 沿用 agenda 的安靜時段、每日上限、冷卻；自己的念頭不要求「偵測到主人在附近」。

## 驗收
見 docs/STATUS.md 同名段落。

## 回退
拿掉 `SIRO_INITIATIVE` 或撤掉這個分支。
