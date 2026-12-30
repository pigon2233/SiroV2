#include "jepa.hpp"

#include <filesystem>
#include <iostream>

namespace fs = std::filesystem;

static int fail(const char* msg) {
    std::cerr << "FAIL: " << msg << "\n";
    return 1;
}

int main() {
    using namespace siro_jepa;
    auto dir = (fs::temp_directory_path() / "siro-jepa-test").string();
    fs::remove_all(dir);
    write_synthetic_dataset(dir, 48, 32, 24);
    auto data = load_dataset(dir, 32);
    if (data.steps.size() != 48) {
        return fail("dataset size");
    }
    if (data.steps.front().sensor.size(0) != kSensor) {
        return fail("sensor width");
    }
    if (data.steps.front().action_feat.size(0) != kActionFeat) {
        return fail("action feature width");
    }

    TrainConfig cfg;
    cfg.epochs = 8;
    cfg.batch = 16;
    cfg.out_dir = dir + "/out";
    auto report = train_and_eval(data, cfg);
    std::cout << "params=" << report.predictor_params << "\n"
              << "copy_last=" << report.copy_last << " linear=" << report.linear
              << " random=" << report.random_pred << " trained=" << report.trained << "\n"
              << "surprise_anomaly=" << report.surprise_anomaly
              << " lights=" << report.surprise_lights << " approach=" << report.surprise_approach
              << " cpu_ms=" << report.cpu_step_ms << "\n";

    if (report.predictor_params < 5'000'000 || report.predictor_params > 15'000'000) {
        return fail("predictor param count");
    }
    if (!(report.trained < report.random_pred)) {
        return fail("trained vs random");
    }
    if (!(report.trained < report.copy_last)) {
        return fail("trained vs copy-last");
    }
    if (!(report.surprise_anomaly > 1.0)) {
        return fail("visual surprise");
    }
    if (!(report.surprise_lights > 0.8)) {
        return fail("lights-off surprise");
    }
    if (!(report.surprise_approach > 0.8)) {
        return fail("approach surprise");
    }
    if (!(report.cpu_step_ms < 5.0)) {
        return fail("cpu step latency");
    }
    if (report.shadow_candidates != 4) {
        return fail("shadow candidates");
    }
    if (!fs::exists(cfg.out_dir + "/predictor.pt") || !fs::exists(cfg.out_dir + "/shadow_values.jsonl")) {
        return fail("export files");
    }
    Predictor loaded;
    torch::load(loaded, cfg.out_dir + "/predictor.pt");
    loaded->eval();
    auto z = torch::zeros({1, kLatent});
    auto a = torch::zeros({1, kAction});
    auto y = loaded(z, a);
    if (y.size(1) != kLatent) {
        return fail("loaded predictor shape");
    }
    std::cout << "siro-jepa tests passed\n";
    return 0;
}
