# P1-RELIABILITY-CONCURRENCY-20261230

- Task: Investigate, verify, and fix five reliability issues (foreground/session concurrency, shared Claude budget, event-loop blocking/scheduler drift, shutdown/gesture threading, ESP32 HTTP relay timeout). Also search X for SIRO-related posts.
- Owner: Cursor cloud agent
- Time: 2026-12-30 UTC
- Status: PARTIAL (P1 fixes plus Antigravity review fixes; CI pending on the new commit)
- Follow-up: verify and fix the 13 Antigravity findings on the combined #18/#19/#21 stack.
- Base SHA: `1b52b0292da187516ae56c0692485bad4988b3b6`
- Branch: `cursor/p1-reliability-concurrency-7a4e`
- Worktree: `/agent/repos/SiroV2`
- Stacked on: `cursor/p0-resource-reliability-26bc` (PR #19). Do not modify or push PR #18 / PR #19 branches.

## Owned paths

- `src/siro/services/presentation/integrated.py`, `src/siro/services/presentation/gateway.py`
- Review follow-up: `rust/siro-os/src/gpu.rs`, `scripts/start-siro-os`, `scripts/check`, `src/siro/services/audio/gsv_tts.py`, `src/siro/adapters/models/claude_cli.py`, `src/siro/brain/tasks_db.py`, `src/siro/companion/runtime.py`, `src/siro/agenda/core.py`, `src/siro/services/audio/local_stt.py`, `src/siro/services/audio/idle.py`, `rust/siro-companion/src/heartbeat_guard.rs`, `rust/siro-companion/src/py_bindings.rs`
- `src/siro/adapters/models/router.py`
- `src/siro/brain/runner.py`, `src/siro/brain/think.py`, `src/siro/brain/service.py`, `src/siro/brain/chat.py`, `src/siro/brain/heartbeat.py` (budget wiring only if needed)
- `src/siro/services/tools/claude.py`
- `src/siro/presence/gestures.py`
- `scripts/esp32_http_receiver.py` (only if the relay itself must change)
- Related unit/integration tests and this handoff; `docs/STATUS.md` summary

## Excluded

- Computer-use / desktop-control: `computer-control.js`, `computer-perception.js`, `siro-hands`, `src/siro/services/computer_use/`, `desktop-win/computer-*`
- Enabling Telegram notifications or cron jobs by default
- Security settings and default model choices
- GSV idle unloading
- Merge / deploy
- PR #18, PR #19, and their branches

## Acceptance

1. Foreground state always resets; concurrent same-session requests leave exactly one valid run; cleanup survives mid-failure.
2. All Claude call paths share one budget and cooldown state.
3. Health endpoint stays responsive during slow notifications; a minute crossed during a long loop delay still fires once.
4. Clean shutdown with no leftover tasks/subprocesses and no 10s hang during warmup; gesture_action reaches the hub; no double threads.
5. ESP32 relay gets a fast 200 and reactions run asynchronously without duplicates.

## Remote claims

Open PRs: #18, #19 (this stack), stale #13–#16. PR #15 is prior art for shared Claude budget against an older base and is not merged. GitHub Issues: none besides those PRs.

## Verification

Verified hypotheses against `1b52b02`:
1. `_active_sessions.add` happened before the later `try/finally`; same-session `respond` calls were not serialized; `_finish_candidate` marked `_terminated` before cleanup that can raise.
2. Claude-only non-reason routing skipped `try_reserve`; rate limits were not recorded after partial output or on the last provider; brain runner / ThinkRunner / heartbeat / `claude.ask` did not share `ClaudeBudget`.
3. `notify_owner_telegram` ran synchronously on the event loop; TaskStore SQLite ran on the loop; `_scheduler_loop` used a fixed `sleep(60)`.
4. Lifespan closed TTS before cancelling warmup; `stop_controller` cancelled recap tasks without awaiting them and did not cancel `sensor_tick_task`; gesture broadcast used `asyncio.get_event_loop()` from a camera thread; `GestureController.stop` cleared `_thread` after join timeout.
5. ESP32 HTTP handler awaited `react_to_sensor` (including speech) while the relay timeout is 0.6s.

Commands and results (this environment):
- `cargo fmt --all -- --check` pass
- `cargo test --workspace --locked` pass (7 + 24)
- `cargo clippy --workspace --all-targets --locked -- -D warnings` pass
- `uv run ruff format --check .` 901 files already formatted
- `uv run ruff check .` pass
- `uv run mypy` pass (285 files)
- Targeted pytest (`test_p1_reliability_concurrency.py` plus router/brain/gesture/ESP32/companion) pass
- Full `uv run pytest`: 4001 passed, 65 failed, 128 skipped. Failures match this Ubuntu image: skill sandbox/`review_id`, missing `target/debug/siro-runtime` for some gates, pre-existing `test_profile_api.py`, and previously reported computer-use catalog mismatches. None of the new tests failed.
- GitHub CI on `85d2261`: `python` failed `test_profile_api.py` (also fails on base PR #19) and `test_computer_use_router.py::test_recent_dialogue_makes_a_bare_follow_up_relevant`. The second failure was caused by `claude.ask` charging a process budget whenever CI set `SIRO_DATA_DIR`, exhausting the default 10-call window. `claude.ask` now charges only the budget installed by the gateway. Reproduced and fixed locally with `SIRO_DATA_DIR` set.

## Antigravity review follow-up

All 13 findings were checked against `f1e58ad` and were real. Fixes and `tests/unit/test_agy_review_fixes.py` are on this branch.

Local verification after the review fixes:
- `cargo test --manifest-path rust/siro-os/Cargo.toml --locked gpu` 7 passed
- `cargo test --manifest-path rust/siro-companion/Cargo.toml --locked` 17 passed
- `cargo clippy --workspace --all-targets --locked -- -D warnings` pass
- `uv run ruff format --check .` 902 files already formatted
- `uv run ruff check .` pass
- `uv run mypy` pass
- Targeted review tests pass
- Full `uv run pytest`: 4011 passed, 67 failed, 128 skipped. Failures match this Ubuntu image (skill sandbox, missing runtime binary, computer-use catalog, pre-existing `test_profile_api`). None of the new tests failed.
- `siro-os` full `cargo test` still fails `vrma` because untracked `.vrma` assets are absent. `siro-os` clippy `-D warnings` still fails on the same pre-existing lints recorded in the P0 handoff.

## X search

Full-archive post search is blocked (`developer.billing.write` missing). Authenticated account `@YouyTxT` posted about a desktop pet linked to ESP32. No `@pigon2233` X user. News search for SIRO returned unrelated Siri/Sierra items.
