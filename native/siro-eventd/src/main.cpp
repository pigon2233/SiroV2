#include "eventd.hpp"

#include <cstdlib>
#include <iostream>
#include <string>

namespace {

std::string env_or(const char* key, const std::string& fallback) {
    const char* value = std::getenv(key);
    if (value == nullptr || value[0] == '\0') {
        return fallback;
    }
    return value;
}

int env_int(const char* key, int fallback) {
    const char* value = std::getenv(key);
    if (value == nullptr || value[0] == '\0') {
        return fallback;
    }
    return std::atoi(value);
}

std::uint64_t env_u64(const char* key, std::uint64_t fallback) {
    const char* value = std::getenv(key);
    if (value == nullptr || value[0] == '\0') {
        return fallback;
    }
    return std::strtoull(value, nullptr, 10);
}

}  // namespace

int main(int argc, char** argv) {
    siro::Config cfg;
    cfg.data_dir = env_or("SIRO_EVENTD_DIR", ".siro-data/eventd");
    cfg.socket_path = env_or("SIRO_EVENTD_SOCKET", cfg.data_dir + "/eventd.sock");
    cfg.camera_device = env_or("SIRO_CAMERA_DEVICE", "auto");
    std::string camera_flag = env_or("SIRO_EVENTD_CAMERA", "1");
    cfg.camera_source = env_or("SIRO_EVENTD_CAMERA_SOURCE", camera_flag == "0" ? "off" : "v4l2");
    if (camera_flag == "0") {
        cfg.camera_source = "off";
    }
    cfg.camera_fps = env_int("SIRO_EVENTD_CAMERA_FPS", 1);
    cfg.camera_max_width = env_int("SIRO_EVENTD_CAMERA_WIDTH", 320);
    cfg.jpeg_quality = env_int("SIRO_EVENTD_JPEG_QUALITY", 70);
    cfg.queue_capacity = static_cast<std::size_t>(env_int("SIRO_EVENTD_QUEUE", 4096));
    cfg.max_file_bytes = env_u64("SIRO_EVENTD_MAX_FILE_BYTES", 32ull * 1024ull * 1024ull);
    cfg.max_total_bytes = env_u64("SIRO_EVENTD_MAX_BYTES", 40ull * 1024ull * 1024ull * 1024ull);
    cfg.session_id = env_or("SIRO_EVENTD_SESSION", siro::new_id());

    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--data-dir" && i + 1 < argc) {
            cfg.data_dir = argv[++i];
            cfg.socket_path = env_or("SIRO_EVENTD_SOCKET", cfg.data_dir + "/eventd.sock");
        } else if (arg == "--socket" && i + 1 < argc) {
            cfg.socket_path = argv[++i];
        } else if (arg == "--camera-source" && i + 1 < argc) {
            cfg.camera_source = argv[++i];
        } else if (arg == "--help") {
            std::cout << "siro-eventd [--data-dir DIR] [--socket PATH] [--camera-source v4l2|synth|off]\n";
            return 0;
        }
    }
    return siro::run_server(cfg);
}
