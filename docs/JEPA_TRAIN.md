# Hand-built C++ JEPA trainer

Offline trainer for Siro's world model. The core is our own C++ code: tensors,
forward/backward passes, AdamW, EMA target encoder, and VICReg anti-collapse.
LibTorch and PyTorch are not dependencies.

Meta V-JEPA weights are optional and only a comparison baseline. If used, they
go through `scripts/export_vjepa.py` as a one-off check, never as a training
requirement.

## What is trained

- Tiny conv encoder for low-res frames.
- Small encoders for ESP32 sensors (lux, ultrasonic range, CSI summaries, radar)
  and discrete events.
- Action encoder for Siro body motion (clip, expression, gaze, pose features).
- Action-conditioned predictor.
- EMA target encoder. The online encoder predicts the target latent.
- VICReg variance/covariance regularizer against collapse.
- Value head that scores `(state, candidate motion)` in shadow mode only.
- Decision head: latent + surprise + utterance features → expected value of
  `local` vs `claude`. Trained first by imitating the current router, then by
  outcome-weighted updates. Exported as `decision.sjep`.

Total size is a few million parameters, well under 15M, and far below 1–2GB
VRAM on an RTX 3050.

## Build

Ubuntu:

```bash
sudo apt-get install --yes g++ cmake pkg-config libjpeg-dev
scripts/build-jepa
```

Windows (MSVC):

```bat
cmake -S native/siro-jepa -B native/siro-jepa/build
cmake --build native/siro-jepa/build --config Release
native\siro-jepa\build\Release\siro-jepa-test.exe
```

CPU GEMM is hand-written, with AVX2 when the compiler enables it. CUDA + cuBLAS
is optional: `-DSIRO_JEPA_CUDA=ON`. CI builds the CPU path only.

`scripts/build-jepa` also runs finite-difference gradient checks for Linear and
Conv2d.

## Dataset

```bash
uv run python scripts/export_jepa.py \
  --src "${SIRO_DATA_DIR:-.siro-data}/eventd" \
  --dest /tmp/siro-jepa-dataset
scripts/train-jepa train --dataset /tmp/siro-jepa-dataset --out /tmp/siro-jepa-out --epochs 8
```

Synthetic smoke set:

```bash
scripts/train-jepa synth --out /tmp/siro-jepa-synth --steps 64
scripts/train-jepa train --dataset /tmp/siro-jepa-synth --out /tmp/siro-jepa-out
```

## Evaluation

`metrics.json` reports copy-last-state, linear predictor, randomly initialized
predictor, trained predictor, surprise z-scores, CPU step latency, and parameter
counts. Rare lights-off, approach, and visual-jump transitions are held out of
training. Surprise is a median/MAD z-score and should rise on those events.

Laptop inference uses the exported `predictor.sjep` on CPU. The acceptance
budget is under 5 ms per predictor step.

## ESP32 telemetry flags

Existing firmware still publishes BH1750 `illuminance` on
`siro/devices/<id>/state` every 10 s. Rich training telemetry stays off until
`secrets.h` sets `SIRO_RICH_TELEMETRY`, and optionally `SIRO_HAS_ULTRASONIC`,
`SIRO_HAS_LD2450`, and `SIRO_HAS_CSI`.

The laptop live relay uses a flatter object:
`{src, fw, lux, distance_cm, csi_ready, csi_motion, csi_score, rssi, btn,
temp_c, humidity}`. The event log stores that object, and the sensor encoder
reads `distance_cm` as range, `csi_score` as CSI energy, and `csi_motion` as
motion.

## Body motion

`rust/siro-os` logs `body.clip.v1`, `body.expression.v1`, `body.gaze.v1`, and
`body.pose.v1`. The Python body adapter logs the same action family.

## Papers used

- Bardes, Ponce, LeCun, VICReg, arXiv:2105.04906.
- Balestriero & LeCun, LeJEPA / SIGReg, arXiv:2511.08544, as the anti-collapse reference.
- Assran et al., V-JEPA 2, only as an optional comparison encoder.
- Kim et al., WiFi-JEPA, arXiv:2607.11064, for CSI as a latent modality.
