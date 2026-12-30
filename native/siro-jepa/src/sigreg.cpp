#include "jepa.hpp"

namespace siro_jepa {

torch::Tensor sigreg(const torch::Tensor& z, int projections) {
    // LeJEPA / LeWorldModel SIGReg: random 1D projections + Epps-Pulley vs N(0,1).
    auto flat = z.reshape({-1, z.size(-1)});
    auto n = flat.size(0);
    auto d = flat.size(1);
    if (n < 4) {
        return torch::zeros({}, z.options());
    }
    auto dirs = torch::randn({d, projections}, z.options());
    dirs = dirs / dirs.norm(2, 0, true).clamp_min(1e-6);
    auto h = flat.matmul(dirs);  // [N, M]
    h = (h - h.mean(0, true)) / h.std(0, true, true).clamp_min(1e-4);

    auto t = torch::linspace(0.2, 4.0, 17, z.options());
    auto weight = torch::exp(-0.5 * t * t);
    torch::Tensor total = torch::zeros({}, z.options());
    for (int m = 0; m < projections; ++m) {
        auto col = h.select(1, m);  // [N]
        // empirical characteristic function
        auto angles = col.unsqueeze(1) * t.unsqueeze(0);  // [N, T]
        auto phi_re = torch::cos(angles).mean(0);
        auto phi_im = torch::sin(angles).mean(0);
        auto phi0 = torch::exp(-0.5 * t * t);
        auto diff = (phi_re - phi0).pow(2) + phi_im.pow(2);
        total = total + (weight * diff).mean();
    }
    return total / static_cast<double>(projections);
}

torch::Device pick_device() {
    if (torch::cuda::is_available()) {
        return torch::Device(torch::kCUDA);
    }
    return torch::Device(torch::kCPU);
}

}  // namespace siro_jepa
