#include "jepa.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <utility>

namespace fs = std::filesystem;

namespace siro_jepa {

static Tensor frames_batch(const Dataset& data, int start, int batch) {
    int size = data.image_size;
    Tensor t({batch, 3, size, size});
    int n = 3 * size * size;
    for (int b = 0; b < batch; ++b) {
        const auto& frame = data.steps[static_cast<std::size_t>(start + b)].frame;
        for (int i = 0; i < n; ++i) {
            t.data[static_cast<std::size_t>(b * n + i)] = frame[static_cast<std::size_t>(i)];
        }
    }
    return t;
}

static Tensor sensors_batch(const Dataset& data, int start, int batch) {
    Tensor t({batch, kSensor});
    for (int b = 0; b < batch; ++b) {
        const auto& s = data.steps[static_cast<std::size_t>(start + b)].sensor;
        for (int i = 0; i < kSensor; ++i) {
            t.data[static_cast<std::size_t>(b * kSensor + i)] = i < static_cast<int>(s.size()) ? s[static_cast<std::size_t>(i)] : 0.f;
        }
    }
    return t;
}

static Tensor feat_batch(const Dataset& data, int start, int batch) {
    Tensor t({batch, kActionFeat});
    for (int b = 0; b < batch; ++b) {
        const auto& s = data.steps[static_cast<std::size_t>(start + b)].action_feat;
        for (int i = 0; i < kActionFeat; ++i) {
            t.data[static_cast<std::size_t>(b * kActionFeat + i)] =
                i < static_cast<int>(s.size()) ? s[static_cast<std::size_t>(i)] : 0.f;
        }
    }
    return t;
}

static std::vector<int> ids_batch(const Dataset& data, int start, int batch, bool action) {
    std::vector<int> ids(static_cast<std::size_t>(batch));
    for (int b = 0; b < batch; ++b) {
        ids[static_cast<std::size_t>(b)] =
            action ? data.steps[static_cast<std::size_t>(start + b)].action_id
                   : data.steps[static_cast<std::size_t>(start + b)].event_id;
    }
    return ids;
}

static double mse_rows(const Tensor& a, const Tensor& b) {
    return mse_loss(a, b);
}

bool run_grad_checks() {
    std::uint32_t rng = 7;
    Linear lin(4, 3, &rng);
    Tensor x = randn({2, 4}, 0.3f, &rng);
    Tensor y = lin.forward(x);
    Tensor target = randn({2, 3}, 0.3f, &rng);
    Tensor gy;
    mse_backward(y, target, &gy);
    lin.zero_grad();
    lin.backward(gy);
    const float eps = 1e-3f;
    float max_rel = 0.f;
    for (int i = 0; i < lin.weight.numel(); ++i) {
        float orig = lin.weight.data[static_cast<std::size_t>(i)];
        lin.weight.data[static_cast<std::size_t>(i)] = orig + eps;
        float lp = mse_loss(lin.forward(x), target);
        lin.weight.data[static_cast<std::size_t>(i)] = orig - eps;
        float lm = mse_loss(lin.forward(x), target);
        lin.weight.data[static_cast<std::size_t>(i)] = orig;
        float num = (lp - lm) / (2.f * eps);
        float ana = lin.weight.grad[static_cast<std::size_t>(i)];
        float rel = std::fabs(num - ana) / (1e-4f + std::fabs(num) + std::fabs(ana));
        max_rel = std::max(max_rel, rel);
    }
    if (max_rel > 0.05f) {
        std::cerr << "linear grad check failed rel=" << max_rel << "\n";
        return false;
    }

    Conv2d conv(2, 3, 3, 1, &rng);
    Tensor img = randn({1, 2, 6, 6}, 0.2f, &rng);
    Tensor cy = conv.forward(img);
    Tensor ct = randn(cy.shape, 0.2f, &rng);
    Tensor cg;
    mse_backward(cy, ct, &cg);
    conv.zero_grad();
    conv.backward(cg);
    max_rel = 0.f;
    for (int i = 0; i < conv.weight.numel(); ++i) {
        float orig = conv.weight.data[static_cast<std::size_t>(i)];
        conv.weight.data[static_cast<std::size_t>(i)] = orig + eps;
        float lp = mse_loss(conv.forward(img), ct);
        conv.weight.data[static_cast<std::size_t>(i)] = orig - eps;
        float lm = mse_loss(conv.forward(img), ct);
        conv.weight.data[static_cast<std::size_t>(i)] = orig;
        float num = (lp - lm) / (2.f * eps);
        float ana = conv.weight.grad[static_cast<std::size_t>(i)];
        float rel = std::fabs(num - ana) / (1e-4f + std::fabs(num) + std::fabs(ana));
        max_rel = std::max(max_rel, rel);
    }
    if (max_rel > 0.08f) {
        std::cerr << "conv grad check failed rel=" << max_rel << "\n";
        return false;
    }
    return true;
}

EvalReport train_and_eval(const Dataset& data, const TrainConfig& cfg) {
    EvalReport report;
    if (data.steps.size() < 8) {
        return report;
    }
    fs::create_directories(cfg.out_dir);
    std::uint32_t rng = 42;
    WorldModel model(data.image_size, &rng);
    report.predictor_params = model.predictor.param_count();
    report.total_params = model.online.param_count() + model.predictor.param_count();

    AdamW opt;
    opt.lr = cfg.lr;
    model.add_params(&opt);

    int n = static_cast<int>(data.steps.size()) - 1;
    std::vector<int> train_idx;
    train_idx.reserve(static_cast<std::size_t>(n));
    for (int i = 0; i < n; ++i) {
        int kind = data.steps[static_cast<std::size_t>(i + 1)].anomaly;
        // Hold out rare lights-off / approach / visual jumps so surprise eval
        // measures events the predictor was not trained to memorize.
        if (kind == 1 || kind == 2 || kind == 3) {
            continue;
        }
        train_idx.push_back(i);
    }
    auto gather_frames = [&](const std::vector<int>& idx, int start, int batch, int offset) {
        int size = data.image_size;
        Tensor t({batch, 3, size, size});
        int width = 3 * size * size;
        for (int b = 0; b < batch; ++b) {
            const auto& frame = data.steps[static_cast<std::size_t>(idx[static_cast<std::size_t>(start + b)] + offset)].frame;
            for (int i = 0; i < width; ++i) {
                t.data[static_cast<std::size_t>(b * width + i)] = frame[static_cast<std::size_t>(i)];
            }
        }
        return t;
    };
    auto gather_sensors = [&](const std::vector<int>& idx, int start, int batch, int offset) {
        Tensor t({batch, kSensor});
        for (int b = 0; b < batch; ++b) {
            const auto& s = data.steps[static_cast<std::size_t>(idx[static_cast<std::size_t>(start + b)] + offset)].sensor;
            for (int i = 0; i < kSensor; ++i) {
                t.data[static_cast<std::size_t>(b * kSensor + i)] =
                    i < static_cast<int>(s.size()) ? s[static_cast<std::size_t>(i)] : 0.f;
            }
        }
        return t;
    };
    auto gather_feats = [&](const std::vector<int>& idx, int start, int batch) {
        Tensor t({batch, kActionFeat});
        for (int b = 0; b < batch; ++b) {
            const auto& s = data.steps[static_cast<std::size_t>(idx[static_cast<std::size_t>(start + b)])].action_feat;
            for (int i = 0; i < kActionFeat; ++i) {
                t.data[static_cast<std::size_t>(b * kActionFeat + i)] =
                    i < static_cast<int>(s.size()) ? s[static_cast<std::size_t>(i)] : 0.f;
            }
        }
        return t;
    };
    auto gather_ids = [&](const std::vector<int>& idx, int start, int batch, int offset, bool action) {
        std::vector<int> ids(static_cast<std::size_t>(batch));
        for (int b = 0; b < batch; ++b) {
            const auto& step = data.steps[static_cast<std::size_t>(idx[static_cast<std::size_t>(start + b)] + offset)];
            ids[static_cast<std::size_t>(b)] = action ? step.action_id : step.event_id;
        }
        return ids;
    };
    const int n_train = static_cast<int>(train_idx.size());
    for (int epoch = 0; epoch < cfg.epochs; ++epoch) {
        for (int i = 0; i < n_train; i += cfg.batch) {
            int b = std::min(cfg.batch, n_train - i);
            Tensor frames = gather_frames(train_idx, i, b, 0);
            Tensor next_frames = gather_frames(train_idx, i, b, 1);
            Tensor sensors = gather_sensors(train_idx, i, b, 0);
            Tensor next_sensors = gather_sensors(train_idx, i, b, 1);
            Tensor feats = gather_feats(train_idx, i, b);
            auto ev = gather_ids(train_idx, i, b, 0, false);
            auto evn = gather_ids(train_idx, i, b, 1, false);
            auto act_ids = gather_ids(train_idx, i, b, 0, true);

            Tensor z = model.online.forward(frames, ev, sensors);
            Tensor z_next = model.target.forward(next_frames, evn, next_sensors);
            Tensor a = model.action.forward(act_ids, feats);
            Tensor pred = model.predictor.forward(z, a);
            Tensor value = model.value.forward(z, a);

            Tensor gpred;
            mse_backward(pred, z_next, &gpred);
            Tensor gz_vic({b, kLatent});
            vicreg_backward(z, 1.f, 0.04f, &gz_vic);

            Tensor gv({b, 1});
            gv.grad.assign(static_cast<std::size_t>(b), 0.f);
            for (int j = 0; j < b; ++j) {
                float target = data.steps[static_cast<std::size_t>(train_idx[static_cast<std::size_t>(i + j)])].outcome;
                gv.grad[static_cast<std::size_t>(j)] = 2.f * (value.data[static_cast<std::size_t>(j)] - target) / static_cast<float>(b);
            }

            model.zero_grad();
            Tensor gs, ga;
            model.predictor.backward(gpred, &gs, &ga);
            model.value.backward(gv);
            // action encoder backward from predictor action grad; tanh handled approximately by passing ga
            Tensor ga_tanh = a;
            ga_tanh.grad = ga.grad;
            Tensor gfuse = model.action.fuse.forward(model.action.fuse.input);
            // apply tanh derivative using stored action output
            Tensor gact_in = a;
            tanh_backward(a, ga_tanh, &gact_in);
            model.action.backward(gact_in);

            Tensor gz = z;
            gz.grad.assign(z.data.size(), 0.f);
            for (std::size_t k = 0; k < z.data.size(); ++k) {
                gz.grad[k] = gs.grad[k] + cfg.vicreg_lambda * gz_vic.grad[k];
            }
            model.online.backward(gz);
            opt.step_once();
            model.ema_update(cfg.ema);
        }
    }

    // Encode all steps with the target encoder for eval.
    std::vector<Tensor> z_all, zn_all, a_all;
    for (int i = 0; i < n; ++i) {
        Tensor frames = frames_batch(data, i, 1);
        Tensor next_frames = frames_batch(data, i + 1, 1);
        Tensor sensors = sensors_batch(data, i, 1);
        Tensor next_sensors = sensors_batch(data, i + 1, 1);
        Tensor feats = feat_batch(data, i, 1);
        z_all.push_back(model.online.forward(frames, ids_batch(data, i, 1, false), sensors));
        zn_all.push_back(model.target.forward(next_frames, ids_batch(data, i + 1, 1, false), next_sensors));
        a_all.push_back(model.action.forward(ids_batch(data, i, 1, true), feats));
    }
    Tensor z({n, kLatent});
    Tensor zn({n, kLatent});
    Tensor a({n, kAction});
    for (int i = 0; i < n; ++i) {
        for (int d = 0; d < kLatent; ++d) {
            z.data[static_cast<std::size_t>(i * kLatent + d)] = z_all[static_cast<std::size_t>(i)].data[static_cast<std::size_t>(d)];
            zn.data[static_cast<std::size_t>(i * kLatent + d)] = zn_all[static_cast<std::size_t>(i)].data[static_cast<std::size_t>(d)];
        }
        for (int d = 0; d < kAction; ++d) {
            a.data[static_cast<std::size_t>(i * kAction + d)] = a_all[static_cast<std::size_t>(i)].data[static_cast<std::size_t>(d)];
        }
    }

    report.copy_last = mse_rows(z, zn);
    Tensor trained_pred = model.predictor.forward(z, a);
    report.trained = mse_rows(trained_pred, zn);

    std::uint32_t rng2 = 99;
    Predictor random( &rng2);
    report.random_pred = mse_rows(random.forward(z, a), zn);

    Linear linear(kLatent + kAction, kLatent, &rng2);
    AdamW lopt;
    lopt.lr = 1e-2f;
    lopt.add(&linear.weight);
    lopt.add(&linear.bias);
    Tensor cat = concat_cols(z, a);
    for (int e = 0; e < 80; ++e) {
        Tensor lp = linear.forward(cat);
        Tensor lg;
        mse_backward(lp, zn, &lg);
        lopt.zero_grad();
        linear.backward(lg);
        lopt.step_once();
    }
    report.linear = mse_rows(linear.forward(cat), zn);

    std::vector<double> err(static_cast<std::size_t>(n), 0.0);
    double mean = 0;
    for (int i = 0; i < n; ++i) {
        double s = 0;
        for (int d = 0; d < kLatent; ++d) {
            double diff = trained_pred.data[static_cast<std::size_t>(i * kLatent + d)] -
                          zn.data[static_cast<std::size_t>(i * kLatent + d)];
            s += diff * diff;
        }
        err[static_cast<std::size_t>(i)] = s / kLatent;
        mean += err[static_cast<std::size_t>(i)];
    }
    mean /= n;
    std::vector<double> ordered = err;
    std::sort(ordered.begin(), ordered.end());
    double median = ordered[static_cast<std::size_t>(n / 2)];
    std::vector<double> abs_dev(static_cast<std::size_t>(n));
    for (int i = 0; i < n; ++i) {
        abs_dev[static_cast<std::size_t>(i)] = std::fabs(err[static_cast<std::size_t>(i)] - median);
    }
    std::sort(abs_dev.begin(), abs_dev.end());
    double mad = abs_dev[static_cast<std::size_t>(n / 2)];
    double std = std::max(1.4826 * mad, 1e-12);
    auto zscore = [&](int idx) { return idx >= 0 ? (err[static_cast<std::size_t>(idx)] - median) / std : 0.0; };
    int anomaly = -1, lights = -1, approach = -1;
    double normal_sum = 0;
    for (int i = 0; i < n; ++i) {
        int kind = data.steps[static_cast<std::size_t>(i + 1)].anomaly;
        if (kind == 1 && anomaly < 0) {
            anomaly = i;
        } else if (kind == 2 && lights < 0) {
            lights = i;
        } else if (kind == 3 && approach < 0) {
            approach = i;
        }
        normal_sum += (err[static_cast<std::size_t>(i)] - mean) / std;
    }
    report.surprise_normal = normal_sum / n;
    report.surprise_anomaly = zscore(anomaly);
    report.surprise_lights = zscore(lights);
    report.surprise_approach = zscore(approach);

    const char* candidates[] = {"idle", "wave", "nod", "look"};
    report.shadow_candidates = 4;
    std::ofstream shadow(cfg.out_dir + "/shadow_values.jsonl");
    for (int i = 0; i < n; ++i) {
        shadow << "{\"t\":" << i;
        Tensor zi({1, kLatent});
        for (int d = 0; d < kLatent; ++d) {
            zi.data[static_cast<std::size_t>(d)] = z.data[static_cast<std::size_t>(i * kLatent + d)];
        }
        for (const char* name : candidates) {
            int id = hash_bucket(name, kEventBuckets);
            Tensor feat({1, kActionFeat});
            feat.data[0] = static_cast<float>(id) / static_cast<float>(kEventBuckets);
            Tensor avec = model.action.forward({id}, feat);
            Tensor score = model.value.forward(zi, avec);
            shadow << ",\"" << name << "\":" << score.data[0];
        }
        shadow << "}\n";
    }

    Tensor s0({1, kLatent});
    Tensor a0({1, kAction});
    for (int d = 0; d < kLatent; ++d) {
        s0.data[static_cast<std::size_t>(d)] = z.data[static_cast<std::size_t>(d)];
    }
    for (int d = 0; d < kAction; ++d) {
        a0.data[static_cast<std::size_t>(d)] = a.data[static_cast<std::size_t>(d)];
    }
    for (int i = 0; i < 20; ++i) {
        model.predictor.forward(s0, a0);
    }
    auto t0 = std::chrono::steady_clock::now();
    const int reps = 200;
    for (int i = 0; i < reps; ++i) {
        model.predictor.forward(s0, a0);
    }
    auto t1 = std::chrono::steady_clock::now();
    report.cpu_step_ms = std::chrono::duration<double, std::milli>(t1 - t0).count() / reps;

    // Decision head: imitate router labels, then outcome-weighted updates.
    AdamW dopt;
    dopt.lr = 2e-3f;
    model.decide.add_params(&dopt);
    int split = std::max(4, (n * 3) / 4);
    auto train_decide = [&](int begin, int end, bool outcome_weighted) {
        for (int i = begin; i < end; ++i) {
            Tensor zi({1, kLatent});
            for (int d = 0; d < kLatent; ++d) {
                zi.data[static_cast<std::size_t>(d)] = z.data[static_cast<std::size_t>(i * kLatent + d)];
            }
            Tensor surprise({1, 1});
            surprise.data[0] = static_cast<float>((err[static_cast<std::size_t>(i)] - mean) / std);
            Tensor utter({1, kUtter});
            const auto& uf = data.steps[static_cast<std::size_t>(i)].utterance;
            for (int d = 0; d < kUtter; ++d) {
                utter.data[static_cast<std::size_t>(d)] = d < static_cast<int>(uf.size()) ? uf[static_cast<std::size_t>(d)] : 0.f;
            }
            Tensor logits = model.decide.forward(zi, surprise, utter);
            float m = std::max(logits.data[0], logits.data[1]);
            float e0 = std::exp(logits.data[0] - m);
            float e1 = std::exp(logits.data[1] - m);
            float p0 = e0 / (e0 + e1);
            float p1 = e1 / (e0 + e1);
            int label = data.steps[static_cast<std::size_t>(i)].route_label;
            float weight = 1.f;
            if (outcome_weighted) {
                weight = std::max(0.1f, data.steps[static_cast<std::size_t>(i)].route_reward);
            }
            Tensor g({1, 2});
            g.grad = {weight * (p0 - (label == 0 ? 1.f : 0.f)), weight * (p1 - (label == 1 ? 1.f : 0.f))};
            model.decide.zero_grad();
            model.decide.backward(g);
            dopt.step_once();
        }
    };
    for (int e = 0; e < 12; ++e) {
        train_decide(0, split, false);
    }
    for (int e = 0; e < 6; ++e) {
        train_decide(0, split, true);
    }
    auto eval_route = [&](int begin, int end) {
        int correct = 0;
        int total = 0;
        double ece = 0;
        for (int i = begin; i < end; ++i) {
            Tensor zi({1, kLatent});
            for (int d = 0; d < kLatent; ++d) {
                zi.data[static_cast<std::size_t>(d)] = z.data[static_cast<std::size_t>(i * kLatent + d)];
            }
            Tensor surprise({1, 1});
            surprise.data[0] = static_cast<float>((err[static_cast<std::size_t>(i)] - mean) / std);
            Tensor utter({1, kUtter});
            const auto& uf = data.steps[static_cast<std::size_t>(i)].utterance;
            for (int d = 0; d < kUtter; ++d) {
                utter.data[static_cast<std::size_t>(d)] = d < static_cast<int>(uf.size()) ? uf[static_cast<std::size_t>(d)] : 0.f;
            }
            Tensor logits = model.decide.forward(zi, surprise, utter);
            int pred = logits.data[1] > logits.data[0] ? 1 : 0;
            float m = std::max(logits.data[0], logits.data[1]);
            float e0 = std::exp(logits.data[0] - m);
            float e1 = std::exp(logits.data[1] - m);
            float conf = std::max(e0, e1) / (e0 + e1);
            int label = data.steps[static_cast<std::size_t>(i)].route_label;
            correct += pred == label ? 1 : 0;
            ece += std::fabs(conf - (pred == label ? 1.f : 0.f));
            ++total;
        }
        return std::pair<double, double>{
            total ? static_cast<double>(correct) / total : 0.0,
            total ? ece / total : 0.0,
        };
    };
    auto train_metrics = eval_route(0, split);
    auto held = eval_route(split, n);
    report.route_accuracy = train_metrics.first;
    report.route_ece = held.second;
    report.route_heldout = held.first;

    model.save(cfg.out_dir);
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
            << "  \"total_params\": " << report.total_params << ",\n"
            << "  \"shadow_candidates\": " << report.shadow_candidates << ",\n"
            << "  \"route_accuracy\": " << report.route_accuracy << ",\n"
            << "  \"route_heldout\": " << report.route_heldout << ",\n"
            << "  \"route_ece\": " << report.route_ece << "\n"
            << "}\n";
    return report;
}

}  // namespace siro_jepa
