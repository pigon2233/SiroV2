"""Keep the native event daemon from auto-starting during the existing suite."""

from __future__ import annotations

import os

os.environ["SIRO_EVENTD_AUTOSTART"] = "0"
