// Optional CUDA + cuBLAS GEMM. The default CI and laptop path stays on CPU.
#include <cublas_v2.h>

extern "C" void siro_cublas_sgemm(
    cublasHandle_t handle,
    int m,
    int n,
    int k,
    const float* a,
    const float* b,
    float* c
) {
    const float alpha = 1.f;
    const float beta = 0.f;
    cublasSgemm(handle, CUBLAS_OP_N, CUBLAS_OP_N, n, m, k, &alpha, b, n, a, k, &beta, c, n);
}
