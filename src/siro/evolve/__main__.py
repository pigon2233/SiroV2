"""`python -m siro.evolve friction|gaps|exam` (uses SIRO_DATA_DIR, SIRO_HANDS_BIN, Ollama env)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from siro.evolve import dataset, exam, friction, gaps, genome
from siro.evolve.http import decide_from_env, evolve_tonight, refresh_day
from siro.self_versions.store import DATABASE_NAME, data_dir
from siro.services.hands.agent import JsonChat
from siro.services.hands.client import HandsClient, binary_from_env


async def _forced_evolve(data: Path, decide: JsonChat) -> dict[str, object]:
    """Baseline exam, then one evolve run now (idle and hour gates ignored; snapshots kept)."""
    client = HandsClient(binary_from_env())
    try:
        loader = lambda: genome.load(data)  # noqa: E731
        baseline = await exam.run_exam(client, decide, data, genome_loader=loader)
        outcome = await evolve_tonight(
            client, data, decide, baseline, datetime.now().date().isoformat(), force=True
        )
        return {"baseline": baseline, "evolve": outcome}
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m siro.evolve")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("friction", "gaps"):
        sub.add_parser(name).add_argument("--date", default=datetime.now().date().isoformat())
    sub.add_parser("exam")
    sub.add_parser("evolve")
    sub.add_parser("dataset")
    args = parser.parse_args(argv)
    data = data_dir()

    if args.command == "friction":
        events = friction.write_day(data, data / DATABASE_NAME, args.date)
        by_kind: dict[str, list[str]] = {}
        for event in events:
            by_kind.setdefault(event["kind"], []).append(event["detail"])
        result: object = {
            "date": args.date,
            "counts": dict(Counter(e["kind"] for e in events)),
            "examples": {k: v[:2] for k, v in by_kind.items()},
        }
    elif args.command == "gaps":
        if not (gaps.evolve_dir(data) / f"friction-{args.date}.jsonl").is_file():
            refresh_day(data, args.date)
        result = gaps.write(data, args.date)
    elif args.command == "dataset":
        result = dataset.build(data)
    else:
        decide = decide_from_env()
        if decide is None:
            print("no model: set SIRO_OLLAMA_MODEL or SIRO_HANDS_MODEL", file=sys.stderr)
            return 2
        if args.command == "evolve":
            result = asyncio.run(_forced_evolve(data, decide))
        else:
            result = asyncio.run(exam.run_with_own_client(binary_from_env(), decide, data))
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
