from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from siro.services.presentation.gateway import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_kiosk_route_serves_fullscreen_layout_and_css() -> None:
    with TestClient(create_app()) as client:
        page = client.get("/kiosk")
        assert page.status_code == 200
        assert "siro-kiosk" in page.text
        assert "/static/kiosk.css" in page.text
        assert "/static/pet.js" in page.text
        assert 'src="/body"' in page.text

        css = client.get("/static/kiosk.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        assert "100vw" in css.text


def test_start_kiosk_dry_run_selects_kiosk_url_and_non_nvidia_drm() -> None:
    script = REPO_ROOT / "scripts" / "start-kiosk"
    result = subprocess.run(
        [str(script), "--dry-run"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    lines = dict(line.split("=", 1) for line in result.stdout.strip().splitlines() if "=" in line)
    assert lines["URL"] == "http://127.0.0.1:8000/kiosk"
    drm = lines["WLR_DRM_DEVICES"]
    if drm.startswith("/dev/dri/card"):
        card = drm.removeprefix("/dev/dri/")
        vendor_path = Path("/sys/class/drm") / card / "device" / "vendor"
        if vendor_path.is_file():
            # Must never select NVIDIA (0x10de) as the kiosk display card.
            assert vendor_path.read_text(encoding="utf-8").strip().lower() != "0x10de"


def test_kiosk_draws_the_workstation_hud_behind_the_character() -> None:
    with TestClient(create_app()) as client:
        page = client.get("/kiosk").text
        assert "/static/workstation.js" in page and "/static/workstation.css" in page
        script = client.get("/static/workstation.js")
        assert script.status_code == 200 and "/v1/brain/workstation" in script.text
        css = client.get("/static/workstation.css")
        assert "pointer-events: none" in css.text


def test_sway_kiosk_swallows_chrome_keys_that_open_pages_with_no_way_back() -> None:
    conf = (REPO_ROOT / "config" / "kiosk" / "sway-kiosk.conf").read_text(encoding="utf-8")
    for key in ("F1", "Ctrl+n", "Ctrl+t", "Ctrl+h", "Ctrl+Shift+i"):
        assert f"bindsym {key} nop" in conf
