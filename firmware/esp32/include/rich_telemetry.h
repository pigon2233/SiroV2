#pragma once

#include <math.h>
#include <stdint.h>
#include <string.h>

// Host-compilable helpers for optional ESP32 training telemetry.
// Arduino firmware includes this header; unit tests compile it with g++.

constexpr uint8_t kLd2450FrameBytes = 30;
constexpr uint8_t kCsiSummaryBins = 8;
constexpr float kUltrasonicMinCm = 2.0f;
constexpr float kUltrasonicMaxCm = 400.0f;

struct RadarTarget {
  bool present = false;
  float x_cm = 0.0f;
  float y_cm = 0.0f;
  float speed_cms = 0.0f;
};

struct CsiSummary {
  bool valid = false;
  float amp_mean = 0.0f;
  float amp_var = 0.0f;
  float motion_energy = 0.0f;
  float bins[kCsiSummaryBins] = {};
};

inline int16_t ld2450DecodeSigned(uint8_t lo, uint8_t hi) {
  const uint16_t raw = static_cast<uint16_t>(lo) | (static_cast<uint16_t>(hi) << 8);
  const int16_t mag = static_cast<int16_t>(raw & 0x7FFF);
  return (raw & 0x8000) ? mag : static_cast<int16_t>(-mag);
}

inline bool parseLd2450Frame(const uint8_t *frame, uint8_t len, RadarTarget out[3]) {
  if (frame == nullptr || len < kLd2450FrameBytes) return false;
  if (frame[0] != 0xAA || frame[1] != 0xFF || frame[2] != 0x03 || frame[3] != 0x00) {
    return false;
  }
  if (frame[28] != 0x55 || frame[29] != 0xCC) return false;
  for (uint8_t i = 0; i < 3; ++i) {
    const uint8_t *slot = frame + 4 + i * 8;
    const int16_t x = ld2450DecodeSigned(slot[0], slot[1]);
    const int16_t y = ld2450DecodeSigned(slot[2], slot[3]);
    const int16_t speed = ld2450DecodeSigned(slot[4], slot[5]);
    const bool present = !(x == 0 && y == 0 && speed == 0);
    out[i].present = present;
    out[i].x_cm = static_cast<float>(x);
    out[i].y_cm = static_cast<float>(y);
    out[i].speed_cms = static_cast<float>(speed);
  }
  return true;
}

inline float ultrasonicCmFromPulseUs(uint32_t pulse_us) {
  if (pulse_us == 0) return -1.0f;
  const float cm = static_cast<float>(pulse_us) / 58.0f;
  if (cm < kUltrasonicMinCm || cm > kUltrasonicMaxCm) return -1.0f;
  return cm;
}

inline void summarizeCsiIq(const int8_t *iq, int nbytes, CsiSummary *out, float prev_energy) {
  if (out == nullptr) return;
  *out = CsiSummary{};
  if (iq == nullptr || nbytes < 4) return;
  const int pairs = nbytes / 2;
  float sum = 0.0f;
  float sumsq = 0.0f;
  float bins[kCsiSummaryBins] = {};
  int counts[kCsiSummaryBins] = {};
  for (int i = 0; i < pairs; ++i) {
    const float re = static_cast<float>(iq[i * 2]);
    const float im = static_cast<float>(iq[i * 2 + 1]);
    const float amp = sqrtf(re * re + im * im);
    sum += amp;
    sumsq += amp * amp;
    const int bin = (i * kCsiSummaryBins) / pairs;
    bins[bin] += amp;
    counts[bin] += 1;
  }
  const float n = static_cast<float>(pairs);
  out->amp_mean = sum / n;
  const float var = (sumsq / n) - (out->amp_mean * out->amp_mean);
  out->amp_var = var > 0.0f ? var : 0.0f;
  for (int b = 0; b < kCsiSummaryBins; ++b) {
    out->bins[b] = counts[b] ? bins[b] / static_cast<float>(counts[b]) : 0.0f;
  }
  out->motion_energy = fabsf(out->amp_var - prev_energy);
  out->valid = true;
}
