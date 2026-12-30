# JEPA-LIBTORCH — C++ offline trainer

- Task: C++/LibTorch JEPA trainer on the eventd export dataset. Stacked on `cursor/jepa-eventd-camera-0774`.
- Owner/session: Cursor cloud agent `cursor/jepa-libtorch-trainer-0774`
- Time: 2026-12-30 UTC
- Status: PARTIAL — trainer, logging, and synthetic eval landed; ESP32 extra sensors and real camera training NOT VERIFIED on hardware.
- Base: first PR branch `cursor/jepa-eventd-camera-0774` @ `42cc1e843702aec48c2badb5ec404e5377da80d1`
- Branch: `cursor/jepa-libtorch-trainer-0774`
- Remote: open PRs include #22 (eventd/camera). No competing trainer claim.
- Owner additions in this branch: ESP32 lux / ultrasonic / CSI / radar as one sensor modality; Siro body motion as action tokens; value head scores candidate motions in shadow mode.

## Owned paths

- `native/siro-jepa/**`
- `scripts/build-jepa`, `scripts/fetch-libtorch`, `scripts/export_vjepa.py`, `scripts/train-jepa`
- `scripts/export_jepa.py`
- `docs/JEPA_TRAIN.md`, `docs/EVENTD.md`, this file
- CI/check wiring: `scripts/check`, `.github/workflows/check.yml`
- ESP32 ingest: `firmware/esp32/**`, `src/siro/services/devices/mqtt_subscriber.py`, `src/siro/services/devices/http_sensor.py`
- Body-motion logging: `src/siro/adapters/body/web.py`, `src/siro/eventlog/**`, `rust/siro-os/src/{eventlog,vrma,vrm,main}.rs`
- World observation values: `src/siro/core/world.py`
- Tests for the above
- Shared docs: `docs/STATUS.md`, `docs/DECISIONS.md`, `README.md`, `docs/SECURITY_PRIVACY.md`

## Avoided

- PR #21 files: `gateway.py`, `integrated.py`, `gestures.py` (body logging stays in the adapter)
- Merging or deploying

## Acceptance

- LibTorch C++ trainer, frozen frame encoder via TorchScript, sensor encoder, 5–15M predictor, SIGReg, value head
- ESP32 lux, ultrasonic range, CSI summaries, radar targets logged and encoded
- Body motion (VRMA clip, expression, gaze, pose summary) encoded as action tokens
- Baselines + surprise z-score on lights-off, approach, and injected visual anomaly
- Value head scores candidate motions in shadow mode only
- CPU export, tests, CI CPU build, desktop docs
- Second PR stacked on the first branch
