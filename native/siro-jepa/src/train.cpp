#include "jepa.hpp"

#include <chrono>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iostream>

namespace fs = std::filesystem;

namespace siro_jepa {

static torch::Tensor encode_frames(
    TinyEncoder& tiny,
    bool use_script,
    torch::jit::Module* script,
    const Dataset& data
) {
    std::vector<torch::Tensor> rows;
    torch::NoGradGuard guard;
    for (const auto& step : data.steps) {
        auto input = step.frame.unsqueeze(0);
        torch::Tensor out;
        if (use_script && script != nullptr) {
            out = script->forward({input}).toTensor().to(torch::kCPU);
        } else {
            out = tiny(input).to(torch::kCPU);
        }
        if (out.dim() > 2) {
            out = out.flatten(1);
        }
        if (out.size(1) != kFrameEmb) {
            auto padded = torch::zeros({1, kFrameEmb});
            int n = std::min(static_cast<int>(out.size(1)), kFrameEmb);
            padded.slice(1, 0, n) = out.slice(1, 0, n);
            out = padded;
        }
        rows.push_back(out.squeeze(0));
    }
    return torch::stack(rows);
}

static double mse_of(const torch::Tensor& pred, const torch::Tensor& target) {
    return torch::mse_loss(pred, target).item<double>();
}

static torch::Tensor feat_of(const Step& step) {
    if (step.action_feat.defined() && step.action_feat.numel() == kActionFeat) {
        return step.action_feat;
    }
    return torch::zeros({kActionFeat});
}

static torch::Tensor sensor_of(const Step& step) {
    if (step.sensor.defined() && step.sensor.numel() == kSensor) {
        return step.sensor;
    }
    return torch::zeros({kSensor});
}

EvalReport train_and_eval(const Dataset& data, const TrainConfig& cfg) {
    EvalReport report;
    if (data.steps.size() < 8) {
        return report;
    }
    auto device = pick_device();
    fs::create_directories(cfg.out_dir);
    int image_size = static_cast<int>(data.steps.front().frame.size(1));
    TinyEncoder tiny(image_size);
    tiny->eval();
    bool use_script = false;
    torch::jit::Module script;
    std::string encoder_path = cfg.encoder_path;
    if (!encoder_path.empty()) {
        try {
            script = load_encoder(encoder_path, torch::kCPU);
            use_script = true;
        } catch (const std::exception&) {
            torch::load(tiny, encoder_path);
            tiny->eval();
        }
    } else {
        save_tiny_encoder(cfg.out_dir + "/tiny_encoder.pt", image_size);
    }
    auto frames = encode_frames(tiny, use_script, use_script ? &script : nullptr, data);

    WorldModel model;
    model->to(device);
    report.predictor_params = model->predictor->param_count();

    std::vector<torch::Tensor> params;
    for (auto& p : model->parameters()) {
        params.push_back(p);
    }
    torch::optim::Adam opt(params, torch::optim::AdamOptions(cfg.lr));

    int n = static_cast<int>(data.steps.size()) - 1;
    for (int epoch = 0; epoch < cfg.epochs; ++epoch) {
        for (int i = 0; i < n; i += cfg.batch) {
            int b = std::min(cfg.batch, n - i);
            std::vector<torch::Tensor> states, nexts, actions, values;
            for (int j = 0; j < b; ++j) {
                auto ev = torch::tensor({data.steps[i + j].event_id}, torch::kLong);
                auto evn = torch::tensor({data.steps[i + j + 1].event_id}, torch::kLong);
                auto act = torch::tensor({data.steps[i + j].action_id}, torch::kLong);
                auto sens = sensor_of(data.steps[i + j]).unsqueeze(0).to(device);
                auto sensn = sensor_of(data.steps[i + j + 1]).unsqueeze(0).to(device);
                auto feat = feat_of(data.steps[i + j]).unsqueeze(0).to(device);
                states.push_back(model->encode_step(frames[i + j].unsqueeze(0).to(device), ev.to(device), sens));
                nexts.push_back(
                    model->encode_step(frames[i + j + 1].unsqueeze(0).to(device), evn.to(device), sensn)
                );
                actions.push_back(model->action_vec(act.to(device), feat));
                values.push_back(torch::tensor({data.steps[i + j].outcome}, device));
            }
            auto z = torch::cat(states, 0);
            auto z_next = torch::cat(nexts, 0);
            auto a = torch::cat(actions, 0);
            auto pred = model->predictor(z, a);
            auto loss_pred = torch::mse_loss(pred, z_next.detach());
            auto loss_sig = sigreg(z) + sigreg(pred);
            auto v = model->value(z, a).squeeze(1);
            auto loss_v = torch::mse_loss(v, torch::stack(values));
            auto loss = loss_pred + cfg.sigreg_lambda * loss_sig + 0.05 * loss_v;
            opt.zero_grad();
            loss.backward();
            opt.step();
        }
    }

    model->to(torch::kCPU);
    model->eval();
    std::vector<torch::Tensor> z_all, a_all, z_next_all;
    {
        torch::NoGradGuard encode_guard;
        for (int i = 0; i < n; ++i) {
            auto ev = torch::tensor({data.steps[i].event_id}, torch::kLong);
            auto evn = torch::tensor({data.steps[i + 1].event_id}, torch::kLong);
            auto act = torch::tensor({data.steps[i].action_id}, torch::kLong);
            z_all.push_back(model->encode_step(
                frames[i].unsqueeze(0), ev, sensor_of(data.steps[i]).unsqueeze(0)
            ));
            z_next_all.push_back(model->encode_step(
                frames[i + 1].unsqueeze(0), evn, sensor_of(data.steps[i + 1]).unsqueeze(0)
            ));
            a_all.push_back(model->action_vec(act, feat_of(data.steps[i]).unsqueeze(0)));
        }
    }
    auto z = torch::cat(z_all, 0).detach();
    auto zn = torch::cat(z_next_all, 0).detach();
    auto a = torch::cat(a_all, 0).detach();

    LinearPredictor linear;
    torch::optim::Adam lopt(linear->parameters(), torch::optim::AdamOptions(1e-2));
    for (int e = 0; e < 40; ++e) {
        auto pred = linear(z, a);
        auto loss = torch::mse_loss(pred, zn);
        lopt.zero_grad();
        loss.backward();
        lopt.step();
    }
    linear->eval();

    torch::NoGradGuard guard;
    report.copy_last = mse_of(z, zn);
    report.trained = mse_of(model->predictor(z, a), zn);

    Predictor random;
    random->eval();
    report.random_pred = mse_of(random(z, a), zn);
    report.linear = mse_of(linear(z, a), zn);

    auto err = (model->predictor(z, a) - zn).pow(2).mean(1);
    auto mean = err.mean();
    auto std = err.std().clamp_min(1e-6);
    auto zscore = (err - mean) / std;
    report.surprise_normal = zscore.mean().item<double>();
    int anomaly = -1;
    int lights = -1;
    int approach = -1;
    for (int i = 0; i < n; ++i) {
        int kind = data.steps[i + 1].anomaly;
        if (kind == 1 && anomaly < 0) {
            anomaly = i;
        } else if (kind == 2 && lights < 0) {
            lights = i;
        } else if (kind == 3 && approach < 0) {
            approach = i;
        }
    }
    report.surprise_anomaly = anomaly >= 0 ? zscore[anomaly].item<double>() : 0;
    report.surprise_lights = lights >= 0 ? zscore[lights].item<double>() : 0;
    report.surprise_approach = approach >= 0 ? zscore[approach].item<double>() : 0;

    // Shadow mode: score candidate motions; do not execute them.
    const char* candidates[] = {"idle", "wave", "nod", "look"};
    report.shadow_candidates = 4;
    std::ofstream shadow(cfg.out_dir + "/shadow_values.jsonl");
    for (int i = 0; i < n; ++i) {
        shadow << "{\"t\":" << i;
        for (const char* name : candidates) {
            int id = hash_bucket(name, kEventBuckets);
            auto feat = torch::zeros({1, kActionFeat});
            feat[0][0] = static_cast<float>(id) / static_cast<float>(kEventBuckets);
            auto avec = model->action_vec(torch::tensor({id}, torch::kLong), feat);
            auto score = model->value(z[i].unsqueeze(0), avec).item<double>();
            shadow << ",\"" << name << "\":" << score;
        }
        shadow << "}\n";
    }

    model->predictor->to(torch::kCPU);
    model->predictor->eval();
    // Batch-1 laptop inference is faster on one thread; extra threads add overhead.
    torch::set_num_threads(1);
    torch::InferenceMode infer;
    auto s0 = z[0].unsqueeze(0);
    auto a0 = a[0].unsqueeze(0);
    for (int i = 0; i < 50; ++i) {
        model->predictor(s0, a0);
    }
    auto t0 = std::chrono::steady_clock::now();
    const int reps = 400;
    for (int i = 0; i < reps; ++i) {
        model->predictor(s0, a0);
    }
    auto t1 = std::chrono::steady_clock::now();
    report.cpu_step_ms =
        std::chrono::duration<double, std::milli>(t1 - t0).count() / static_cast<double>(reps);

    model->predictor->eval();
    torch::save(model->predictor, cfg.out_dir + "/predictor.pt");
    torch::save(model, cfg.out_dir + "/world_model.pt");

    std::ofstream metrics(cfg.out_dir + "/metrics.json");
    metrics << "{\n"
            << "  \"copy_last\": " << report.copy_last << ",\n"
            << "  \"linear\": " << report.linear << ",\n"
            << "  \"random_pred\": " << report.random_pred << ",\n"
            << "  \"trained\": " << report.trained << ",\n"
            << "  \"surprise_normal\": " << report.surprise_normal << ",\n"
            << "  \"surprise_anomaly\": " << report.surprise_anomaly << ",\n"
            << "  \"surprise_lights\": " << report.surprise_lights << ",\n"
            << "  \"surprise_approach\": " << report.surprise_approach << ",\n"
            << "  \"cpu_step_ms\": " << report.cpu_step_ms << ",\n"
            << "  \"predictor_params\": " << report.predictor_params << ",\n"
            << "  \"shadow_candidates\": " << report.shadow_candidates << "\n"
            << "}\n";
    return report;
}

}  // namespace siro_jepa
