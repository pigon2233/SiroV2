#include "jepa.hpp"

#include <iostream>
#include <string>

static void usage() {
    std::cerr << "siro-jepa synth --out DIR [--steps N]\n"
              << "siro-jepa train --dataset DIR --out DIR [--encoder PATH] [--epochs N]\n"
              << "siro-jepa eval --dataset DIR --out DIR\n";
}

int main(int argc, char** argv) {
    if (argc < 2) {
        usage();
        return 2;
    }
    std::string cmd = argv[1];
    std::string dataset;
    std::string out = "jepa-out";
    std::string encoder;
    int epochs = 8;
    int steps = 64;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--dataset" && i + 1 < argc) {
            dataset = argv[++i];
        } else if (arg == "--out" && i + 1 < argc) {
            out = argv[++i];
        } else if (arg == "--encoder" && i + 1 < argc) {
            encoder = argv[++i];
        } else if (arg == "--epochs" && i + 1 < argc) {
            epochs = std::stoi(argv[++i]);
        } else if (arg == "--steps" && i + 1 < argc) {
            steps = std::stoi(argv[++i]);
        }
    }
    if (cmd == "synth") {
        siro_jepa::write_synthetic_dataset(out, steps, 32, steps / 2);
        std::cout << "wrote synthetic dataset to " << out << "\n";
        return 0;
    }
    if (dataset.empty()) {
        usage();
        return 2;
    }
    torch::set_num_threads(1);
    auto data = siro_jepa::load_dataset(dataset, 32);
    siro_jepa::TrainConfig cfg;
    cfg.epochs = epochs;
    cfg.encoder_path = encoder;
    cfg.out_dir = out;
    auto report = siro_jepa::train_and_eval(data, cfg);
    std::cout << "params=" << report.predictor_params << " copy_last=" << report.copy_last
              << " linear=" << report.linear << " random=" << report.random_pred
              << " trained=" << report.trained << " surprise_anomaly=" << report.surprise_anomaly
              << " lights=" << report.surprise_lights << " approach=" << report.surprise_approach
              << " cpu_ms=" << report.cpu_step_ms << "\n";
    return 0;
}
