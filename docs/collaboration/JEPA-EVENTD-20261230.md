# JEPA-EVENTD — unified event log and always-on camera

- Task: collect JEPA training data — append-only event log of Siro events, plus continuous low-rate camera frames. Owner asked for C/C++.
- Owner/session: Cursor cloud agent `cursor/jepa-eventd-camera-0774`
- Time: 2026-12-30 UTC
- Status: PARTIAL — implementation landed on the feature branch; laptop camera hardware and GitHub CI still to confirm
- Measurements (this VM, synth camera, 1 fps, 12 s): daemon CPU 0.17% of one core, RSS ≈ 4.6 MiB, JPEG ≈ 4.8 KiB/frame. Estimated disk ≈ 0.42 GB/day frames + ≈ 0.03 GB/day frame events. Laptop real camera NOT VERIFIED.
- X `search_posts_all` was unavailable (billing scope). Practitioner signal came from X news search plus LeCun public posts cited via secondary sources.
- Base SHA: `6eb095676fb7acb5ead8528699eb81aecb90dda3` (`origin/main`)
- Branch: `cursor/jepa-eventd-camera-0774`
- Worktree: `/agent/repos/SiroV2`
- Remote claim: GitHub Issues/PRs inspected. Open PRs #13–#16, #18, #19, #21. No competing event-log/camera claim. Local `docs/collaboration/CLAIMS.md` showed no active owner.

## Owned paths

- `native/siro-eventd/**`
- `src/siro/eventlog/**`
- `scripts/build-eventd`, `scripts/siro-eventd`, `scripts/export_jepa.py`
- `tests/conftest.py`, `tests/unit/test_eventlog_*.py`, `tests/unit/test_eventd_*.py`, `tests/integration/test_eventd_*.py`
- `docs/EVENTD.md`, this collaboration file
- Low-conflict hooks in existing producers listed in `docs/EVENTD.md`
- Shared docs for this task: `docs/STATUS.md`, `docs/DECISIONS.md`, `docs/SECURITY_PRIVACY.md`, `.env.example`, `.gitignore`, `scripts/check`, `.github/workflows/check.yml`, `README.md`, `scripts/start`, `scripts/launch_companion.py`, `config/hosts/laptop.env`

## Avoided / low-conflict with open PRs

Keep independent of #18, #19, #21. Do not edit:

- PR #18: `src/siro/agenda/core.py`, `initiative.py`, `brain/service.py`, `brain/tasks_db.py`, `companion/runtime.py`, `self_upgrade/promote.py`, `gsv_tts.py`, `melo_tts.py`, `integrated.py`, telegram, `tools/siro-deploy`
- PR #19: `sqlite.py`, `launch_companion.py` is +1 line — this task only adds allowlist keys if needed; prefer reading env already in process
- PR #21: `gateway.py`, `integrated.py`, `brain/service.py`, `brain/chat.py`, `brain/runner.py`, `gestures.py` (+2/-1), `claude.py`, `router.py`

Camera sharing: `presence/detector.py` is free. `gestures.py` is touched by #21; this task will read shared frames from a helper in `detector.py` so gesture loop changes stay small, or skip gesture file if conflict risk is high and document the exclusive V4L2 constraint.

## Acceptance

- Native C/C++ daemon writes append-only JSONL with schema that can later hold `core_state_ticks`, `intent_log`, `autobiographical_events` without a format change
- Camera always-on by default, CPU/V4L2 only, kill switch, recover on unplug
- Python enqueue never blocks or crashes Siro; drop counter; daemon-absent safe
- Existing event sources wired
- Export tool, rotation, tests, CI build, laptop docs
- PR against `main`

## Out of scope

- Training the JEPA predictor
- Deploying to the laptop
- Merging PRs #18/#19/#21
