#pragma once

#include "nn.hpp"

#include <cstdint>
#include <string>
#include <vector>

namespace siro_jepa {

constexpr int kLatent = 256;
constexpr int kAction = 64;
constexpr int kFrameEmb = 128;
constexpr int kEventBuckets = 256;
constexpr int kSensor = 24;
constexpr int kActionFeat = 16;
constexpr int kHidden = 1024;
constexpr int kUtter = 16;
constexpr int kHandlers = 2;
constexpr int kDecideHidden = 64;

struct Step {
    std::vector<float> frame;  // [3*H*W]
    std::vector<float> sensor;
    std::vector<float> action_feat;
    int event_id = 0;
    int action_id = 0;
    float outcome = 0.f;
    int anomaly = 0;
    int route_label = 0;  // 0 local, 1 claude
    float route_reward = 0.f;
    std::vector<float> utterance;
};

struct Dataset {
    int image_size = 32;
    std::vector<Step> steps;
};

Dataset load_dataset(const std::string& dir, int image_size);
Dataset make_synthetic(int steps, int image_size, int anomaly_at);
bool write_synthetic_dataset(const std::string& dir, int steps, int image_size, int anomaly_at);
int hash_bucket(const std::string& text, int buckets);

struct Encoder {
    Conv2d conv1, conv2;
    Linear frame_fc;
    Linear sensor1, sensor2;
    Embedding events;
    Linear event_fc;
    Linear fuse;
    int image_size = 32;
    Tensor frames, c1_pre, c1, c2_pre, c2, flat, f_pre, f;
    Tensor sensors, s1_pre, s1, s2_pre, s2;
    Tensor e_emb, e, cat, fused, z;
    Encoder() = default;
    Encoder(int image_size_, std::uint32_t* rng);
    Tensor forward(const Tensor& frames, const std::vector<int>& event_ids, const Tensor& sensors);
    void backward(const Tensor& grad_z);
    void zero_grad();
    void add_params(AdamW* opt);
    std::int64_t param_count() const;
    void ema_from(const Encoder& src, float tau);
    void copy_from(const Encoder& src);
    std::vector<Tensor*> tensors();
};

struct Predictor {
    Linear in, h1, h2, h3, out;
    Tensor x, a1, a2, a3;
    Predictor() = default;
    explicit Predictor(std::uint32_t* rng);
    Tensor forward(const Tensor& state, const Tensor& action);
    void backward(const Tensor& grad_out, Tensor* grad_state, Tensor* grad_action);
    void zero_grad();
    void add_params(AdamW* opt);
    std::int64_t param_count() const;
    std::vector<Tensor*> tensors();
};

struct ActionEncoder {
    Embedding ids;
    Linear feat;
    Linear fuse;
    ActionEncoder() = default;
    explicit ActionEncoder(std::uint32_t* rng);
    Tensor forward(const std::vector<int>& action_ids, const Tensor& feat_in);
    void backward(const Tensor& grad_out);
    void zero_grad();
    void add_params(AdamW* opt);
};

struct ValueHead {
    Linear h, out;
    Tensor hidden;
    ValueHead() = default;
    explicit ValueHead(std::uint32_t* rng);
    Tensor forward(const Tensor& state, const Tensor& action);
    void backward(const Tensor& grad_out);
    void zero_grad();
    void add_params(AdamW* opt);
};

struct DecisionHead {
    Linear h, out;
    Tensor hidden;
    DecisionHead() = default;
    explicit DecisionHead(std::uint32_t* rng);
    Tensor forward(const Tensor& latent, const Tensor& surprise, const Tensor& utter);
    void backward(const Tensor& grad_out);
    void zero_grad();
    void add_params(AdamW* opt);
    std::vector<Tensor*> tensors();
};

struct WorldModel {
    Encoder online;
    Encoder target;
    Predictor predictor;
    ActionEncoder action;
    ValueHead value;
    DecisionHead decide;
    WorldModel() = default;
    WorldModel(int image_size, std::uint32_t* rng);
    void ema_update(float tau);
    void zero_grad();
    void add_params(AdamW* opt);
    bool save(const std::string& dir) const;
    bool load(const std::string& dir);
};

struct TrainConfig {
    int epochs = 8;
    int batch = 16;
    float lr = 1e-3f;
    float vicreg_lambda = 0.1f;
    float ema = 0.99f;
    std::string out_dir;
};

struct EvalReport {
    double copy_last = 0;
    double linear = 0;
    double random_pred = 0;
    double trained = 0;
    double surprise_normal = 0;
    double surprise_anomaly = 0;
    double surprise_lights = 0;
    double surprise_approach = 0;
    double cpu_step_ms = 0;
    std::int64_t predictor_params = 0;
    std::int64_t total_params = 0;
    int shadow_candidates = 0;
    double route_accuracy = 0;
    double route_ece = 0;
    double route_heldout = 0;
};

EvalReport train_and_eval(const Dataset& data, const TrainConfig& cfg);
bool run_grad_checks();

}  // namespace siro_jepa
