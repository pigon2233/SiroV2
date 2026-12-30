# P0-RESOURCE-RELIABILITY-20261230

- Task: Investigate, verify, and fix four resource-pressure / reliability issues (siro-os iGPU preference, Ollama `SIRO_OLLAMA_GPU_LAYERS=0` coverage, opt-in GSV RAM trim + LocalWhisper idle retirement, SQLite cancelled transaction lock).
- Owner: Cursor cloud agent
- Time: 2026-12-30 UTC
- Status: PARTIAL (implementation and targeted tests complete; live dual-GPU / GSV RSS / Ollama VRAM not measured)
- Base SHA: `236fb6c6f4739a725e95c2734d80211fa7de5672`
- Branch: `cursor/p0-resource-reliability-26bc`
- Worktree: `/agent/repos/SiroV2`
- Stacked on: `cursor/p0-reliability-ci-f2d9` (PR #18). Do not modify or push that branch.

## Owned paths

- `rust/siro-os/src/main.rs`, `rust/siro-os/src/gpu.rs` (new)
- `scripts/start-siro-os`
- `src/siro/adapters/models/ollama_options.py`
- `src/siro/adapters/models/ollama_embeddings.py` (only if needed for GPU_LAYERS=0 forwarding)
- `src/siro/services/audio/gsv_tts.py`, `scripts/gsv_tts_worker.py`
- `src/siro/services/audio/local_stt.py`
- `src/siro/persistence/sqlite.py`
- `scripts/launch_companion.py` (whitelist opt-in GSV RAM trim only)
- Related unit/integration tests and this handoff; `docs/STATUS.md` summary

## Excluded

- Computer-use / desktop-control: `computer-control.js`, `computer-perception.js`, `siro-hands`, `src/siro/services/computer_use/`, `desktop-win/computer-*`
- GSV TTS idle unloading
- Enabling Telegram notifications or cron jobs
- Security settings and default model choices
- Merge / deploy
- PR #18 and branch `cursor/p0-reliability-ci-f2d9`

## Acceptance

1. `siro-os-shell` prefers the integrated GPU when available, with fallback and `SIRO_SHELL_GPU` / `WGPU_POWER_PREF` overrides, and logs the selected adapter/preference.
2. `SIRO_OLLAMA_GPU_LAYERS=0` applies to chat, embedding, relevance, and tool-decision Ollama calls.
3. Opt-in GSV `MALLOC_ARENA_MAX` + `malloc_trim(0)` after load/synthesis; `LocalWhisper.transcribe` always touches idle after a worker call.
4. Cancelled `SQLiteStore.run_transaction` waits for the background worker before releasing `_writer_lock`.

## Remote claims

Open PRs: #18 (this stack base), stale #13–#16 against older bases. GitHub Issues: none besides those PRs. CLAIMS.md: none active.

## Verification

Verified hypotheses against `236fb6c`:
1. `scripts/start-siro-os` sets `WLR_DRM_DEVICES` for Sway, but `rust/siro-os/src/main.rs` used default egui-wgpu 0.31 `PowerPreference::HighPerformance`.
2. `ollama_options.gpu_layers` applied `SIRO_OLLAMA_GPU_LAYERS` only when the model equalled `SIRO_OLLAMA_MODEL`, so embedding / relevance / tool-decision callers omitted `num_gpu=0`.
3. GSV worker had no opt-in arena trim. `LocalWhisper.transcribe` raised on invalid replies before `_idle.touch()`.
4. `SQLiteStore.run_transaction` awaited `asyncio.to_thread` under `_writer_lock`; cancelling the waiter released the lock while the thread could still commit.

Commands and results (this environment):
- `cargo fmt --all -- --check` pass (runtime workspace)
- `cargo test --workspace --locked` pass (7 + 24)
- `cargo clippy --workspace --all-targets --locked -- -D warnings` pass
- `cargo test --manifest-path rust/siro-os/Cargo.toml --locked gpu` 4 passed
- `cargo test --manifest-path rust/siro-os/Cargo.toml --locked` 29 passed, 5 ignored, 1 failed: `vrma::tests::loads_real_vrma_pack_and_samples_crossfade_and_expressions` because untracked `.vrma` assets are absent (`got 0`). Unrelated to this change.
- `cargo clippy --manifest-path rust/siro-os/Cargo.toml --locked --all-targets -- -D warnings` fails on 6 pre-existing lints in `api.rs` / `ui.rs` / `vrm.rs` / `vrma.rs`; `gpu.rs` and the `main.rs` GPU hook produced no clippy findings
- `uv run ruff format --check .` 899 files already formatted
- `uv run ruff check .` pass
- `uv run mypy` pass (285 files)
- Targeted pytest (ollama options/relevance/tool decision/gpu layers, GSV, LocalWhisper, SQLite store/backup/cancel, companion launcher, prompt cache): 162 passed

NOT VERIFIED: live hybrid iGPU/NVIDIA adapter pick, live Ollama VRAM with `SIRO_OLLAMA_GPU_LAYERS=0`, live GSV RSS after `malloc_trim`.
