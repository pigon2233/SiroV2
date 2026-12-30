#include "eventd.hpp"

#include <cassert>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>

namespace fs = std::filesystem;

static int g_fails = 0;

#define CHECK(cond)                                                                          \
    do {                                                                                     \
        if (!(cond)) {                                                                       \
            std::cerr << "CHECK failed: " #cond << " at " << __FILE__ << ":" << __LINE__     \
                      << "\n";                                                               \
            ++g_fails;                                                                       \
        }                                                                                    \
    } while (0)

int main() {
    using namespace siro;

    std::string escaped = json_escape("a\"b\\c\n");
    CHECK(escaped.find("\\\"") != std::string::npos);

    std::string json =
        "{\"op\":\"event\",\"type\":\"dialogue.user.v1\",\"source\":\"gateway.hub\","
        "\"session_id\":\"s1\",\"intent_id\":null,\"payload\":{\"text\":\"hi\",\"n\":1}}";
    std::string type;
    std::string source;
    std::string payload;
    CHECK(json_extract_string(json, "type", &type) && type == "dialogue.user.v1");
    CHECK(json_extract_string(json, "source", &source) && source == "gateway.hub");
    CHECK(json_extract_raw(json, "payload", &payload) && payload.find("\"text\":\"hi\"") != std::string::npos);
    std::string intent;
    CHECK(json_extract_string(json, "intent_id", &intent) && intent.empty());

    fs::path dir = fs::temp_directory_path() / ("siro-eventd-test-" + new_id());
    fs::create_directories(dir);
    Config cfg;
    cfg.data_dir = dir.string();
    cfg.session_id = "sess-test";
    cfg.max_file_bytes = 400;
    cfg.max_total_bytes = 1200;
    EventLog log(cfg);
    CHECK(log.open());
    for (int i = 0; i < 20; ++i) {
        EventRecord rec;
        rec.type = "test.tick.v1";
        rec.source = "unit";
        rec.session_id = "sess-test";
        rec.payload_json = "{\"i\":" + std::to_string(i) + ",\"pad\":\"xxxxxxxxxxxxxxxxxxxxxxxx\"}";
        CHECK(log.append(rec));
    }
    CHECK(log.written() == 20);
    int files = 0;
    bool saw_schema = false;
    bool saw_mono = false;
    bool saw_intent = false;
    for (auto& entry : fs::directory_iterator(dir / "events")) {
        if (entry.path().extension() == ".jsonl") {
            ++files;
            std::ifstream in(entry.path());
            std::string line;
            while (std::getline(in, line)) {
                if (line.find("\"schema_version\":1") != std::string::npos) {
                    saw_schema = true;
                }
                if (line.find("\"mono_ns\":") != std::string::npos) {
                    saw_mono = true;
                }
                if (line.find("\"intent_id\":null") != std::string::npos) {
                    saw_intent = true;
                }
            }
        }
    }
    CHECK(files >= 2);
    CHECK(saw_schema && saw_mono && saw_intent);

    Frame frame = synth_frame(320, 240, 7);
    Frame small = downscale(frame, 160);
    CHECK(small.width == 160);
    std::vector<std::uint8_t> jpeg;
    CHECK(encode_jpeg(small, 70, &jpeg));
    CHECK(jpeg.size() > 100);
    Frame decoded;
    CHECK(decode_jpeg(jpeg.data(), jpeg.size(), &decoded));
    CHECK(decoded.width == 160 && decoded.height == 120);

    cfg.camera_source = "synth";
    Camera synth(cfg);
    Frame captured;
    CHECK(synth.capture(&captured));
    CHECK(captured.width == 320);

    fs::remove_all(dir);
    if (g_fails) {
        std::cerr << g_fails << " checks failed\n";
        return 1;
    }
    std::cout << "native eventd tests passed\n";
    return 0;
}
