"""Host-compile optional ESP32 CSI / radar / ultrasonic helpers."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

FIRMWARE_INCLUDE = Path(__file__).resolve().parents[2] / "firmware" / "esp32" / "include"


def test_ld2450_ultrasonic_and_csi_summary(tmp_path: Path) -> None:
    compiler = shutil.which("g++")
    if compiler is None:
        pytest.skip("host C++ compiler unavailable")
    source = tmp_path / "rich.cpp"
    source.write_text(
        """
#include <cassert>
#include <cmath>
#include "rich_telemetry.h"
int main() {
  uint8_t frame[30] = {0xAA,0xFF,0x03,0x00};
  // Target 0: x=10, y=80, speed=-20 using LD2450 sign-magnitude.
  auto put = [](uint8_t *p, int16_t v) {
    uint16_t raw = static_cast<uint16_t>(v < 0 ? -v : v);
    if (v >= 0) raw |= 0x8000;
    p[0] = static_cast<uint8_t>(raw & 0xFF);
    p[1] = static_cast<uint8_t>(raw >> 8);
  };
  put(frame + 4, 10);
  put(frame + 6, 80);
  put(frame + 8, -20);
  put(frame + 10, 90);
  frame[28] = 0x55;
  frame[29] = 0xCC;
  RadarTarget targets[3];
  assert(parseLd2450Frame(frame, 30, targets));
  assert(targets[0].present);
  assert(std::fabs(targets[0].x_cm - 10.0f) < 0.01f);
  assert(std::fabs(targets[0].y_cm - 80.0f) < 0.01f);
  assert(std::fabs(targets[0].speed_cms + 20.0f) < 0.01f);
  assert(!targets[1].present);
  assert(ultrasonicCmFromPulseUs(0) < 0);
  assert(std::fabs(ultrasonicCmFromPulseUs(580) - 10.0f) < 0.01f);
  int8_t iq[8] = {3,4, 0,0, 6,8, 0,0};
  CsiSummary summary;
  summarizeCsiIq(iq, 8, &summary, 0.0f);
  assert(summary.valid);
  assert(summary.amp_mean > 0.0f);
  return 0;
}
"""
    )
    binary = tmp_path / "rich"
    subprocess.run(
        [compiler, "-std=c++17", "-I", str(FIRMWARE_INCLUDE), str(source), "-o", str(binary)],
        check=True,
    )
    subprocess.run([str(binary)], check=True)
