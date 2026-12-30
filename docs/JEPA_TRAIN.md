# C++ JEPA trainer

Offline trainer for Siro's world model. Python is used only to export a frozen
frame encoder. Training, evaluation, and laptop CPU inference run in
`native/siro-jepa` with LibTorch.

The first data PR (`siro-eventd`) writes the append-only log. This trainer reads
the exported dataset: JPEG frames, ESP32 telemetry, dialogue events, and Siro's
own body-motion actions.

## What is trained

- Frozen frame encoder: V-JEPA 2 / 2.1 ViT-B when `scripts/export_vjepa.py` can
  load the checkpoint; otherwise a tiny stand-in CNN.
- Hand-written sensor encoder for the ESP32 modality: BH1750 lux, HC-SR04 range
  in cm, Wi-Fi CSI summaries (amplitude mean/variance, motion energy, 8 bins),
  HLK-LD2450 radar X/Y/speed.
- Action encoder for Siro's body: VRMA clip name, start/end/interrupted,
  expression, gaze, and a 4 Hz pose summary.
- Action-conditioned predictor, about 8M parameters, latent size 256.
- SIGReg anti-collapse loss (LeJEPA / LeWorldModel).
- Value head that scores `(state, candidate motion)`. After training it writes
  `shadow_values.jsonl` and does not execute motions.

## Build

Ubuntu:

```bash
sudo apt-get install --yes g++ cmake pkg-config libjpeg-dev libstdc++-12-dev unzip
scripts/build-jepa
```

Windows (MSVC, from a Developer prompt):

```bat
scripts\fetch-libtorch
cmake -S native/siro-jepa -B native/siro-jepa/build -DCMAKE_PREFIX_PATH=%USERPROFILE%\.cache\siro-libtorch\libtorch
cmake --build native/siro-jepa/build --config Release
```

`scripts/fetch-libtorch` downloads the CPU LibTorch 2.5.1 cxx11 ABI build. CUDA
is used automatically when `torch::cuda::is_available()` is true. The desktop
target is an RTX 3050 8GB; this model is sized to fit in 1–2GB VRAM.

## Dataset

```bash
uv run python scripts/export_jepa.py \
  --src "${SIRO_DATA_DIR:-.siro-data}/eventd" \
  --dest /tmp/siro-jepa-dataset
uv run python scripts/export_vjepa.py --out /tmp/vjepa_encoder.pt --image-size 32
scripts/train-jepa train --dataset /tmp/siro-jepa-dataset --out /tmp/siro-jepa-out \
  --encoder /tmp/vjepa_encoder.pt --epochs 8
```

Synthetic smoke set:

```bash
scripts/train-jepa synth --out /tmp/siro-jepa-synth --steps 64
scripts/train-jepa train --dataset /tmp/siro-jepa-synth --out /tmp/siro-jepa-out
```

## Evaluation

`metrics.json` reports copy-last-state, linear predictor, randomly initialized
predictor, trained predictor, surprise z-scores, CPU step latency, and predictor
parameter count. Surprise should rise when:

- lights switch off (lux drop)
- someone approaches (ultrasonic range / radar)
- a visual anomaly is injected

Laptop runtime loads `predictor.pt` on CPU with one thread. Batch-1 matmuls are
faster without extra thread handoff. The acceptance budget is under 5 ms per
step.

## ESP32 telemetry flags

Existing firmware still publishes BH1750 `illuminance` on
`siro/devices/<id>/state` every 10 s. Rich training telemetry is off until
`secrets.h` sets:

| Flag | Default | Rate / notes |
|---|---|---|
| `SIRO_RICH_TELEMETRY` | 0 | `.../telemetry` at 2 Hz, lux sampled at 2 Hz |
| `SIRO_HAS_ULTRASONIC` | 0 | HC-SR04, 5 Hz, TRIG/ECHO pins |
| `SIRO_HAS_LD2450` | 0 | UART 256000, 10 Hz 30-byte frames |
| `SIRO_HAS_CSI` | 0 | ESP-IDF CSI callback, summarised on device |

The MQTT subscriber logs `sensor.esp32.telemetry.v1` with the same clocks as
camera frames.

## Body motion

`rust/siro-os` logs `body.clip.v1`, `body.expression.v1`, `body.gaze.v1`, and
`body.pose.v1`. The Python body adapter logs the same action family. Logging
never blocks the renderer or Core.

## Papers used

- Balestriero & LeCun, LeJEPA, arXiv:2511.08544 (SIGReg).
- Maes, Le Lidec, Scieur, LeCun, Balestriero, LeWorldModel, arXiv:2603.19312.
- Assran et al., V-JEPA 2, for frozen video encoders and action-conditioned prediction.
- Kim et al., WiFi-JEPA, arXiv:2607.11064, for CSI as a latent modality rather than pixel/CSI reconstruction.
