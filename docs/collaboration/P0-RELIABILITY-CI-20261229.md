# P0-RELIABILITY-CI-20261229

- Task: Unblock CI and fix four P0 reliability issues (heartbeat guard, GSV TTS lifecycle, brain goal state machine).
- Owner: Cursor cloud agent
- Time: 2026-12-29 UTC
- Status: PARTIAL (implementation complete; full pytest has pre-existing environment failures)
- Base SHA: `6eb095676fb7acb5ead8528699eb81aecb90dda3`
- Branch: `cursor/p0-reliability-ci-f2d9`
- Worktree: `/agent/repos/SiroV2`

## Owned paths

- `tools/siro-deploy/src/lib.rs` (cargo fmt only)
- `src/siro/self_upgrade/promote.py`, `src/siro/services/remote/telegram.py`, `src/siro/services/remote/telegram_files.py` (ruff format only; Telegram remains off by default)
- `tests/integration/test_l6_telegram_bridge.py`, `tests/integration/test_local_followup_gateway.py`, `tests/unit/test_initiative.py`, `tests/unit/test_workstation_telemetry.py` (ruff format only)
- `src/siro/companion/runtime.py`, `src/siro/companion/__init__.py`
- `src/siro/services/presentation/integrated.py`, `src/siro/services/presentation/gateway.py`
- `src/siro/agenda/core.py`, `src/siro/agenda/initiative.py`
- `src/siro/services/audio/gsv_tts.py`, `src/siro/services/audio/melo_tts.py`
- `src/siro/brain/service.py`, `src/siro/brain/tasks_db.py`
- Related unit tests and this handoff; `docs/STATUS.md` summary

## Excluded

- Computer-use / desktop-control: `computer-control.js`, `computer-perception.js`, `siro-hands`, `src/siro/services/computer_use/`, `desktop-win/computer-*`
- Enabling Telegram notifications or cron jobs by default
- Merge / deploy

## Acceptance

1. `cargo fmt --all -- --check` passes; `scripts/check` can proceed past formatting.
2. With `SIRO_COMPANION_HEARTBEAT_GUARD=1`, 50 normal user turns succeed; background quota decrements only on actual background model calls; conversation and agenda share one runtime.
3. GSV worker survives cancelled renders without leaking stale audio; FallbackTTS cools down after primary failure; Git LFS pointer weights are rejected.
4. Goal subtasks run at most once in order under concurrent `drain_queued_tasks`; failure converges parent/child state; delivery errors do not overwrite `done`; scheduled tasks do not consume `pending_question`; `max_attempts` is enforced.

## Remote claims

Open PRs #13–#16 are stale November branches against older bases; none claim these December paths. GitHub Issues: none besides those PRs. CLAIMS.md: none active.

## Verification (2026-12-29)

- `cargo fmt --all -- --check` pass
- `cargo test --workspace --locked` pass (7 + 24)
- `cargo clippy --workspace --all-targets --locked -- -D warnings` pass
- `uv run ruff format --check .` pass (897 files)
- `uv run ruff check .` pass
- `uv run mypy` pass (285 files)
- Targeted pytest (heartbeat, GSV, Melo, brain, companion phase 1, initiative): 73 passed
- Full `uv run pytest`: 4043 passed, 105 failed, 26 skipped. Failures are skill/sandbox tests reporting `unsupported_sandbox` on this Ubuntu 24.04 image (CI uses Ubuntu 26.04 + distro CPython 3.14) plus pre-existing `test_profile_api.py`. None of the new tests failed.
- GitHub CI on `8b34c90`: fmt/lint/mypy passed; pytest 4143 passed, 7 failed. Six companion phase-1 failures match unmodified main when `siro_companion` is not installed. `test_profile_api.py` also fails on unmodified main. Follow-up: `scripts/check` now builds the companion extension and telemetry CLI.
- `scripts/export_schemas --check` pass
- `detect-secrets` / `check_secrets.py` still fails on unmodified main as well (pre-existing reviewed-pin mismatch)

Computer-use files were not modified.
