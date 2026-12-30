#include "nn.hpp"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <fstream>

#if defined(__AVX2__)
#include <immintrin.h>
#endif

namespace siro_jepa {

Tensor::Tensor(std::vector<int> s, float fill) : shape(std::move(s)) {
    data.assign(static_cast<std::size_t>(numel()), fill);
    grad.assign(data.size(), 0.f);
}

int Tensor::numel() const {
    int n = 1;
    for (int d : shape) {
        n *= d;
    }
    return shape.empty() ? 0 : n;
}

void Tensor::zero_grad() {
    std::fill(grad.begin(), grad.end(), 0.f);
}

void Tensor::fill(float v) {
    std::fill(data.begin(), data.end(), v);
}

Tensor zeros(std::vector<int> shape) {
    return Tensor(std::move(shape), 0.f);
}

std::uint32_t rng_next(std::uint32_t* state) {
    std::uint32_t x = *state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    *state = x ? x : 0x9e3779b9u;
    return *state;
}

float rng_uniform(std::uint32_t* state) {
    return (rng_next(state) >> 8) * (1.0f / 16777216.0f);
}

float rng_normal(std::uint32_t* state) {
    float u = std::max(rng_uniform(state), 1e-7f);
    float v = rng_uniform(state);
    return std::sqrt(-2.f * std::log(u)) * std::cos(6.2831853f * v);
}

Tensor randn(std::vector<int> shape, float scale, std::uint32_t* rng) {
    Tensor t(std::move(shape));
    for (float& x : t.data) {
        x = rng_normal(rng) * scale;
    }
    return t;
}

#if defined(__AVX2__)
static float hsum256(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 sum = _mm_add_ps(lo, hi);
    sum = _mm_add_ps(sum, _mm_movehl_ps(sum, sum));
    sum = _mm_add_ss(sum, _mm_shuffle_ps(sum, sum, 0x1));
    return _mm_cvtss_f32(sum);
}

static float dot_f32(const float* x, const float* y, int n) {
    int p = 0;
    __m256 acc = _mm256_setzero_ps();
    for (; p + 8 <= n; p += 8) {
        acc = _mm256_fmadd_ps(_mm256_loadu_ps(x + p), _mm256_loadu_ps(y + p), acc);
    }
    float sum = hsum256(acc);
    for (; p < n; ++p) {
        sum += x[p] * y[p];
    }
    return sum;
}
#endif

void gemm(int m, int n, int k, const float* a, const float* b, float* c, bool trans_b) {
    for (int i = 0; i < m; ++i) {
        for (int j = 0; j < n; ++j) {
            if (trans_b) {
#if defined(__AVX2__)
                c[i * n + j] = dot_f32(a + i * k, b + j * k, k);
#else
                float sum = 0.f;
                for (int p = 0; p < k; ++p) {
                    sum += a[i * k + p] * b[j * k + p];
                }
                c[i * n + j] = sum;
#endif
            } else {
                float sum = 0.f;
                for (int p = 0; p < k; ++p) {
                    sum += a[i * k + p] * b[p * n + j];
                }
                c[i * n + j] = sum;
            }
        }
    }
}

void gemm_ta(int m, int n, int k, const float* a, const float* b, float* c) {
    // C[m,n] = A[k,m]^T * B[k,n]
    for (int i = 0; i < m; ++i) {
        for (int j = 0; j < n; ++j) {
            float sum = 0.f;
            for (int p = 0; p < k; ++p) {
                sum += a[p * m + i] * b[p * n + j];
            }
            c[i * n + j] = sum;
        }
    }
}

Linear::Linear(int in_features, int out_features, std::uint32_t* rng) {
    float scale = std::sqrt(2.f / static_cast<float>(in_features));
    weight = randn({out_features, in_features}, scale, rng);
    bias = zeros({out_features});
}

Tensor Linear::forward(const Tensor& x) {
    input = x;
    int batch = x.shape[0];
    int in_f = weight.shape[1];
    int out_f = weight.shape[0];
    Tensor y({batch, out_f});
    gemm(batch, out_f, in_f, x.data.data(), weight.data.data(), y.data.data(), true);
    for (int b = 0; b < batch; ++b) {
        for (int o = 0; o < out_f; ++o) {
            y.data[static_cast<std::size_t>(b * out_f + o)] += bias.data[static_cast<std::size_t>(o)];
        }
    }
    return y;
}

void Linear::backward(const Tensor& grad_out) {
    int batch = input.shape[0];
    int in_f = weight.shape[1];
    int out_f = weight.shape[0];
    // dW[o,i] += sum_b gout[b,o] * x[b,i]
    for (int o = 0; o < out_f; ++o) {
        float gb = 0.f;
        for (int b = 0; b < batch; ++b) {
            float g = grad_out.grad[static_cast<std::size_t>(b * out_f + o)];
            gb += g;
            for (int i = 0; i < in_f; ++i) {
                weight.grad[static_cast<std::size_t>(o * in_f + i)] +=
                    g * input.data[static_cast<std::size_t>(b * in_f + i)];
            }
        }
        bias.grad[static_cast<std::size_t>(o)] += gb;
    }
    Tensor dx({batch, in_f});
    gemm(batch, in_f, out_f, grad_out.grad.data(), weight.data.data(), dx.data.data(), false);
    if (input.grad.size() != dx.data.size()) {
        input.grad.assign(dx.data.size(), 0.f);
    }
    for (std::size_t i = 0; i < dx.data.size(); ++i) {
        input.grad[i] += dx.data[i];
    }
}

void Linear::zero_grad() {
    weight.zero_grad();
    bias.zero_grad();
}

std::int64_t Linear::param_count() const {
    return weight.numel() + bias.numel();
}

void Linear::ema_from(const Linear& src, float tau) {
    for (std::size_t i = 0; i < weight.data.size(); ++i) {
        weight.data[i] = tau * weight.data[i] + (1.f - tau) * src.weight.data[i];
    }
    for (std::size_t i = 0; i < bias.data.size(); ++i) {
        bias.data[i] = tau * bias.data[i] + (1.f - tau) * src.bias.data[i];
    }
}

void Linear::copy_from(const Linear& src) {
    weight = src.weight;
    bias = src.bias;
    weight.zero_grad();
    bias.zero_grad();
}

Conv2d::Conv2d(int in_channels, int out_channels, int kernel, int stride_, std::uint32_t* rng)
    : in_c(in_channels), out_c(out_channels), k(kernel), stride(stride_) {
    float scale = std::sqrt(2.f / static_cast<float>(in_c * k * k));
    weight = randn({out_c, in_c, k, k}, scale, rng);
    bias = zeros({out_c});
}

Tensor Conv2d::forward(const Tensor& x) {
    input = x;
    int batch = x.shape[0];
    in_h = x.shape[2];
    in_w = x.shape[3];
    out_h = (in_h - k) / stride + 1;
    out_w = (in_w - k) / stride + 1;
    Tensor y({batch, out_c, out_h, out_w});
    for (int b = 0; b < batch; ++b) {
        for (int oc = 0; oc < out_c; ++oc) {
            for (int oy = 0; oy < out_h; ++oy) {
                for (int ox = 0; ox < out_w; ++ox) {
                    float sum = bias.data[static_cast<std::size_t>(oc)];
                    for (int ic = 0; ic < in_c; ++ic) {
                        for (int ky = 0; ky < k; ++ky) {
                            for (int kx = 0; kx < k; ++kx) {
                                int iy = oy * stride + ky;
                                int ix = ox * stride + kx;
                                int xi = ((b * in_c + ic) * in_h + iy) * in_w + ix;
                                int wi = ((oc * in_c + ic) * k + ky) * k + kx;
                                sum += x.data[static_cast<std::size_t>(xi)] * weight.data[static_cast<std::size_t>(wi)];
                            }
                        }
                    }
                    int yi = ((b * out_c + oc) * out_h + oy) * out_w + ox;
                    y.data[static_cast<std::size_t>(yi)] = sum;
                }
            }
        }
    }
    return y;
}

void Conv2d::backward(const Tensor& grad_out) {
    int batch = input.shape[0];
    if (input.grad.size() != input.data.size()) {
        input.grad.assign(input.data.size(), 0.f);
    }
    for (int b = 0; b < batch; ++b) {
        for (int oc = 0; oc < out_c; ++oc) {
            for (int oy = 0; oy < out_h; ++oy) {
                for (int ox = 0; ox < out_w; ++ox) {
                    int yi = ((b * out_c + oc) * out_h + oy) * out_w + ox;
                    float g = grad_out.grad[static_cast<std::size_t>(yi)];
                    bias.grad[static_cast<std::size_t>(oc)] += g;
                    for (int ic = 0; ic < in_c; ++ic) {
                        for (int ky = 0; ky < k; ++ky) {
                            for (int kx = 0; kx < k; ++kx) {
                                int iy = oy * stride + ky;
                                int ix = ox * stride + kx;
                                int xi = ((b * in_c + ic) * in_h + iy) * in_w + ix;
                                int wi = ((oc * in_c + ic) * k + ky) * k + kx;
                                weight.grad[static_cast<std::size_t>(wi)] +=
                                    g * input.data[static_cast<std::size_t>(xi)];
                                input.grad[static_cast<std::size_t>(xi)] +=
                                    g * weight.data[static_cast<std::size_t>(wi)];
                            }
                        }
                    }
                }
            }
        }
    }
}

void Conv2d::zero_grad() {
    weight.zero_grad();
    bias.zero_grad();
}

std::int64_t Conv2d::param_count() const {
    return weight.numel() + bias.numel();
}

void Conv2d::ema_from(const Conv2d& src, float tau) {
    for (std::size_t i = 0; i < weight.data.size(); ++i) {
        weight.data[i] = tau * weight.data[i] + (1.f - tau) * src.weight.data[i];
    }
    for (std::size_t i = 0; i < bias.data.size(); ++i) {
        bias.data[i] = tau * bias.data[i] + (1.f - tau) * src.bias.data[i];
    }
}

void Conv2d::copy_from(const Conv2d& src) {
    *this = src;
    zero_grad();
}

Embedding::Embedding(int count, int dim, std::uint32_t* rng) {
    weight = randn({count, dim}, 0.02f, rng);
}

Tensor Embedding::forward(const std::vector<int>& index) {
    ids = index;
    int dim = weight.shape[1];
    Tensor y({static_cast<int>(index.size()), dim});
    int n = weight.shape[0];
    for (int b = 0; b < static_cast<int>(index.size()); ++b) {
        int id = index[static_cast<std::size_t>(b)] % n;
        if (id < 0) {
            id += n;
        }
        for (int d = 0; d < dim; ++d) {
            y.data[static_cast<std::size_t>(b * dim + d)] = weight.data[static_cast<std::size_t>(id * dim + d)];
        }
    }
    return y;
}

void Embedding::backward(const Tensor& grad_out) {
    int dim = weight.shape[1];
    int n = weight.shape[0];
    for (int b = 0; b < static_cast<int>(ids.size()); ++b) {
        int id = ids[static_cast<std::size_t>(b)] % n;
        if (id < 0) {
            id += n;
        }
        for (int d = 0; d < dim; ++d) {
            weight.grad[static_cast<std::size_t>(id * dim + d)] +=
                grad_out.grad[static_cast<std::size_t>(b * dim + d)];
        }
    }
}

void Embedding::zero_grad() {
    weight.zero_grad();
}

std::int64_t Embedding::param_count() const {
    return weight.numel();
}

void Embedding::ema_from(const Embedding& src, float tau) {
    for (std::size_t i = 0; i < weight.data.size(); ++i) {
        weight.data[i] = tau * weight.data[i] + (1.f - tau) * src.weight.data[i];
    }
}

void Embedding::copy_from(const Embedding& src) {
    weight = src.weight;
    weight.zero_grad();
}

Tensor relu(const Tensor& x) {
    Tensor y = x;
    y.grad.assign(y.data.size(), 0.f);
    for (float& v : y.data) {
        v = v > 0.f ? v : 0.f;
    }
    return y;
}

void relu_backward(const Tensor& x, const Tensor& grad_out, Tensor* grad_in) {
    if (grad_in->grad.size() != x.data.size()) {
        grad_in->grad.assign(x.data.size(), 0.f);
    }
    for (std::size_t i = 0; i < x.data.size(); ++i) {
        grad_in->grad[i] += x.data[i] > 0.f ? grad_out.grad[i] : 0.f;
    }
}

static float gelu_one(float x) {
    return 0.5f * x * (1.f + std::tanh(0.79788456f * (x + 0.044715f * x * x * x)));
}

static float gelu_grad_one(float x) {
    float u = 0.79788456f * (x + 0.044715f * x * x * x);
    float t = std::tanh(u);
    float du = 0.79788456f * (1.f + 3.f * 0.044715f * x * x);
    return 0.5f * (1.f + t) + 0.5f * x * (1.f - t * t) * du;
}

Tensor gelu(const Tensor& x) {
    Tensor y = x;
    y.grad.assign(y.data.size(), 0.f);
    for (std::size_t i = 0; i < y.data.size(); ++i) {
        y.data[i] = gelu_one(x.data[i]);
    }
    return y;
}

void gelu_backward(const Tensor& x, const Tensor& grad_out, Tensor* grad_in) {
    if (grad_in->grad.size() != x.data.size()) {
        grad_in->grad.assign(x.data.size(), 0.f);
    }
    for (std::size_t i = 0; i < x.data.size(); ++i) {
        grad_in->grad[i] += gelu_grad_one(x.data[i]) * grad_out.grad[i];
    }
}

Tensor tanh_act(const Tensor& x) {
    Tensor y = x;
    y.grad.assign(y.data.size(), 0.f);
    for (std::size_t i = 0; i < y.data.size(); ++i) {
        y.data[i] = std::tanh(x.data[i]);
    }
    return y;
}

void tanh_backward(const Tensor& y, const Tensor& grad_out, Tensor* grad_in) {
    if (grad_in->grad.size() != y.data.size()) {
        grad_in->grad.assign(y.data.size(), 0.f);
    }
    for (std::size_t i = 0; i < y.data.size(); ++i) {
        grad_in->grad[i] += (1.f - y.data[i] * y.data[i]) * grad_out.grad[i];
    }
}

Tensor add(const Tensor& a, const Tensor& b) {
    Tensor y = a;
    y.grad.assign(y.data.size(), 0.f);
    for (std::size_t i = 0; i < y.data.size(); ++i) {
        y.data[i] += b.data[i];
    }
    return y;
}

Tensor concat_cols(const Tensor& a, const Tensor& b) {
    int batch = a.shape[0];
    int da = a.shape[1];
    int db = b.shape[1];
    Tensor y({batch, da + db});
    for (int i = 0; i < batch; ++i) {
        for (int j = 0; j < da; ++j) {
            y.data[static_cast<std::size_t>(i * (da + db) + j)] = a.data[static_cast<std::size_t>(i * da + j)];
        }
        for (int j = 0; j < db; ++j) {
            y.data[static_cast<std::size_t>(i * (da + db) + da + j)] = b.data[static_cast<std::size_t>(i * db + j)];
        }
    }
    return y;
}

float mse_loss(const Tensor& pred, const Tensor& target) {
    float s = 0.f;
    for (std::size_t i = 0; i < pred.data.size(); ++i) {
        float d = pred.data[i] - target.data[i];
        s += d * d;
    }
    return s / static_cast<float>(pred.data.size());
}

void mse_backward(const Tensor& pred, const Tensor& target, Tensor* grad_pred) {
    grad_pred->grad.assign(pred.data.size(), 0.f);
    float scale = 2.f / static_cast<float>(pred.data.size());
    for (std::size_t i = 0; i < pred.data.size(); ++i) {
        grad_pred->grad[i] = scale * (pred.data[i] - target.data[i]);
    }
}

float vicreg(const Tensor& z, float var_weight, float cov_weight) {
    int batch = z.shape[0];
    int dim = z.shape[1];
    if (batch < 2) {
        return 0.f;
    }
    std::vector<float> mean(static_cast<std::size_t>(dim), 0.f);
    for (int b = 0; b < batch; ++b) {
        for (int d = 0; d < dim; ++d) {
            mean[static_cast<std::size_t>(d)] += z.data[static_cast<std::size_t>(b * dim + d)];
        }
    }
    for (int d = 0; d < dim; ++d) {
        mean[static_cast<std::size_t>(d)] /= static_cast<float>(batch);
    }
    float var_loss = 0.f;
    std::vector<float> stdv(static_cast<std::size_t>(dim), 0.f);
    for (int d = 0; d < dim; ++d) {
        float v = 0.f;
        for (int b = 0; b < batch; ++b) {
            float c = z.data[static_cast<std::size_t>(b * dim + d)] - mean[static_cast<std::size_t>(d)];
            v += c * c;
        }
        stdv[static_cast<std::size_t>(d)] = std::sqrt(v / static_cast<float>(batch) + 1e-4f);
        float hinge = 1.f - stdv[static_cast<std::size_t>(d)];
        if (hinge > 0.f) {
            var_loss += hinge;
        }
    }
    var_loss /= static_cast<float>(dim);
    float cov_loss = 0.f;
    for (int i = 0; i < dim; ++i) {
        for (int j = 0; j < dim; ++j) {
            if (i == j) {
                continue;
            }
            float c = 0.f;
            for (int b = 0; b < batch; ++b) {
                c += (z.data[static_cast<std::size_t>(b * dim + i)] - mean[static_cast<std::size_t>(i)]) *
                     (z.data[static_cast<std::size_t>(b * dim + j)] - mean[static_cast<std::size_t>(j)]);
            }
            c /= static_cast<float>(batch - 1);
            cov_loss += c * c;
        }
    }
    cov_loss /= static_cast<float>(dim);
    return var_weight * var_loss + cov_weight * cov_loss;
}

void vicreg_backward(const Tensor& z, float var_weight, float cov_weight, Tensor* grad_z) {
    int batch = z.shape[0];
    int dim = z.shape[1];
    grad_z->grad.assign(z.data.size(), 0.f);
    if (batch < 2) {
        return;
    }
    std::vector<float> mean(static_cast<std::size_t>(dim), 0.f);
    for (int b = 0; b < batch; ++b) {
        for (int d = 0; d < dim; ++d) {
            mean[static_cast<std::size_t>(d)] += z.data[static_cast<std::size_t>(b * dim + d)];
        }
    }
    for (int d = 0; d < dim; ++d) {
        mean[static_cast<std::size_t>(d)] /= static_cast<float>(batch);
    }
    std::vector<float> stdv(static_cast<std::size_t>(dim), 0.f);
    for (int d = 0; d < dim; ++d) {
        float v = 0.f;
        for (int b = 0; b < batch; ++b) {
            float c = z.data[static_cast<std::size_t>(b * dim + d)] - mean[static_cast<std::size_t>(d)];
            v += c * c;
        }
        stdv[static_cast<std::size_t>(d)] = std::sqrt(v / static_cast<float>(batch) + 1e-4f);
    }
    // variance hinge
    for (int d = 0; d < dim; ++d) {
        if (stdv[static_cast<std::size_t>(d)] >= 1.f) {
            continue;
        }
        float scale = -var_weight / static_cast<float>(dim) / (static_cast<float>(batch) * stdv[static_cast<std::size_t>(d)]);
        for (int b = 0; b < batch; ++b) {
            float c = z.data[static_cast<std::size_t>(b * dim + d)] - mean[static_cast<std::size_t>(d)];
            grad_z->grad[static_cast<std::size_t>(b * dim + d)] += scale * c;
        }
    }
    // covariance
    float cov_scale = 2.f * cov_weight / static_cast<float>(dim) / static_cast<float>(batch - 1);
    for (int i = 0; i < dim; ++i) {
        for (int j = 0; j < dim; ++j) {
            if (i == j) {
                continue;
            }
            float cov = 0.f;
            for (int b = 0; b < batch; ++b) {
                cov += (z.data[static_cast<std::size_t>(b * dim + i)] - mean[static_cast<std::size_t>(i)]) *
                       (z.data[static_cast<std::size_t>(b * dim + j)] - mean[static_cast<std::size_t>(j)]);
            }
            cov /= static_cast<float>(batch - 1);
            for (int b = 0; b < batch; ++b) {
                float cj = z.data[static_cast<std::size_t>(b * dim + j)] - mean[static_cast<std::size_t>(j)];
                grad_z->grad[static_cast<std::size_t>(b * dim + i)] += cov_scale * cov * cj;
            }
        }
    }
}

void AdamW::add(Tensor* p) {
    params.push_back(p);
    m.emplace_back(p->data.size(), 0.f);
    v.emplace_back(p->data.size(), 0.f);
}

void AdamW::zero_grad() {
    for (Tensor* p : params) {
        p->zero_grad();
    }
}

void AdamW::step_once() {
    ++step;
    float b1t = 1.f - std::pow(beta1, static_cast<float>(step));
    float b2t = 1.f - std::pow(beta2, static_cast<float>(step));
    for (std::size_t i = 0; i < params.size(); ++i) {
        Tensor* p = params[i];
        for (std::size_t j = 0; j < p->data.size(); ++j) {
            float g = p->grad[j];
            m[i][j] = beta1 * m[i][j] + (1.f - beta1) * g;
            v[i][j] = beta2 * v[i][j] + (1.f - beta2) * g * g;
            float mhat = m[i][j] / b1t;
            float vhat = v[i][j] / b2t;
            p->data[j] -= lr * (mhat / (std::sqrt(vhat) + eps) + weight_decay * p->data[j]);
        }
    }
}

bool save_tensors(const std::string& path, const std::vector<const Tensor*>& tensors) {
    std::ofstream out(path, std::ios::binary);
    if (!out) {
        return false;
    }
    std::uint32_t magic = 0x534A4550u;
    std::uint32_t count = static_cast<std::uint32_t>(tensors.size());
    out.write(reinterpret_cast<const char*>(&magic), 4);
    out.write(reinterpret_cast<const char*>(&count), 4);
    for (const Tensor* t : tensors) {
        std::uint32_t n = static_cast<std::uint32_t>(t->data.size());
        out.write(reinterpret_cast<const char*>(&n), 4);
        out.write(reinterpret_cast<const char*>(t->data.data()), static_cast<std::streamsize>(n * sizeof(float)));
    }
    return static_cast<bool>(out);
}

bool load_tensors(const std::string& path, const std::vector<Tensor*>& tensors) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        return false;
    }
    std::uint32_t magic = 0, count = 0;
    in.read(reinterpret_cast<char*>(&magic), 4);
    in.read(reinterpret_cast<char*>(&count), 4);
    if (magic != 0x534A4550u || count != tensors.size()) {
        return false;
    }
    for (Tensor* t : tensors) {
        std::uint32_t n = 0;
        in.read(reinterpret_cast<char*>(&n), 4);
        if (n != t->data.size()) {
            return false;
        }
        in.read(reinterpret_cast<char*>(t->data.data()), static_cast<std::streamsize>(n * sizeof(float)));
    }
    return static_cast<bool>(in);
}

}  // namespace siro_jepa
