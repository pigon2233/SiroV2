#pragma once

#include <torch/script.h>
#include <torch/torch.h>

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

struct FrameRow {
    std::int64_t mono_ns = 0;
    std::string path;
};

struct EventRow {
    std::int64_t mono_ns = 0;
    std::string type;
    std::string source;
    std::string raw;
};

struct Step {
    torch::Tensor frame;        // [3,H,W] float 0-1
    torch::Tensor sensor;       // [kSensor]
    torch::Tensor action_feat;  // [kActionFeat]
    int event_id = 0;
    int action_id = 0;
    float outcome = 0.f;
    int anomaly = 0;  // 1 visual, 2 lights-off, 3 approach, 4 motion-reaction
};

struct Dataset {
    std::vector<Step> steps;
};

Dataset load_dataset(const std::string& dir, int image_size);
Dataset make_synthetic(int steps, int image_size, int anomaly_at);
bool write_synthetic_dataset(const std::string& dir, int steps, int image_size, int anomaly_at);

int hash_bucket(const std::string& text, int buckets);

struct TinyEncoderImpl : torch::nn::Module {
    torch::nn::Conv2d conv1{nullptr}, conv2{nullptr};
    torch::nn::Linear fc{nullptr};
    explicit TinyEncoderImpl(int image_size);
    torch::Tensor forward(torch::Tensor x);
};
TORCH_MODULE(TinyEncoder);

struct SensorEncoderImpl : torch::nn::Module {
    torch::nn::Linear fc1{nullptr}, fc2{nullptr};
    SensorEncoderImpl();
    torch::Tensor forward(torch::Tensor x);
};
TORCH_MODULE(SensorEncoder);

struct ActionEncoderImpl : torch::nn::Module {
    torch::nn::Embedding ids{nullptr};
    torch::nn::Linear feat{nullptr};
    torch::nn::Linear fuse{nullptr};
    ActionEncoderImpl();
    torch::Tensor forward(torch::Tensor action_id, torch::Tensor feat);
};
TORCH_MODULE(ActionEncoder);

struct PredictorImpl : torch::nn::Module {
    torch::nn::Linear input{nullptr}, h1{nullptr}, h2{nullptr}, h3{nullptr}, h4{nullptr}, output{nullptr};
    PredictorImpl();
    torch::Tensor forward(torch::Tensor state, torch::Tensor action);
    std::int64_t param_count() const;
};
TORCH_MODULE(Predictor);

struct LinearPredictorImpl : torch::nn::Module {
    torch::nn::Linear lin{nullptr};
    LinearPredictorImpl();
    torch::Tensor forward(torch::Tensor state, torch::Tensor action);
};
TORCH_MODULE(LinearPredictor);

struct ValueHeadImpl : torch::nn::Module {
    torch::nn::Linear h{nullptr}, out{nullptr};
    ValueHeadImpl();
    torch::Tensor forward(torch::Tensor state, torch::Tensor action);
};
TORCH_MODULE(ValueHead);

struct WorldModelImpl : torch::nn::Module {
    torch::nn::Embedding events{nullptr};
    torch::nn::Linear frame_proj{nullptr};
    torch::nn::Linear event_proj{nullptr};
    torch::nn::Linear fuse{nullptr};
    SensorEncoder sensor{nullptr};
    ActionEncoder action{nullptr};
    Predictor predictor{nullptr};
    ValueHead value{nullptr};
    WorldModelImpl();
    torch::Tensor encode_step(torch::Tensor frame_emb, torch::Tensor event_id, torch::Tensor sensor);
    torch::Tensor action_vec(torch::Tensor action_id, torch::Tensor feat);
};
TORCH_MODULE(WorldModel);

torch::Tensor sigreg(const torch::Tensor& z, int projections = 64);
torch::Device pick_device();

struct TrainConfig {
    int epochs = 8;
    int batch = 32;
    float lr = 1e-3f;
    float sigreg_lambda = 0.1f;
    std::string encoder_path;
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
    int shadow_candidates = 0;
};

EvalReport train_and_eval(const Dataset& data, const TrainConfig& cfg);
bool save_tiny_encoder(const std::string& path, int image_size);
torch::jit::Module load_encoder(const std::string& path, torch::Device device);

}  // namespace siro_jepa
