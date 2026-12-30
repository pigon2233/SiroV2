#include "jepa.hpp"

#include <filesystem>

namespace fs = std::filesystem;

namespace siro_jepa {

Encoder::Encoder(int image_size_, std::uint32_t* rng) : image_size(image_size_) {
    conv1 = Conv2d(3, 16, 5, 2, rng);
    conv2 = Conv2d(16, 32, 3, 2, rng);
    int side1 = (image_size - 5) / 2 + 1;
    int side2 = (side1 - 3) / 2 + 1;
    frame_fc = Linear(32 * side2 * side2, kFrameEmb, rng);
    sensor1 = Linear(kSensor, 64, rng);
    sensor2 = Linear(64, kLatent, rng);
    events = Embedding(kEventBuckets, 64, rng);
    event_fc = Linear(64, kLatent, rng);
    fuse = Linear(kFrameEmb + kLatent + kLatent, kLatent, rng);
}

Tensor Encoder::forward(const Tensor& frame_in, const std::vector<int>& event_ids, const Tensor& sensor_in) {
    frames = frame_in;
    sensors = sensor_in;
    c1_pre = conv1.forward(frames);
    c1 = relu(c1_pre);
    c2_pre = conv2.forward(c1);
    c2 = relu(c2_pre);
    int batch = frames.shape[0];
    flat = Tensor({batch, c2.shape[1] * c2.shape[2] * c2.shape[3]});
    flat.data = c2.data;
    f_pre = frame_fc.forward(flat);
    f = relu(f_pre);
    s1_pre = sensor1.forward(sensors);
    s1 = relu(s1_pre);
    s2_pre = sensor2.forward(s1);
    s2 = gelu(s2_pre);
    e_emb = events.forward(event_ids);
    e = event_fc.forward(e_emb);
    cat = concat_cols(concat_cols(f, s2), e);
    fused = fuse.forward(cat);
    z = tanh_act(fused);
    return z;
}

void Encoder::backward(const Tensor& grad_z) {
    Tensor gtanh = z;
    gtanh.grad = grad_z.grad;
    Tensor gfused = fused;
    tanh_backward(z, gtanh, &gfused);
    fuse.backward(gfused);
    Tensor gcat = cat;
    gcat.grad = fuse.input.grad;
    int batch = grad_z.shape[0];
    Tensor gf({batch, kFrameEmb});
    Tensor gs({batch, kLatent});
    Tensor ge({batch, kLatent});
    gf.grad.assign(gf.data.size(), 0.f);
    gs.grad.assign(gs.data.size(), 0.f);
    ge.grad.assign(ge.data.size(), 0.f);
    int width = kFrameEmb + kLatent + kLatent;
    for (int b = 0; b < batch; ++b) {
        for (int i = 0; i < kFrameEmb; ++i) {
            gf.grad[static_cast<std::size_t>(b * kFrameEmb + i)] =
                gcat.grad[static_cast<std::size_t>(b * width + i)];
        }
        for (int i = 0; i < kLatent; ++i) {
            gs.grad[static_cast<std::size_t>(b * kLatent + i)] =
                gcat.grad[static_cast<std::size_t>(b * width + kFrameEmb + i)];
            ge.grad[static_cast<std::size_t>(b * kLatent + i)] =
                gcat.grad[static_cast<std::size_t>(b * width + kFrameEmb + kLatent + i)];
        }
    }
    Tensor gf_pre = f_pre;
    relu_backward(f_pre, gf, &gf_pre);
    frame_fc.backward(gf_pre);
    Tensor gflat = flat;
    gflat.grad = frame_fc.input.grad;
    Tensor gc2 = c2;
    gc2.grad = gflat.grad;
    Tensor gc2_pre = c2_pre;
    relu_backward(c2_pre, gc2, &gc2_pre);
    conv2.backward(gc2_pre);
    Tensor gc1 = c1;
    gc1.grad = conv2.input.grad;
    Tensor gc1_pre = c1_pre;
    relu_backward(c1_pre, gc1, &gc1_pre);
    conv1.backward(gc1_pre);

    Tensor gs2_pre = s2_pre;
    gelu_backward(s2_pre, gs, &gs2_pre);
    sensor2.backward(gs2_pre);
    Tensor gs1 = s1;
    gs1.grad = sensor2.input.grad;
    Tensor gs1_pre = s1_pre;
    relu_backward(s1_pre, gs1, &gs1_pre);
    sensor1.backward(gs1_pre);

    event_fc.backward(ge);
    Tensor ge_emb({batch, 64});
    ge_emb.grad = event_fc.input.grad;
    events.backward(ge_emb);
}

void Encoder::zero_grad() {
    conv1.zero_grad();
    conv2.zero_grad();
    frame_fc.zero_grad();
    sensor1.zero_grad();
    sensor2.zero_grad();
    events.zero_grad();
    event_fc.zero_grad();
    fuse.zero_grad();
}

void Encoder::add_params(AdamW* opt) {
    opt->add(&conv1.weight);
    opt->add(&conv1.bias);
    opt->add(&conv2.weight);
    opt->add(&conv2.bias);
    opt->add(&frame_fc.weight);
    opt->add(&frame_fc.bias);
    opt->add(&sensor1.weight);
    opt->add(&sensor1.bias);
    opt->add(&sensor2.weight);
    opt->add(&sensor2.bias);
    opt->add(&events.weight);
    opt->add(&event_fc.weight);
    opt->add(&event_fc.bias);
    opt->add(&fuse.weight);
    opt->add(&fuse.bias);
}

std::int64_t Encoder::param_count() const {
    return conv1.param_count() + conv2.param_count() + frame_fc.param_count() + sensor1.param_count() +
           sensor2.param_count() + events.param_count() + event_fc.param_count() + fuse.param_count();
}

void Encoder::ema_from(const Encoder& src, float tau) {
    conv1.ema_from(src.conv1, tau);
    conv2.ema_from(src.conv2, tau);
    frame_fc.ema_from(src.frame_fc, tau);
    sensor1.ema_from(src.sensor1, tau);
    sensor2.ema_from(src.sensor2, tau);
    events.ema_from(src.events, tau);
    event_fc.ema_from(src.event_fc, tau);
    fuse.ema_from(src.fuse, tau);
}

void Encoder::copy_from(const Encoder& src) {
    image_size = src.image_size;
    conv1.copy_from(src.conv1);
    conv2.copy_from(src.conv2);
    frame_fc.copy_from(src.frame_fc);
    sensor1.copy_from(src.sensor1);
    sensor2.copy_from(src.sensor2);
    events.copy_from(src.events);
    event_fc.copy_from(src.event_fc);
    fuse.copy_from(src.fuse);
}

std::vector<Tensor*> Encoder::tensors() {
    return {&conv1.weight, &conv1.bias,     &conv2.weight, &conv2.bias,     &frame_fc.weight, &frame_fc.bias,
            &sensor1.weight, &sensor1.bias, &sensor2.weight, &sensor2.bias, &events.weight,   &event_fc.weight,
            &event_fc.bias, &fuse.weight,  &fuse.bias};
}

Predictor::Predictor(std::uint32_t* rng) {
    in = Linear(kLatent + kAction, kHidden, rng);
    h1 = Linear(kHidden, kHidden, rng);
    h2 = Linear(kHidden, kHidden, rng);
    h3 = Linear(kHidden, kHidden, rng);
    out = Linear(kHidden, kLatent, rng);
}

Tensor Predictor::forward(const Tensor& state, const Tensor& action) {
    x = concat_cols(state, action);
    a1 = gelu(in.forward(x));
    a2 = gelu(h1.forward(a1));
    a3 = gelu(h2.forward(a2));
    Tensor a4 = gelu(h3.forward(a3));
    return out.forward(a4);
}

void Predictor::backward(const Tensor& grad_out, Tensor* grad_state, Tensor* grad_action) {
    out.backward(grad_out);
    Tensor g4 = out.input;
    g4.grad = out.input.grad;
    Tensor pre4 = h3.forward(a3);  // recompute pre-gelu
    gelu_backward(pre4, g4, &pre4);
    h3.backward(pre4);
    Tensor g3 = h3.input;
    g3.grad = h3.input.grad;
    Tensor pre3 = h2.forward(a2);
    gelu_backward(pre3, g3, &pre3);
    h2.backward(pre3);
    Tensor g2 = h2.input;
    g2.grad = h2.input.grad;
    Tensor pre2 = h1.forward(a1);
    gelu_backward(pre2, g2, &pre2);
    h1.backward(pre2);
    Tensor g1 = h1.input;
    g1.grad = h1.input.grad;
    Tensor pre1 = in.forward(x);
    gelu_backward(pre1, g1, &pre1);
    in.backward(pre1);
    int batch = x.shape[0];
    grad_state->shape = {batch, kLatent};
    grad_action->shape = {batch, kAction};
    grad_state->grad.assign(static_cast<std::size_t>(batch * kLatent), 0.f);
    grad_action->grad.assign(static_cast<std::size_t>(batch * kAction), 0.f);
    for (int b = 0; b < batch; ++b) {
        for (int i = 0; i < kLatent; ++i) {
            grad_state->grad[static_cast<std::size_t>(b * kLatent + i)] =
                in.input.grad[static_cast<std::size_t>(b * (kLatent + kAction) + i)];
        }
        for (int i = 0; i < kAction; ++i) {
            grad_action->grad[static_cast<std::size_t>(b * kAction + i)] =
                in.input.grad[static_cast<std::size_t>(b * (kLatent + kAction) + kLatent + i)];
        }
    }
}

void Predictor::zero_grad() {
    in.zero_grad();
    h1.zero_grad();
    h2.zero_grad();
    h3.zero_grad();
    out.zero_grad();
}

void Predictor::add_params(AdamW* opt) {
    opt->add(&in.weight);
    opt->add(&in.bias);
    opt->add(&h1.weight);
    opt->add(&h1.bias);
    opt->add(&h2.weight);
    opt->add(&h2.bias);
    opt->add(&h3.weight);
    opt->add(&h3.bias);
    opt->add(&out.weight);
    opt->add(&out.bias);
}

std::int64_t Predictor::param_count() const {
    return in.param_count() + h1.param_count() + h2.param_count() + h3.param_count() + out.param_count();
}

std::vector<Tensor*> Predictor::tensors() {
    return {&in.weight, &in.bias, &h1.weight, &h1.bias, &h2.weight, &h2.bias,
            &h3.weight, &h3.bias, &out.weight, &out.bias};
}

ActionEncoder::ActionEncoder(std::uint32_t* rng) {
    ids = Embedding(kEventBuckets, kAction, rng);
    feat = Linear(kActionFeat, kAction, rng);
    fuse = Linear(kAction, kAction, rng);
}

Tensor ActionEncoder::forward(const std::vector<int>& action_ids, const Tensor& feat_in) {
    Tensor e = ids.forward(action_ids);
    Tensor f = feat.forward(feat_in);
    return tanh_act(fuse.forward(add(e, f)));
}

void ActionEncoder::backward(const Tensor& grad_out) {
    fuse.backward(grad_out);
    Tensor g = fuse.input;
    g.grad = fuse.input.grad;
    ids.backward(g);
    feat.backward(g);
}

void ActionEncoder::zero_grad() {
    ids.zero_grad();
    feat.zero_grad();
    fuse.zero_grad();
}

void ActionEncoder::add_params(AdamW* opt) {
    opt->add(&ids.weight);
    opt->add(&feat.weight);
    opt->add(&feat.bias);
    opt->add(&fuse.weight);
    opt->add(&fuse.bias);
}

ValueHead::ValueHead(std::uint32_t* rng) {
    h = Linear(kLatent + kAction, 128, rng);
    out = Linear(128, 1, rng);
}

Tensor ValueHead::forward(const Tensor& state, const Tensor& action) {
    hidden = gelu(h.forward(concat_cols(state, action)));
    return out.forward(hidden);
}

void ValueHead::backward(const Tensor& grad_out) {
    out.backward(grad_out);
    Tensor gh = out.input;
    gh.grad = out.input.grad;
    Tensor pre = h.forward(h.input);
    gelu_backward(pre, gh, &pre);
    h.backward(pre);
}

void ValueHead::zero_grad() {
    h.zero_grad();
    out.zero_grad();
}

void ValueHead::add_params(AdamW* opt) {
    opt->add(&h.weight);
    opt->add(&h.bias);
    opt->add(&out.weight);
    opt->add(&out.bias);
}

DecisionHead::DecisionHead(std::uint32_t* rng) {
    h = Linear(kLatent + 1 + kUtter, kDecideHidden, rng);
    out = Linear(kDecideHidden, kHandlers, rng);
}

Tensor DecisionHead::forward(const Tensor& latent, const Tensor& surprise, const Tensor& utter) {
    Tensor mid = concat_cols(latent, surprise);
    hidden = gelu(h.forward(concat_cols(mid, utter)));
    return out.forward(hidden);
}

void DecisionHead::backward(const Tensor& grad_out) {
    out.backward(grad_out);
    Tensor gh = out.input;
    gh.grad = out.input.grad;
    Tensor pre = h.forward(h.input);
    gelu_backward(pre, gh, &pre);
    h.backward(pre);
}

void DecisionHead::zero_grad() {
    h.zero_grad();
    out.zero_grad();
}

void DecisionHead::add_params(AdamW* opt) {
    opt->add(&h.weight);
    opt->add(&h.bias);
    opt->add(&out.weight);
    opt->add(&out.bias);
}

std::vector<Tensor*> DecisionHead::tensors() {
    return {&h.weight, &h.bias, &out.weight, &out.bias};
}

WorldModel::WorldModel(int image_size, std::uint32_t* rng) {
    online = Encoder(image_size, rng);
    target.copy_from(online);
    predictor = Predictor(rng);
    action = ActionEncoder(rng);
    value = ValueHead(rng);
    decide = DecisionHead(rng);
}

void WorldModel::ema_update(float tau) {
    target.ema_from(online, tau);
}

void WorldModel::zero_grad() {
    online.zero_grad();
    predictor.zero_grad();
    action.zero_grad();
    value.zero_grad();
    decide.zero_grad();
}

void WorldModel::add_params(AdamW* opt) {
    online.add_params(opt);
    predictor.add_params(opt);
    action.add_params(opt);
    value.add_params(opt);
    decide.add_params(opt);
}

bool WorldModel::save(const std::string& dir) const {
    fs::create_directories(dir);
    auto pred = const_cast<Predictor&>(predictor).tensors();
    std::vector<const Tensor*> ct;
    for (Tensor* t : pred) {
        ct.push_back(t);
    }
    bool ok = save_tensors(dir + "/predictor.sjep", ct);
    auto dec = const_cast<DecisionHead&>(decide).tensors();
    std::vector<const Tensor*> cd;
    for (Tensor* t : dec) {
        cd.push_back(t);
    }
    return ok && save_tensors(dir + "/decision.sjep", cd);
}

bool WorldModel::load(const std::string& dir) {
    auto pred = predictor.tensors();
    auto dec = decide.tensors();
    return load_tensors(dir + "/predictor.sjep", pred) && load_tensors(dir + "/decision.sjep", dec);
}

}  // namespace siro_jepa
