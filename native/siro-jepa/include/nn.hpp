#pragma once

#include <cstdint>
#include <string>
#include <vector>

namespace siro_jepa {

struct Tensor {
    std::vector<int> shape;
    std::vector<float> data;
    std::vector<float> grad;

    Tensor() = default;
    explicit Tensor(std::vector<int> s, float fill = 0.f);
    int numel() const;
    int dim() const { return static_cast<int>(shape.size()); }
    float& at(int i) { return data[static_cast<std::size_t>(i)]; }
    float at(int i) const { return data[static_cast<std::size_t>(i)]; }
    void zero_grad();
    void fill(float v);
};

Tensor zeros(std::vector<int> shape);
Tensor randn(std::vector<int> shape, float scale, std::uint32_t* rng);

void gemm(int m, int n, int k, const float* a, const float* b, float* c, bool trans_b = false);
void gemm_ta(int m, int n, int k, const float* a, const float* b, float* c);

struct Linear {
    Tensor weight;  // [out, in]
    Tensor bias;    // [out]
    Tensor input;
    Linear() = default;
    Linear(int in_features, int out_features, std::uint32_t* rng);
    Tensor forward(const Tensor& x);  // x [B, in] -> [B, out]
    void backward(const Tensor& grad_out);
    void zero_grad();
    std::int64_t param_count() const;
    void ema_from(const Linear& src, float tau);
    void copy_from(const Linear& src);
};

struct Conv2d {
    int in_c = 0, out_c = 0, k = 0, stride = 1;
    Tensor weight;  // [out, in, k, k]
    Tensor bias;
    Tensor input;
    int in_h = 0, in_w = 0, out_h = 0, out_w = 0;
    Conv2d() = default;
    Conv2d(int in_channels, int out_channels, int kernel, int stride_, std::uint32_t* rng);
    Tensor forward(const Tensor& x);  // [B, C, H, W]
    void backward(const Tensor& grad_out);
    void zero_grad();
    std::int64_t param_count() const;
    void ema_from(const Conv2d& src, float tau);
    void copy_from(const Conv2d& src);
};

struct Embedding {
    Tensor weight;  // [n, dim]
    std::vector<int> ids;
    Embedding() = default;
    Embedding(int count, int dim, std::uint32_t* rng);
    Tensor forward(const std::vector<int>& index);
    void backward(const Tensor& grad_out);
    void zero_grad();
    std::int64_t param_count() const;
    void ema_from(const Embedding& src, float tau);
    void copy_from(const Embedding& src);
};

Tensor relu(const Tensor& x);
void relu_backward(const Tensor& x, const Tensor& grad_out, Tensor* grad_in);
Tensor gelu(const Tensor& x);
void gelu_backward(const Tensor& x, const Tensor& grad_out, Tensor* grad_in);
Tensor tanh_act(const Tensor& x);
void tanh_backward(const Tensor& y, const Tensor& grad_out, Tensor* grad_in);
Tensor add(const Tensor& a, const Tensor& b);
Tensor concat_cols(const Tensor& a, const Tensor& b);
float mse_loss(const Tensor& pred, const Tensor& target);
void mse_backward(const Tensor& pred, const Tensor& target, Tensor* grad_pred);
float vicreg(const Tensor& z, float var_weight, float cov_weight);
void vicreg_backward(const Tensor& z, float var_weight, float cov_weight, Tensor* grad_z);

struct AdamW {
    float lr = 1e-3f;
    float beta1 = 0.9f;
    float beta2 = 0.999f;
    float eps = 1e-8f;
    float weight_decay = 0.01f;
    int step = 0;
    std::vector<Tensor*> params;
    std::vector<std::vector<float>> m;
    std::vector<std::vector<float>> v;
    void add(Tensor* p);
    void zero_grad();
    void step_once();
};

bool save_tensors(const std::string& path, const std::vector<const Tensor*>& tensors);
bool load_tensors(const std::string& path, const std::vector<Tensor*>& tensors);

std::uint32_t rng_next(std::uint32_t* state);
float rng_uniform(std::uint32_t* state);
float rng_normal(std::uint32_t* state);

}  // namespace siro_jepa
