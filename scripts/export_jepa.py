#!/usr/bin/env python3
"""Export siro-eventd JSONL logs and JPEG frames into a training-ready dataset."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path


def _iter_events(events_dir: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for path in sorted(events_dir.glob("*.jsonl")):
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    rows.sort(key=lambda row: (int(row.get("mono_ns") or 0), int(row.get("seq") or 0)))
    return rows


def export_dataset(src: Path, dest: Path) -> dict[str, int]:
    dest.mkdir(parents=True, exist_ok=True)
    events = _iter_events(src / "events")
    frames: list[dict[str, object]] = []
    jsonl = dest / "events.jsonl"
    with jsonl.open("w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            if event.get("type") == "camera.frame.v1":
                payload = event.get("payload")
                if isinstance(payload, dict):
                    rel = payload.get("path")
                    if isinstance(rel, str):
                        src_frame = src / rel
                        dest_rel = f"frames/{Path(rel).name}"
                        if src_frame.is_file():
                            (dest / "frames").mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src_frame, dest / dest_rel)
                        frames.append(
                            {
                                "seq": event.get("seq"),
                                "mono_ns": event.get("mono_ns"),
                                "wall_time": event.get("wall_time"),
                                "session_id": event.get("session_id"),
                                "path": dest_rel,
                                "width": payload.get("width"),
                                "height": payload.get("height"),
                            }
                        )
    (dest / "frames.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in frames),
        encoding="utf-8",
    )
    manifest = {
        "schema_version": 1,
        "source": str(src),
        "events": len(events),
        "frames": len(frames),
        "event_types": sorted({str(row.get("type")) for row in events}),
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {"events": len(events), "frames": len(frames)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, required=True, help="eventd data directory")
    parser.add_argument("--dest", type=Path, required=True, help="output dataset directory")
    args = parser.parse_args()
    counts = export_dataset(args.src, args.dest)
    print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
