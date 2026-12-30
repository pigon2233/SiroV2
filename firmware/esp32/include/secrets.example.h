#pragma once

#define SIRO_WIFI_SSID "replace-me"
#define SIRO_WIFI_PASSWORD "replace-me"
#define SIRO_MQTT_HOST "192.0.2.1"
#define SIRO_MQTT_PORT 1883
#define SIRO_MQTT_USERNAME "replace-me"
#define SIRO_MQTT_PASSWORD "replace-me"
#define SIRO_DEVICE_ID "siro-node-mqtt-01"  // Must match SIRO_ESP32_MQTT_DEVICE_ID.

// HTTP fallback: used after MQTT stays unreachable for this long; MQTT is retried
// every 5 s and takes over again when it recovers. The HTTP device ID must be the
// one registered by the Windows receiver path (SIRO_ESP32_HTTP_DEVICE_ID), which is
// deliberately different from the MQTT device ID.
#define SIRO_HTTP_FALLBACK_URL "http://192.0.2.10:8765/event"
#define SIRO_HTTP_DEVICE_ID "siro-node-01"
#define SIRO_MQTT_FALLBACK_AFTER_MS 30000UL

// Optional OTA: the PC relay (scripts/esp32_http_receiver.py) serves /ota/manifest and /ota/firmware.
// #define SIRO_OTA_BASE_URL "http://192.0.2.10:8765/ota"

// User's ESP32-S3 N16R8 sketch wiring; confirm physical board before flashing.
#define SIRO_PIR_PIN 5
#define SIRO_BUTTON_PIN 4
#define SIRO_I2C_SDA_PIN 8
#define SIRO_I2C_SCL_PIN 9
#define SIRO_BH1750_ADDRESS 0x23

// This is a sensor-only node by default. Enable only after an LED is wired
// and its GPIO is verified for the exact board variant.
#define SIRO_HAS_LED 0

// Optional JEPA training telemetry. Defaults keep the current PIR/BH1750/button
// firmware unchanged. Enable only after the extra sensors are wired.
// SIRO_RICH_TELEMETRY publishes siro/devices/<id>/telemetry at 2 Hz, including
// BH1750 lux (sampled at 2 Hz instead of 10 s) plus any enabled extra sensors.
#define SIRO_RICH_TELEMETRY 0
#define SIRO_HAS_ULTRASONIC 0
#define SIRO_ULTRASONIC_TRIG_PIN 6
#define SIRO_ULTRASONIC_ECHO_PIN 7
#define SIRO_HAS_LD2450 0
#define SIRO_LD2450_RX_PIN 18
#define SIRO_LD2450_TX_PIN 17
#define SIRO_HAS_CSI 0
