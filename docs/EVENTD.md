# Native event log and always-on camera

Siro keeps a single append-only training log in a small C++ daemon, `siro-eventd`.
Python never writes the log itself. Callers enqueue JSON lines on a local Unix
socket. If the queue is full or the daemon is down, the event is dropped and a
counter increases. Logging must not block or crash the companion.

The same daemon owns the camera. Capture is V4L2 + CPU JPEG only. The discrete
GPU is left for GPT-SoVITS.

## Schema

Each JSONL record has:

| Field | Meaning |
|---|---|
| `schema_version` | `1` |
| `seq` | daemon monotonic sequence |
| `event_id` | unique id |
| `type` | event type, including future `core.state_tick.v1`, `intent.packet.v1`, `autobiographical.event.v1` |
| `source` | producer name |
| `session_id` | session or daemon session |
| `intent_id` | optional; `null` until IntentPacket exists |
| `mono_ns` | `CLOCK_MONOTONIC` nanoseconds |
| `wall_time` | UTC timestamp |
| `payload` | object |

Frames are JPEGs under `frames/`. Each stored frame also emits `camera.frame.v1`
with the relative path and the same clocks, so export can align vision with the
rest of the log.

ESP32 MQTT `state` is logged with parsed properties, including BH1750 lux.
Optional `telemetry` messages add ultrasonic range, CSI summaries, and LD2450
radar targets as `sensor.esp32.telemetry.v1`. The laptop ESP32 relay posts
loopback JSON to `/v1/devices/esp32/events`. Besides the legacy
`{device, event, lux}` contract, the event log accepts the live firmware object
`{src, fw, lux, distance_cm, csi_ready, csi_motion, csi_score, rssi, btn,
temp_c, humidity}` as the same telemetry event. Body motion from `siro-os` and
the Python body adapter is logged as `body.clip.v1`, `body.expression.v1`,
`body.gaze.v1`, and `body.pose.v1`.

Routing decisions are logged as `route.decision.v1` with the utterance,
chosen handler, latency, and quota cost. Outcomes and the owner's next
follow-up (`correction`, `repeat`, `thanks`, `silence`) are
`route.outcome.v1` and `route.followup.v1`. `SIRO_ROUTE_SHADOW=1` logs
what the decision head would choose without changing the live route.

## Build on Ubuntu

```bash
sudo apt-get install --yes g++ make pkg-config libjpeg-dev
scripts/build-eventd
```

`scripts/check` builds and runs the native tests.

## Run on the laptop

The companion launcher starts the daemon when `native/siro-eventd/build/siro-eventd`
exists. Defaults on `config/hosts/laptop.env`:

- `SIRO_EVENTLOG=1`
- `SIRO_EVENTD_AUTOSTART=1`
- `SIRO_EVENTD_CAMERA=1` (always-on)
- `SIRO_EVENTD_CAMERA_FPS=1`
- `SIRO_EVENTD_CAMERA_WIDTH=320`

Turn the camera off with `SIRO_EVENTD_CAMERA=0`. Turn logging off with
`SIRO_EVENTLOG=0`. Manual start:

```bash
scripts/siro-eventd
```

Data directory: `$SIRO_DATA_DIR/eventd` (default `.siro-data/eventd`).

If the camera disappears, the daemon closes the device and retries. Presence and
gestures read `frames/latest.jpg` while the daemon holds `/dev/video*`.

## Disk

```bash
du -sh "${SIRO_DATA_DIR:-.siro-data}/eventd"
```

Rotation: a new JSONL file after `SIRO_EVENTD_MAX_FILE_BYTES` (default 32 MiB).
Oldest event and frame files are deleted when the tree exceeds
`SIRO_EVENTD_MAX_BYTES` (default 40 GiB).

## Export a training set

```bash
uv run python scripts/export_jepa.py \
  --src "${SIRO_DATA_DIR:-.siro-data}/eventd" \
  --dest /tmp/siro-jepa-dataset
```

This writes `events.jsonl`, `frames.jsonl`, and `manifest.json`. Frame paths stay
relative to the eventd directory so a later V-JEPA encoder can load the JPEGs.

## Training notes

Default capture is 1 fps at 320 px so the laptop disk and CPU stay cheap.
V-JEPA 2-AC trains on 16-frame clips at 4 fps; raise `SIRO_EVENTD_CAMERA_FPS=4`
when collecting a denser set. Frames keep `mono_ns` / `wall_time` so a later
predictor can align vision with dialogue, sensors, and actions. This daemon
does not train a model.

## Kill switches

| Variable | Effect |
|---|---|
| `SIRO_EVENTLOG=0` | Python stops enqueueing |
| `SIRO_EVENTD_CAMERA=0` | daemon runs without capture |
| `SIRO_EVENTD_AUTOSTART=0` | launcher does not spawn the daemon |
