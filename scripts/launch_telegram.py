"""Start the L6 Telegram bridge with the same .env.local / host profile as the gateway."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from launch_companion import load_host_env  # noqa: E402

from siro.services.remote.telegram import main  # noqa: E402

if __name__ == "__main__":
    load_host_env(ROOT)
    main()
