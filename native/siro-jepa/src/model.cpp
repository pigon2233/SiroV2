#include "jepa.hpp"

namespace siro_jepa {

TinyEncoderImpl::TinyEncoderImpl(int image_size) {
    conv1 = register_module("conv1", torch::nn::Conv2d(torch::nn::Conv2dOptions(3, 16, 5).stride(2)));
    conv2 = register_module("conv2", torch::nn::Conv2d(torch::nn::Conv2dOptions(16, 32, 3).stride(2)));
    int side = ((image_size - 5) / 2 + 1);
    side = (side - 3) / 2 + 1;
    fc = register_module("fc", torch::nn::Linear(32 * side * side, kFrameEmb));
}

torch::Tensor TinyEncoderImpl::forward(torch::Tensor x) {
    x = torch::relu(conv1(x));
    x = torch::relu(conv2(x));
    x = x.flatten(1);
    return fc(x);
}

SensorEncoderImpl::SensorEncoderImpl() {
    fc1 = register_module("fc1", torch::nn::Linear(kSensor, 128));
    fc2 = register_module("fc2", torch::nn::Linear(128, kLatent));
}

torch::Tensor SensorEncoderImpl::forward(torch::Tensor x) {
    return fc2(torch::gelu(fc1(x)));
}

ActionEncoderImpl::ActionEncoderImpl() {
    ids = register_module("ids", torch::nn::Embedding(kEventBuckets, kAction));
    feat = register_module("feat", torch::nn::Linear(kActionFeat, kAction));
    fuse = register_module("fuse", torch::nn::Linear(kAction, kAction));
}

torch::Tensor ActionEncoderImpl::forward(torch::Tensor action_id, torch::Tensor feat_in) {
    return torch::tanh(fuse(ids(action_id) + feat(feat_in)));
}

PredictorImpl::PredictorImpl() {
    input = register_module("input", torch::nn::Linear(kLatent + kAction, 1280));
    h1 = register_module("h1", torch::nn::Linear(1280, 1280));
    h2 = register_module("h2", torch::nn::Linear(1280, 1280));
    h3 = register_module("h3", torch::nn::Linear(1280, 1280));
    h4 = register_module("h4", torch::nn::Linear(1280, 1280));
    output = register_module("output", torch::nn::Linear(1280, kLatent));
}

torch::Tensor PredictorImpl::forward(torch::Tensor state, torch::Tensor action) {
    auto x = torch::cat({state, action}, 1);
    x = torch::gelu(input(x));
    x = torch::gelu(h1(x));
    x = torch::gelu(h2(x));
    x = torch::gelu(h3(x));
    x = torch::gelu(h4(x));
    return output(x);
}

std::int64_t PredictorImpl::param_count() const {
    std::int64_t n = 0;
    for (const auto& p : parameters()) {
        n += p.numel();
    }
    return n;
}

LinearPredictorImpl::LinearPredictorImpl() {
    lin = register_module("lin", torch::nn::Linear(kLatent + kAction, kLatent));
}

torch::Tensor LinearPredictorImpl::forward(torch::Tensor state, torch::Tensor action) {
    return lin(torch::cat({state, action}, 1));
}

ValueHeadImpl::ValueHeadImpl() {
    h = register_module("h", torch::nn::Linear(kLatent + kAction, 128));
    out = register_module("out", torch::nn::Linear(128, 1));
}

torch::Tensor ValueHeadImpl::forward(torch::Tensor state, torch::Tensor action) {
    return out(torch::gelu(h(torch::cat({state, action}, 1))));
}

WorldModelImpl::WorldModelImpl() {
    events = register_module("events", torch::nn::Embedding(kEventBuckets, 64));
    frame_proj = register_module("frame_proj", torch::nn::Linear(kFrameEmb, kLatent));
    event_proj = register_module("event_proj", torch::nn::Linear(64, kLatent));
    fuse = register_module("fuse", torch::nn::Linear(kLatent, kLatent));
    sensor = register_module("sensor", SensorEncoder());
    action = register_module("action", ActionEncoder());
    predictor = register_module("predictor", Predictor());
    value = register_module("value", ValueHead());
}

torch::Tensor WorldModelImpl::encode_step(
    torch::Tensor frame_emb, torch::Tensor event_id, torch::Tensor sensor_vec
) {
    auto f = frame_proj(frame_emb);
    auto e = event_proj(events(event_id));
    auto s = sensor(sensor_vec);
    return torch::tanh(fuse(f + e + s));
}

torch::Tensor WorldModelImpl::action_vec(torch::Tensor action_id, torch::Tensor feat) {
    return action(action_id, feat);
}

bool save_tiny_encoder(const std::string& path, int image_size) {
    TinyEncoder enc(image_size);
    enc->eval();
    torch::save(enc, path);
    return true;
}

torch::jit::Module load_encoder(const std::string& path, torch::Device device) {
    auto module = torch::jit::load(path, device);
    module.eval();
    return module;
}

}  // namespace siro_jepa
