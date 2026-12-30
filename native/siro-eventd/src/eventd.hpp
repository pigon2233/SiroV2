#pragma once

#include <atomic>
#include <cstdint>
#include <mutex>
#include <string>
#include <vector>

namespace siro {

struct Config {
    std::string data_dir;
    std::string socket_path;
    std::string camera_device;
    std::string camera_source;  // v4l2 | synth | off
    int camera_fps = 1;
    int camera_max_width = 320;
    int jpeg_quality = 70;
    std::size_t queue_capacity = 4096;
    std::uint64_t max_file_bytes = 32ull * 1024ull * 1024ull;
    std::uint64_t max_total_bytes = 40ull * 1024ull * 1024ull * 1024ull;
    std::string session_id;
};

struct EventRecord {
    std::string type;
    std::string source;
    std::string session_id;
    std::string intent_id;  // empty => JSON null
    std::string payload_json;  // object or "{}"
};

std::string json_escape(const std::string& in);
bool json_extract_string(const std::string& json, const std::string& key, std::string* out);
bool json_extract_raw(const std::string& json, const std::string& key, std::string* out);
std::string utc_now_iso();
std::uint64_t mono_ns();
std::string new_id();

class EventLog {
public:
    explicit EventLog(Config cfg);
    ~EventLog();

    bool open();
    bool append(const EventRecord& rec);
    void rotate_if_needed();
    void enforce_retention();
    std::uint64_t written() const { return written_; }
    std::uint64_t dropped() const { return dropped_.load(); }
    void add_drop(std::uint64_t n = 1) { dropped_.fetch_add(n); }
    const std::string& current_path() const { return current_path_; }
    std::uint64_t seq() const { return seq_; }

private:
    bool open_new_file();
    std::uint64_t directory_bytes() const;

    Config cfg_;
    std::mutex mu_;
    int fd_ = -1;
    std::string current_path_;
    std::uint64_t current_bytes_ = 0;
    std::uint64_t seq_ = 0;
    std::uint64_t written_ = 0;
    std::atomic<std::uint64_t> dropped_{0};
};

struct Frame {
    int width = 0;
    int height = 0;
    std::vector<std::uint8_t> rgb;
};

bool encode_jpeg(const Frame& frame, int quality, std::vector<std::uint8_t>* out);
bool decode_jpeg(const std::uint8_t* data, std::size_t n, Frame* out);
Frame downscale(const Frame& in, int max_width);
Frame synth_frame(int width, int height, std::uint64_t tick);
bool write_file_atomic(const std::string& path, const std::uint8_t* data, std::size_t n);

class Camera {
public:
    explicit Camera(Config cfg);
    ~Camera();
    bool capture(Frame* out);
    bool capture_jpeg(std::vector<std::uint8_t>* jpeg, Frame* decoded);
    void close();
    bool using_synth() const { return cfg_.camera_source == "synth"; }
    const std::string& detail() const { return detail_; }

private:
    bool open_v4l2();
    bool capture_v4l2(Frame* out, std::vector<std::uint8_t>* jpeg_passthrough);

    Config cfg_;
    int fd_ = -1;
    void* buffers_ = nullptr;
    unsigned buffer_count_ = 0;
    unsigned pixfmt_ = 0;
    int width_ = 0;
    int height_ = 0;
    std::uint64_t synth_tick_ = 0;
    std::string detail_;
};

int run_server(Config cfg);

}  // namespace siro
