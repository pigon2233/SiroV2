// Local Pack of Pups CPU kernels. Build instructions in ASTRA-PUPS-RUN.md.
// One row per worker, one decode per weight regardless of prefill batch size.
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
        for (int g = 0; g < 32; ++g) {
            auto q = trits + 4*g;
            int key = q[0] + 4*q[1] + 16*q[2] + 64*q[3];
            int code = (p[28 + g/4] >> (2*(g%4))) & 3;
            auto value = _mm_load_ps(lut.values[code][key]);
            _mm_store_ps(row + j + 4*g, _mm_mul_ps(value, scale));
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
    #pragma omp parallel for schedule(static) num_threads(threads)
    for (int i = 0; i < rows; ++i) {
        alignas(64) float scratch[8192];
        const auto *p = data + int64_t(i) * stride;
        if (kind == 8) q8(p, scratch, cols);
        if (kind == 146) ternary(p, scratch, cols);
        const float *row = kind == 0 ? reinterpret_cast<const float *>(p) : scratch;
        int k = 0;
        for (; k + 4 <= batch; k += 4) dots<4>(x + k*cols, row, cols, out + k*rows + i, rows);
        for (; k < batch; ++k) dots<1>(x + k*cols, row, cols, out + k*rows + i, rows);
    }
    return 0;
}
