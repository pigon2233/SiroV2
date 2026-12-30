#include "eventd.hpp"

#include <fcntl.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <deque>
#include <iostream>
#include <thread>

namespace siro {

static std::atomic<bool> g_run{true};

static void on_signal(int) { g_run = false; }

struct Queue {
    std::mutex mu;
    std::condition_variable cv;
    std::deque<EventRecord> items;
    std::size_t capacity;
    std::atomic<std::uint64_t> drops{0};

    explicit Queue(std::size_t cap) : capacity(cap) {}

    bool push(EventRecord rec) {
        std::lock_guard<std::mutex> lock(mu);
        if (items.size() >= capacity) {
            drops.fetch_add(1);
            return false;
        }
        items.push_back(std::move(rec));
        cv.notify_one();
        return true;
    }

    bool pop(EventRecord* out, int timeout_ms) {
        std::unique_lock<std::mutex> lock(mu);
        if (!cv.wait_for(lock, std::chrono::milliseconds(timeout_ms), [&] { return !items.empty() || !g_run; })) {
            return false;
        }
        if (items.empty()) {
            return false;
        }
        *out = std::move(items.front());
        items.pop_front();
        return true;
    }

    std::size_t size() {
        std::lock_guard<std::mutex> lock(mu);
        return items.size();
    }
};

static EventRecord parse_event_line(const std::string& line, const Config& cfg) {
    EventRecord rec;
    rec.payload_json = "{}";
    json_extract_string(line, "type", &rec.type);
    json_extract_string(line, "source", &rec.source);
    json_extract_string(line, "session_id", &rec.session_id);
    json_extract_string(line, "intent_id", &rec.intent_id);
    std::string payload;
    if (json_extract_raw(line, "payload", &payload) && !payload.empty() && payload != "null") {
        rec.payload_json = payload;
    }
    if (rec.type.empty()) {
        rec.type = "unknown";
    }
    if (rec.source.empty()) {
        rec.source = "unknown";
    }
    if (rec.session_id.empty()) {
        rec.session_id = cfg.session_id;
    }
    return rec;
}

static void camera_loop(Config cfg, Queue* queue, EventLog* log) {
    Camera cam(cfg);
    const int fps = cfg.camera_fps < 1 ? 1 : cfg.camera_fps;
    const auto period = std::chrono::milliseconds(1000 / fps);
    std::uint64_t frame_seq = 0;
    while (g_run) {
        auto start = std::chrono::steady_clock::now();
        if (cfg.camera_source != "off") {
            Frame raw;
            std::vector<std::uint8_t> native_jpeg;
            if (cam.capture_jpeg(&native_jpeg, &raw)) {
                Frame small = downscale(raw, cfg.camera_max_width);
                std::vector<std::uint8_t> jpeg;
                bool encoded = false;
                if (!native_jpeg.empty() && small.width == raw.width && small.height == raw.height) {
                    jpeg.swap(native_jpeg);
                    encoded = true;
                } else {
                    encoded = encode_jpeg(small, cfg.jpeg_quality, &jpeg);
                }
                if (encoded) {
                    ++frame_seq;
                    std::string rel = "frames/frame-" + std::to_string(mono_ns()) + "-" +
                                      std::to_string(frame_seq) + ".jpg";
                    std::string abs = cfg.data_dir + "/" + rel;
                    write_file_atomic(abs, jpeg.data(), jpeg.size());
                    write_file_atomic(cfg.data_dir + "/frames/latest.jpg", jpeg.data(), jpeg.size());
                    std::string meta = std::string("{\"path\":\"") + json_escape(rel) +
                                       "\",\"width\":" + std::to_string(small.width) +
                                       ",\"height\":" + std::to_string(small.height) +
                                       ",\"bytes\":" + std::to_string(jpeg.size()) +
                                       ",\"mono_ns\":" + std::to_string(mono_ns()) +
                                       ",\"wall_time\":\"" + utc_now_iso() + "\"}";
                    write_file_atomic(
                        cfg.data_dir + "/frames/latest.json",
                        reinterpret_cast<const std::uint8_t*>(meta.data()),
                        meta.size()
                    );
                    EventRecord rec;
                    rec.type = "camera.frame.v1";
                    rec.source = "eventd.camera";
                    rec.session_id = cfg.session_id;
                    rec.payload_json = meta;
                    if (!queue->push(std::move(rec))) {
                        log->add_drop();
                    }
                }
            } else {
                cam.close();
                static thread_local std::uint64_t last_unavailable_ns = 0;
                std::uint64_t now = mono_ns();
                if (now - last_unavailable_ns > 10ull * 1000ull * 1000ull * 1000ull) {
                    last_unavailable_ns = now;
                    EventRecord rec;
                    rec.type = "camera.unavailable.v1";
                    rec.source = "eventd.camera";
                    rec.session_id = cfg.session_id;
                    rec.payload_json =
                        std::string("{\"detail\":\"") + json_escape(cam.detail()) + "\"}";
                    queue->push(std::move(rec));
                }
                for (int i = 0; i < 20 && g_run; ++i) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(100));
                }
            }
        }
        auto elapsed = std::chrono::steady_clock::now() - start;
        if (elapsed < period) {
            std::this_thread::sleep_for(period - elapsed);
        }
    }
}

static void writer_loop(Queue* queue, EventLog* log) {
    while (g_run || queue->size() > 0) {
        EventRecord rec;
        if (queue->pop(&rec, 200)) {
            log->append(rec);
        } else if (g_run) {
            log->rotate_if_needed();
        }
    }
}

static std::string stats_json(EventLog* log, Queue* queue) {
    return std::string("{\"ok\":true,\"written\":") + std::to_string(log->written()) +
           ",\"dropped\":" + std::to_string(log->dropped() + queue->drops.load()) +
           ",\"queue\":" + std::to_string(queue->size()) + ",\"seq\":" + std::to_string(log->seq()) +
           "}";
}

int run_server(Config cfg) {
    std::signal(SIGINT, on_signal);
    std::signal(SIGTERM, on_signal);
    EventLog log(cfg);
    if (!log.open()) {
        std::cerr << "siro-eventd: cannot open log dir\n";
        return 1;
    }
    EventRecord boot;
    boot.type = "eventd.started.v1";
    boot.source = "eventd";
    boot.session_id = cfg.session_id;
    boot.payload_json = std::string("{\"camera_source\":\"") + json_escape(cfg.camera_source) +
                        "\",\"camera_fps\":" + std::to_string(cfg.camera_fps) + "}";
    log.append(boot);

    Queue queue(cfg.queue_capacity);
    std::thread writer(writer_loop, &queue, &log);
    std::thread camera(camera_loop, cfg, &queue, &log);

    ::unlink(cfg.socket_path.c_str());
    int server = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (server < 0) {
        g_run = false;
        writer.join();
        camera.join();
        return 1;
    }
    sockaddr_un addr {};
    addr.sun_family = AF_UNIX;
    std::snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", cfg.socket_path.c_str());
    if (bind(server, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0 || listen(server, 16) < 0) {
        std::cerr << "siro-eventd: bind/listen failed\n";
        g_run = false;
        writer.join();
        camera.join();
        ::close(server);
        return 1;
    }
    chmod(cfg.socket_path.c_str(), 0660);
    fcntl(server, F_SETFL, O_NONBLOCK);

    while (g_run) {
        pollfd pfd {server, POLLIN, 0};
        int pr = poll(&pfd, 1, 250);
        if (pr <= 0) {
            continue;
        }
        int client = accept(server, nullptr, nullptr);
        if (client < 0) {
            continue;
        }
        std::string buf;
        char tmp[4096];
        while (g_run) {
            ssize_t n = ::read(client, tmp, sizeof(tmp));
            if (n <= 0) {
                break;
            }
            buf.append(tmp, static_cast<std::size_t>(n));
            std::size_t pos;
            while ((pos = buf.find('\n')) != std::string::npos) {
                std::string line = buf.substr(0, pos);
                buf.erase(0, pos + 1);
                if (line.size() > 64 * 1024) {
                    log.add_drop();
                    continue;
                }
                std::string op;
                json_extract_string(line, "op", &op);
                if (op == "stats" || op == "flush" || op == "ping") {
                    std::string reply = stats_json(&log, &queue) + "\n";
                    ssize_t wrote = ::write(client, reply.data(), reply.size());
                    if (wrote < 0) {
                        break;
                    }
                    continue;
                }
                EventRecord rec = parse_event_line(line, cfg);
                if (!queue.push(std::move(rec))) {
                    log.add_drop();
                }
            }
        }
        ::close(client);
    }

    g_run = false;
    camera.join();
    writer.join();
    ::close(server);
    ::unlink(cfg.socket_path.c_str());
    return 0;
}

}  // namespace siro
