// Local Pack of Pups CPU kernels. Build instructions in ASTRA-PUPS-RUN.md.
// Keep a small block of decoded weights local to each worker.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <immintrin.h>

namespace {
float half(const uint8_t *p) {
    uint16_t bits;
    std::memcpy(&bits, p, sizeof(bits));
    return _cvtsh_ss(bits);
}

void q8(const uint8_t *p, float *row, int cols) {
    for (int j = 0; j < cols; j += 32, p += 34) {
        auto scale = _mm256_set1_ps(half(p));
        for (int k = 0; k < 32; k += 8) {
            auto codes = _mm_loadl_epi64(reinterpret_cast<const __m128i *>(p + 2 + k));
            auto values = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(codes));
            _mm256_store_ps(row + j + k, _mm256_mul_ps(values, scale));
        }
    }
}

// For each quartet, four ternary digits index one of 81 signed vectors.
// Precompute all step-adjusted vectors, including the all-zero case.
struct Quartets {
    float values[4][256][4]{};
    Quartets() {
        constexpr float levels[] = {-0.4787151814f, -0.1083579659f, 0.3102559745f, 0.8389428258f};
        for (int key = 0; key < 256; ++key) {
            int used = 0;
            for (int j = 0; j < 4; ++j)
                used += ((key >> (2*j)) & 3) != 1;
            for (int code = 0; code < 4; ++code) {
                float gain = 1 + levels[code] / std::sqrt(float(std::max(used, 1)));
                for (int j = 0; j < 4; ++j)
                    values[code][key][j] = gain * (((key >> (2*j)) & 3) - 1);
            }
        }
    }
};
alignas(64) const Quartets lut;

// Transposed trits: 16x5, 8x5, 2x4. Each multiplication discards the high byte.
template<int Width, int Count>
void digits(const uint8_t *src, uint8_t *dst) {
    for (int j = 0; j < Width; ++j) {
        uint8_t v = src[j];
        for (int n = 0; n < Count; ++n) {
            const unsigned product = unsigned(v) * 3;
            dst[n * Width + j] = product >> 8;
            v = static_cast<uint8_t>(product);
        }
    }
}

void ternary(const uint8_t *p, float *row, int cols) {
    for (int j = 0; j < cols; j += 128, p += 36) {
        alignas(32) uint8_t trits[128];
        digits<16, 5>(p, trits);
        digits<8, 5>(p + 16, trits + 80);
        digits<2, 4>(p + 24, trits + 120);
        auto scale = _mm_set1_ps(half(p + 26));
        for (int g = 0; g < 32; g += 8) {
            // Pack eight quartet indices in parallel, preserving the LUT's base-4 order.
            auto q = _mm256_load_si256(reinterpret_cast<const __m256i *>(trits + 4*g));
            auto pairs = _mm256_maddubs_epi16(q, _mm256_set1_epi16(0x0401));
            auto keys = _mm256_madd_epi16(pairs, _mm256_set1_epi32(0x00100001));
            alignas(32) int key[8];
            _mm256_store_si256(reinterpret_cast<__m256i *>(key), keys);
            int codes = p[28 + g/4] | (p[29 + g/4] << 8);
            #pragma GCC unroll 8
            for (int r = 0; r < 8; ++r) {
                auto value = _mm_load_ps(lut.values[(codes >> (2*r)) & 3][key[r]]);
                _mm_store_ps(row + j + 4*(g+r), _mm_mul_ps(value, scale));
            }
        }
    }
}

float reduce(__m256 sum) {
    auto halves = _mm_add_ps(_mm256_castps256_ps128(sum), _mm256_extractf128_ps(sum, 1));
    halves = _mm_hadd_ps(halves, halves);
    return _mm_cvtss_f32(_mm_hadd_ps(halves, halves));
}

// Reuse each weight vector across prefill tokens without changing reduction order.
template<int Batch>
void dots(const float *x, const float *row, int cols, float *out, int rows) {
    __m256 sums[Batch]{};
    for (int j = 0; j < cols; j += 8) {
        const auto w = _mm256_loadu_ps(row + j);
        for (int b = 0; b < Batch; ++b)
            sums[b] = _mm256_fmadd_ps(_mm256_loadu_ps(x + b*cols + j), w, sums[b]);
    }
    for (int b = 0; b < Batch; ++b) out[b*rows] = reduce(sums[b]);
}

// Fit twelve accumulators into AVX2 registers. Retain the original order of
// operations in each dot product, but reuse the inputs across three outputs.
void tile(const float *x, const float *a, const float *b, const float *c,
          int cols, float *out, int rows) {
    __m256 u[4]{}, v[4]{}, w[4]{};
    for (int j = 0; j < cols; j += 8) {
        const auto wa = _mm256_loadu_ps(a+j);
        const auto wb = _mm256_loadu_ps(b+j);
        const auto wc = _mm256_loadu_ps(c+j);
        #pragma GCC unroll 4
        for (int k = 0; k < 4; ++k) {
            const auto input = _mm256_loadu_ps(x+k*cols+j);
            u[k] = _mm256_fmadd_ps(input, wa, u[k]);
            v[k] = _mm256_fmadd_ps(input, wb, v[k]);
            w[k] = _mm256_fmadd_ps(input, wc, w[k]);
        }
    }
    for (int k = 0; k < 4; ++k) {
        out[k*rows] = reduce(u[k]);
        out[k*rows+1] = reduce(v[k]);
        out[k*rows+2] = reduce(w[k]);
    }
}
} // namespace

extern "C" int pups_mm(const uint8_t *data, int64_t bytes, int kind, int rows, int cols,
                       const float *x, int batch, float *out, int threads) {
    if (cols < 128 || cols > 8192 || cols % 128 || rows < 1 || rows > 248320 ||
        batch < 1 || batch > 192 || threads < 1 || threads > 8)
        return -1;
    int stride;
    switch (kind) {
        case 0: stride = cols * 4; break;
        case 8: stride = cols / 32 * 34; break;
        case 146: stride = cols / 128 * 36; break;
        default: return -1;
    }
    if (int64_t(stride) * rows != bytes) return -1;
    const int block = batch >= 8 ? 3 : 1;
    #pragma omp parallel for schedule(static) num_threads(threads)
    for (int i = 0; i < rows; i += block) {
        alignas(64) float scratch[3][8192];
        const float *row[3];
        int count = std::min(block, rows-i);
        for (int r = 0; r < count; ++r) {
            const auto *p = data + int64_t(i+r) * stride;
            if (kind == 8) q8(p, scratch[r], cols);
            if (kind == 146) ternary(p, scratch[r], cols);
            row[r] = kind == 0 ? reinterpret_cast<const float *>(p) : scratch[r];
        }
        int k = 0;
        if (count == 3) {
            for (; k + 4 <= batch; k += 4)
                tile(x + k*cols, row[0], row[1], row[2], cols, out + k*rows + i, rows);
        }
        for (int r = 0; r < count; ++r) {
            int t = k;
            for (; t + 4 <= batch; t += 4)
                dots<4>(x + t*cols, row[r], cols, out + t*rows + i+r, rows);
            for (; t < batch; ++t)
                dots<1>(x + t*cols, row[r], cols, out + t*rows + i+r, rows);
        }
    }
    return 0;
}

// Match NumPy's separately rounded updates, including across chunk boundaries.
#pragma GCC push_options
#pragma GCC optimize ("no-fast-math", "fp-contract=off")
extern "C" void pups_delta(const float *q, const float *k, const float *v,
                           const float *decay, const float *beta, float *state,
                           float *out, int batch, int threads) {
    // Independent heads and column strips; time steps within a strip stay ordered.
    #pragma omp parallel for schedule(static) num_threads(threads)
    for (int strip = 0; strip < 128; ++strip) {
        const int h = strip / 4, first = strip % 4 * 32;
        float *s = state + h*128*128 + first;
        for (int t = 0; t < batch; ++t) {
            const int head = t*32 + h;
            const int key = (t*16 + h%16)*128;
            const int dst = head*128 + first;
            const auto factor = _mm256_set1_ps(decay[head]);
            __m256 sum[4]{}, change[4], result[4]{};
            for (int i = 0; i < 128; ++i) {
                const auto ki = _mm256_set1_ps(k[key+i]);
                for (int j = 0; j < 4; ++j) {
                    auto *p = s+i*128+j*8;
                    const auto a = _mm256_mul_ps(_mm256_loadu_ps(p), factor);
                    _mm256_storeu_ps(p, a);
                    sum[j] = _mm256_add_ps(sum[j], _mm256_mul_ps(a, ki));
                }
            }
            for (int j = 0; j < 4; ++j)
                change[j] = _mm256_mul_ps(_mm256_set1_ps(beta[head]),
                    _mm256_sub_ps(_mm256_loadu_ps(v+dst+j*8), sum[j]));
            for (int i = 0; i < 128; ++i) {
                const auto ki = _mm256_set1_ps(k[key+i]);
                const auto qi = _mm256_set1_ps(q[key+i]);
                for (int j = 0; j < 4; ++j) {
                    auto *p = s+i*128+j*8;
                    const auto a = _mm256_add_ps(_mm256_loadu_ps(p), _mm256_mul_ps(ki, change[j]));
                    _mm256_storeu_ps(p, a);
                    result[j] = _mm256_add_ps(result[j], _mm256_mul_ps(a, qi));
                }
            }
            for (int j = 0; j < 4; ++j)
                _mm256_storeu_ps(out+dst+j*8, result[j]);
        }
    }
}

extern "C" void pups_rotate(float *x, const float *signs, int rows, int cols, int threads) {
    #pragma omp parallel for schedule(static) num_threads(threads) if(rows*cols >= 131072)
    for (int i = 0; i < rows*cols; i += 512) {
        auto *a = x+i;
        for (int step = 1; step < 512; step *= 2) {
            for (int j = 0; j < 512; j += 2*step) {
                #pragma omp simd
                for (int n = j; n < j+step; ++n) {
                    float u = a[n], v = a[n+step];
                    a[n] = u+v;
                    a[n+step] = u-v;
                }
            }
        }
        for (int j = 0; j < 512; ++j) a[j] = a[j]*signs[i%cols+j]/std::sqrt(512.0f);
    }
}
#pragma GCC pop_options
