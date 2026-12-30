#include "jepa.hpp"

#include <jpeglib.h>

#include <algorithm>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <limits>

namespace fs = std::filesystem;

namespace siro_jepa {

int hash_bucket(const std::string& text, int buckets) {
    std::uint32_t h = 2166136261u;
    for (unsigned char c : text) {
        h ^= c;
        h *= 16777619u;
    }
    return static_cast<int>(h % static_cast<std::uint32_t>(buckets));
}

static int frame_index(int c, int y, int x, int size) {
    return (c * size + y) * size + x;
}

static bool read_jpeg_rgb(const std::string& path, int size, std::vector<float>* out) {
    FILE* fp = std::fopen(path.c_str(), "rb");
    if (!fp) {
        return false;
    }
    jpeg_decompress_struct cinfo {};
    jpeg_error_mgr jerr {};
    cinfo.err = jpeg_std_error(&jerr);
    jpeg_create_decompress(&cinfo);
    jpeg_stdio_src(&cinfo, fp);
    if (jpeg_read_header(&cinfo, TRUE) != JPEG_HEADER_OK) {
        jpeg_destroy_decompress(&cinfo);
        std::fclose(fp);
        return false;
    }
    cinfo.out_color_space = JCS_RGB;
    jpeg_start_decompress(&cinfo);
    int w = static_cast<int>(cinfo.output_width);
    int h = static_cast<int>(cinfo.output_height);
    std::vector<unsigned char> rgb(static_cast<std::size_t>(w * h * 3));
    while (cinfo.output_scanline < cinfo.output_height) {
        unsigned char* row = &rgb[cinfo.output_scanline * w * 3];
        jpeg_read_scanlines(&cinfo, &row, 1);
    }
    jpeg_finish_decompress(&cinfo);
    jpeg_destroy_decompress(&cinfo);
    std::fclose(fp);

    out->assign(static_cast<std::size_t>(3 * size * size), 0.f);
    for (int y = 0; y < size; ++y) {
        int sy = y * h / size;
        for (int x = 0; x < size; ++x) {
            int sx = x * w / size;
            int i = (sy * w + sx) * 3;
            (*out)[static_cast<std::size_t>(frame_index(0, y, x, size))] = rgb[i] / 255.f;
            (*out)[static_cast<std::size_t>(frame_index(1, y, x, size))] = rgb[i + 1] / 255.f;
            (*out)[static_cast<std::size_t>(frame_index(2, y, x, size))] = rgb[i + 2] / 255.f;
        }
    }
    return true;
}

static bool write_jpeg_rgb(const std::string& path, const std::vector<unsigned char>& rgb, int w, int h) {
    FILE* fp = std::fopen(path.c_str(), "wb");
    if (!fp) {
        return false;
    }
    jpeg_compress_struct cinfo {};
    jpeg_error_mgr jerr {};
    cinfo.err = jpeg_std_error(&jerr);
    jpeg_create_compress(&cinfo);
    jpeg_stdio_dest(&cinfo, fp);
    cinfo.image_width = w;
    cinfo.image_height = h;
    cinfo.input_components = 3;
    cinfo.in_color_space = JCS_RGB;
    jpeg_set_defaults(&cinfo);
    jpeg_set_quality(&cinfo, 70, TRUE);
    jpeg_start_compress(&cinfo, TRUE);
    while (cinfo.next_scanline < cinfo.image_height) {
        const unsigned char* row = &rgb[cinfo.next_scanline * w * 3];
        jpeg_write_scanlines(&cinfo, const_cast<unsigned char**>(&row), 1);
    }
    jpeg_finish_compress(&cinfo);
    jpeg_destroy_compress(&cinfo);
    std::fclose(fp);
    return true;
}

static std::string json_get(const std::string& line, const std::string& key) {
    auto pos = line.find("\"" + key + "\"");
    if (pos == std::string::npos) {
        return {};
    }
    pos = line.find(':', pos);
    if (pos == std::string::npos) {
        return {};
    }
    ++pos;
    while (pos < line.size() && (line[pos] == ' ' || line[pos] == '"')) {
        if (line[pos] == '"') {
            ++pos;
            auto end = line.find('"', pos);
            return end == std::string::npos ? std::string{} : line.substr(pos, end - pos);
        }
        ++pos;
    }
    auto end = line.find_first_of(",}", pos);
    return line.substr(pos, end - pos);
}

static float json_number(const std::string& line, const std::string& key, float fallback) {
    auto text = json_get(line, key);
    if (text.empty()) {
        return fallback;
    }
    try {
        return std::stof(text);
    } catch (...) {
        return fallback;
    }
}

struct EventRow {
    std::int64_t mono_ns = 0;
    std::string type;
    std::string source;
    std::string raw;
};

static void fill_sensor_from_event(const EventRow& ev, std::vector<float>* sensor) {
    auto& acc = *sensor;
    if (ev.type.find("telemetry") != std::string::npos || ev.type.find("mqtt.state") != std::string::npos ||
        ev.type.find("http.event") != std::string::npos || ev.raw.find("\"lux\"") != std::string::npos) {
        float lux = json_number(ev.raw, "lux", json_number(ev.raw, "illuminance", acc[0] * 400.f));
        acc[0] = lux / 400.f;
        acc[1] = json_number(ev.raw, "range_cm", json_number(ev.raw, "distance_cm", acc[1] * 400.f)) / 400.f;
        acc[2] = json_number(ev.raw, "csi_energy", json_number(ev.raw, "csi_score", json_number(ev.raw, "motion_energy", acc[2])));
        acc[3] = json_number(ev.raw, "csi_variance", json_number(ev.raw, "amp_var", acc[3]));
        acc[4] = json_number(ev.raw, "csi_amp_mean", json_number(ev.raw, "amp_mean", acc[4]));
        acc[5] = json_number(ev.raw, "radar_x", json_number(ev.raw, "x_cm", acc[5] * 200.f)) / 200.f;
        acc[6] = json_number(ev.raw, "radar_y", json_number(ev.raw, "y_cm", acc[6] * 400.f)) / 400.f;
        acc[7] = json_number(ev.raw, "radar_speed", json_number(ev.raw, "speed_cms", acc[7] * 100.f)) / 100.f;
        if (ev.raw.find("\"motion\":true") != std::string::npos ||
            ev.raw.find("\"csi_motion\":true") != std::string::npos ||
            ev.raw.find("\"present\":true") != std::string::npos) {
            acc[8] = 1.f;
        }
        acc[17] = json_number(ev.raw, "temp_c", acc[17] * 50.f) / 50.f;
        acc[18] = json_number(ev.raw, "humidity", acc[18] * 100.f) / 100.f;
        acc[19] = json_number(ev.raw, "rssi", acc[19] * -120.f) / -120.f;
        if (ev.raw.find("\"csi_ready\":true") != std::string::npos) {
            acc[20] = 1.f;
        }
        for (int b = 0; b < 8; ++b) {
            acc[9 + b] = json_number(ev.raw, "bin" + std::to_string(b), acc[9 + b]);
        }
    }
}

static void fill_action_from_event(const EventRow& ev, std::vector<float>* feat, int* action_id) {
    auto& acc = *feat;
    if (ev.type.rfind("body.", 0) == 0) {
        auto name = json_get(ev.raw, "name");
        if (name.empty()) {
            name = json_get(ev.raw, "clip");
        }
        if (!name.empty()) {
            *action_id = hash_bucket(name, kEventBuckets);
            acc[0] = static_cast<float>(*action_id) / static_cast<float>(kEventBuckets);
        }
        auto phase = json_get(ev.raw, "phase");
        acc[1] = phase == "interrupted" ? 1.f : 0.f;
        acc[2] = json_number(ev.raw, "intensity", json_number(ev.raw, "emotion_intensity", acc[2]));
        acc[3] = json_number(ev.raw, "x", acc[3]);
        acc[4] = json_number(ev.raw, "y", acc[4]);
        acc[5] = json_number(ev.raw, "yaw", acc[5]);
        acc[6] = json_number(ev.raw, "pitch", acc[6]);
        acc[7] = ev.type.find("expression") != std::string::npos ? 1.f : acc[7];
        acc[8] = ev.type.find("gaze") != std::string::npos ? 1.f : acc[8];
        acc[9] = ev.type.find("gesture") != std::string::npos || ev.type.find("clip") != std::string::npos ? 1.f
                                                                                                           : acc[9];
    }
}

Dataset load_dataset(const std::string& dir, int image_size) {
    Dataset data;
    data.image_size = image_size;
    struct FrameRow {
        std::int64_t mono_ns = 0;
        std::string path;
    };
    std::vector<FrameRow> frames;
    std::ifstream fin(dir + "/frames.jsonl");
    std::string line;
    while (std::getline(fin, line)) {
        FrameRow row;
        row.path = json_get(line, "path");
        auto mono = json_get(line, "mono_ns");
        row.mono_ns = mono.empty() ? 0 : std::stoll(mono);
        frames.push_back(row);
    }
    std::vector<EventRow> events;
    std::ifstream ein(dir + "/events.jsonl");
    while (std::getline(ein, line)) {
        EventRow row;
        row.type = json_get(line, "type");
        row.source = json_get(line, "source");
        auto mono = json_get(line, "mono_ns");
        row.mono_ns = mono.empty() ? 0 : std::stoll(mono);
        row.raw = line;
        events.push_back(row);
    }
    std::vector<float> last_sensor(kSensor, 0.f);
    std::vector<float> last_action(kActionFeat, 0.f);
    std::vector<float> last_utter(kUtter, 0.f);
    int last_action_id = 0;
    int last_route = 0;
    float last_reward = 0.f;
    std::size_t ev_i = 0;
    for (const auto& frame : frames) {
        while (ev_i < events.size() && events[ev_i].mono_ns <= frame.mono_ns) {
            fill_sensor_from_event(events[ev_i], &last_sensor);
            fill_action_from_event(events[ev_i], &last_action, &last_action_id);
            if (events[ev_i].type == "route.decision.v1") {
                last_route = json_get(events[ev_i].raw, "handler") == "claude" ? 1 : 0;
                last_utter[0] = json_number(events[ev_i].raw, "latency_ms", 0.f) / 1000.f;
            }
            if (events[ev_i].type == "route.outcome.v1") {
                last_reward = events[ev_i].raw.find("\"success\":true") != std::string::npos ? 1.f : -0.5f;
            }
            if (events[ev_i].type == "route.followup.v1") {
                auto kind = json_get(events[ev_i].raw, "followup");
                if (kind == "thanks") {
                    last_reward += 0.3f;
                } else if (kind == "correction" || kind == "repeat") {
                    last_reward -= 0.4f;
                }
            }
            ++ev_i;
        }
        Step step;
        fs::path img = fs::path(dir) / frame.path;
        if (!fs::exists(img)) {
            img = fs::path(dir) / "frames" / fs::path(frame.path).filename();
        }
        if (!read_jpeg_rgb(img.string(), image_size, &step.frame)) {
            step.frame.assign(static_cast<std::size_t>(3 * image_size * image_size), 0.f);
        }
        const EventRow* nearest = nullptr;
        std::int64_t best = std::numeric_limits<std::int64_t>::max();
        for (const auto& ev : events) {
            auto dt = std::llabs(ev.mono_ns - frame.mono_ns);
            if (dt < best) {
                best = dt;
                nearest = &ev;
            }
        }
        step.sensor = last_sensor;
        step.action_feat = last_action;
        step.action_id = last_action_id;
        step.utterance = last_utter;
        step.route_label = last_route;
        step.route_reward = last_reward;
        if (nearest) {
            step.event_id = hash_bucket(nearest->type, kEventBuckets);
            if (step.action_id == 0) {
                step.action_id = hash_bucket(nearest->type + ":" + nearest->source, kEventBuckets);
            }
            step.outcome = nearest->type.find("fail") != std::string::npos ? -1.f : 0.2f;
        }
        for (const auto& ev : events) {
            if (std::llabs(ev.mono_ns - frame.mono_ns) > 1) {
                continue;
            }
            if (ev.type.find("anomaly") != std::string::npos) {
                step.anomaly = 1;
                step.outcome = -1.f;
                step.event_id = hash_bucket(ev.type, kEventBuckets);
            } else if (ev.type.find("lights_off") != std::string::npos) {
                step.anomaly = 2;
                step.event_id = hash_bucket(ev.type, kEventBuckets);
            } else if (ev.type.find("approach") != std::string::npos) {
                step.anomaly = 3;
                step.event_id = hash_bucket(ev.type, kEventBuckets);
            }
        }
        data.steps.push_back(std::move(step));
    }
    return data;
}

static void paint_frame(std::vector<float>& frame, int image_size, float phase, float brightness) {
    frame.assign(static_cast<std::size_t>(3 * image_size * image_size), 0.f);
    for (int y = 0; y < image_size; ++y) {
        for (int x = 0; x < image_size; ++x) {
            frame[static_cast<std::size_t>(frame_index(0, y, x, image_size))] =
                brightness * (0.5f + 0.4f * std::sin(phase + 0.05f * x));
            frame[static_cast<std::size_t>(frame_index(1, y, x, image_size))] =
                brightness * (0.5f + 0.4f * std::cos(phase + 0.05f * y));
            frame[static_cast<std::size_t>(frame_index(2, y, x, image_size))] =
                brightness * (0.3f + 0.2f * std::sin(phase));
        }
    }
}

Dataset make_synthetic(int steps, int image_size, int anomaly_at) {
    Dataset data;
    data.image_size = image_size;
    int lights_at = std::max(4, anomaly_at / 2);
    int approach_at = std::max(lights_at + 2, anomaly_at);
    int wave_at = std::max(2, anomaly_at / 3);
    std::uint32_t rng = 12345;
    for (int t = 0; t < steps; ++t) {
        Step step;
        step.sensor.assign(kSensor, 0.f);
        step.action_feat.assign(kActionFeat, 0.f);
        step.utterance.assign(kUtter, 0.f);
        bool reason = (t % 5) == 0;
        step.route_label = reason ? 1 : 0;
        step.utterance[0] = reason ? 1.2f : 0.2f;
        step.utterance[1] = reason ? 1.f : 0.f;
        step.route_reward = reason ? 0.8f : 0.6f;
        float brightness = t >= lights_at ? 0.12f : 1.0f;
        paint_frame(step.frame, image_size, 0.15f * static_cast<float>(t), brightness);
        auto& s = step.sensor;
        auto& a = step.action_feat;
        s[0] = t >= lights_at ? 0.01f : 0.55f;
        float range = 280.f;
        if (t >= approach_at) {
            range = std::max(35.f, 280.f - 18.f * static_cast<float>(t - approach_at + 1));
        }
        s[1] = range / 400.f;
        s[2] = t >= approach_at ? 0.8f : 0.05f;
        s[3] = t >= approach_at ? 0.6f : 0.04f;
        s[4] = 12.f;
        s[5] = t >= approach_at ? 0.1f : 0.f;
        s[6] = range / 400.f;
        s[7] = t >= approach_at ? -0.4f : 0.f;
        s[8] = t >= approach_at ? 1.f : 0.f;
        for (int b = 0; b < 8; ++b) {
            s[9 + b] = 8.f + 0.2f * static_cast<float>(b) + (t >= approach_at ? 3.f : 0.f);
        }
        const char* clip = "idle";
        if (t == wave_at) {
            clip = "wave";
            a[9] = 1.f;
        }
        step.action_id = hash_bucket(clip, kEventBuckets);
        a[0] = static_cast<float>(step.action_id) / static_cast<float>(kEventBuckets);
        a[2] = t == wave_at ? 0.8f : 0.1f;
        if (t == lights_at) {
            step.event_id = hash_bucket("sensor.lights_off.v1", kEventBuckets);
            step.anomaly = 2;
            step.outcome = -0.4f;
        } else if (t == approach_at) {
            step.event_id = hash_bucket("sensor.approach.v1", kEventBuckets);
            step.anomaly = 3;
            step.outcome = -0.2f;
        } else if (t == wave_at + 1) {
            step.event_id = hash_bucket("dialogue.user.v1", kEventBuckets);
            step.anomaly = 4;
            step.outcome = 0.6f;
        } else if (t == std::min(steps - 1, anomaly_at + 4)) {
            step.frame.assign(step.frame.size(), 0.f);
            for (float& v : step.frame) {
                v = rng_uniform(&rng);
            }
            step.event_id = hash_bucket("anomaly.inject.v1", kEventBuckets);
            step.anomaly = 1;
            step.outcome = -1.f;
        } else {
            step.event_id = hash_bucket(t % 2 ? "dialogue.user.v1" : "camera.frame.v1", kEventBuckets);
            step.outcome = 0.2f;
        }
        data.steps.push_back(std::move(step));
    }
    return data;
}

bool write_synthetic_dataset(const std::string& dir, int steps, int image_size, int anomaly_at) {
    fs::create_directories(dir + "/frames");
    auto data = make_synthetic(steps, image_size, anomaly_at);
    std::ofstream events(dir + "/events.jsonl");
    std::ofstream frames(dir + "/frames.jsonl");
    int lights_at = std::max(4, anomaly_at / 2);
    int approach_at = std::max(lights_at + 2, anomaly_at);
    int wave_at = std::max(2, anomaly_at / 3);
    for (int t = 0; t < steps; ++t) {
        std::vector<unsigned char> rgb(static_cast<std::size_t>(image_size * image_size * 3));
        for (int y = 0; y < image_size; ++y) {
            for (int x = 0; x < image_size; ++x) {
                int i = (y * image_size + x) * 3;
                rgb[static_cast<std::size_t>(i)] = static_cast<unsigned char>(
                    std::clamp(data.steps[t].frame[static_cast<std::size_t>(frame_index(0, y, x, image_size))], 0.f, 1.f) *
                    255);
                rgb[static_cast<std::size_t>(i + 1)] = static_cast<unsigned char>(
                    std::clamp(data.steps[t].frame[static_cast<std::size_t>(frame_index(1, y, x, image_size))], 0.f, 1.f) *
                    255);
                rgb[static_cast<std::size_t>(i + 2)] = static_cast<unsigned char>(
                    std::clamp(data.steps[t].frame[static_cast<std::size_t>(frame_index(2, y, x, image_size))], 0.f, 1.f) *
                    255);
            }
        }
        std::string rel = "frames/frame-" + std::to_string(t) + ".jpg";
        write_jpeg_rgb(dir + "/" + rel, rgb, image_size, image_size);
        std::int64_t mono = 1'000'000'000ll * t;
        auto& s = data.steps[t].sensor;
        events << "{\"type\":\"sensor.esp32.telemetry.v1\",\"source\":\"synth\",\"mono_ns\":" << mono
               << ",\"payload\":{\"lux\":" << (s[0] * 400.f) << ",\"range_cm\":" << (s[1] * 400.f)
               << ",\"csi_energy\":" << s[2] << ",\"csi_variance\":" << s[3]
               << ",\"radar_y\":" << (s[6] * 400.f) << ",\"motion\":" << (s[8] > 0.5f ? "true" : "false")
               << "}}\n";
        const char* clip = t == wave_at ? "wave" : "idle";
        events << "{\"type\":\"body.clip.v1\",\"source\":\"synth\",\"mono_ns\":" << mono
               << ",\"payload\":{\"name\":\"" << clip << "\",\"phase\":\"start\"}}\n";
        const char* type = "camera.frame.v1";
        if (t == lights_at) {
            type = "sensor.lights_off.v1";
        } else if (t == approach_at) {
            type = "sensor.approach.v1";
        } else if (t == std::min(steps - 1, anomaly_at + 4)) {
            type = "anomaly.inject.v1";
        }
        events << "{\"type\":\"" << type << "\",\"source\":\"synth\",\"mono_ns\":" << mono
               << ",\"payload\":{}}\n";
        frames << "{\"path\":\"" << rel << "\",\"mono_ns\":" << mono << "}\n";
    }
    return true;
}

}  // namespace siro_jepa
