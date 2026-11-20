"""`python -m siro.self_versions list|snapshot|diff|restore|pin` (uses SIRO_DATA_DIR)."""

from __future__ import annotations

import argparse
import json
import sys

from siro.self_versions.store import PARTS, SelfVersions, as_dict, data_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m siro.self_versions")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    snap = sub.add_parser("snapshot")
    snap.add_argument("--reason", default="manual")
    snap.add_argument("--pin", action="store_true")
    diff = sub.add_parser("diff")
    diff.add_argument("version")
    diff.add_argument("--against")
    restore = sub.add_parser("restore")
    restore.add_argument("version")
    restore.add_argument("--only", choices=sorted(PARTS))
    pin = sub.add_parser("pin")
    pin.add_argument("version")
    pin.add_argument("--off", action="store_true")
    args = parser.parse_args(argv)

    store = SelfVersions(data_dir())
    if args.command == "list":
        result: object = {
            "versions": [as_dict(v) for v in store.list()],
            "constitution_changed": store.constitution_changed(),
        }
    elif args.command == "snapshot":
        result = as_dict(store.snapshot(args.reason, pinned=args.pin))
    elif args.command == "diff":
        result = store.diff(args.version, args.against)
    elif args.command == "restore":
        parts = frozenset({args.only}) if args.only else PARTS
        result = store.restore(args.version, parts)
    else:
        store.set_pinned(args.version, not args.off)
        result = {"version": args.version, "pinned": not args.off}
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
