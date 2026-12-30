# JEPA-HAND — hand-built C++ offline trainer

- Task: hand-built C++ JEPA trainer on the eventd export dataset. Stacked on `cursor/jepa-eventd-camera-0774`.
- Owner/session: Cursor cloud agent `cursor/jepa-libtorch-trainer-0774`
- Time: 2026-12-30 UTC
- Status: PARTIAL — hand-built trainer, logging, grad checks, and synthetic eval landed; ESP32 extra sensors and real camera training NOT VERIFIED on hardware.
- Base: first PR branch `cursor/jepa-eventd-camera-0774` @ `42cc1e843702aec48c2badb5ec404e5377da80d1`
- Branch: `cursor/jepa-libtorch-trainer-0774`
- Owner change: do not use LibTorch/PyTorch as the core. Write our own encoders, predictor, EMA target, VICReg, AdamW, and backward passes.

## Owned paths

- `native/siro-jepa/**`
- `scripts/build-jepa`, `scripts/export_vjepa.py`, `scripts/train-jepa`
- `scripts/export_jepa.py`
- `docs/JEPA_TRAIN.md`, `docs/EVENTD.md`, this file
- CI/check wiring: `scripts/check`, `.github/workflows/check.yml`
- ESP32 ingest: `firmware/esp32/**`, `src/siro/services/devices/mqtt_subscriber.py`
- Body-motion logging: `src/siro/adapters/body/web.py`, `rust/siro-os/src/{eventlog,vrma,vrm,main}.rs`
- Routing logs and shadow consult: `src/siro/eventlog/routing.py`, `src/siro/adapters/models/router.py`, `src/siro/persistence/conversation.py`
- Tests for the above
- Shared docs: `docs/STATUS.md`, `docs/DECISIONS.md`, `README.md`

## Acceptance

- Hand-built C++ JEPA, no LibTorch core
- Finite-difference gradient checks
- ESP32 lux / ultrasonic / CSI / radar encoded
- Body motion encoded as action tokens
- Baselines + surprise z-score
- Value head shadow mode
- Routing decision head, held-out accuracy/calibration, shadow consult flag
- CPU predictor step under 5 ms
- Second PR stacked on the first branch
