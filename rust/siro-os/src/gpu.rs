//! Select the wgpu adapter for `siro-os-shell`.
//!
//! `scripts/start-siro-os` can pin Sway to the iGPU with `WLR_DRM_DEVICES`, but
//! egui-wgpu 0.31 defaults to `PowerPreference::HighPerformance`, which wakes a
//! discrete NVIDIA GPU. Prefer the integrated GPU unless the operator overrides.

use eframe::egui_wgpu::{self, WgpuSetup};
use eframe::wgpu::{self, DeviceType, PowerPreference};
use std::sync::Arc;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ShellGpuPreference {
    Integrated,
    Discrete,
    Unspecified,
}

impl ShellGpuPreference {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Integrated => "igpu",
            Self::Discrete => "nvidia",
            Self::Unspecified => "default",
        }
    }

    fn power_preference(self) -> PowerPreference {
        match self {
            Self::Integrated => PowerPreference::LowPower,
            Self::Discrete => PowerPreference::HighPerformance,
            Self::Unspecified => PowerPreference::None,
        }
    }
}

/// `SIRO_SHELL_GPU=igpu|nvidia` wins, then `WGPU_POWER_PREF`, else integrated.
pub fn preference_from_env(
    siro_shell_gpu: Option<&str>,
    wgpu_power_pref: Option<&str>,
) -> ShellGpuPreference {
    if let Some(raw) = siro_shell_gpu
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        return match raw.to_ascii_lowercase().as_str() {
            "igpu" | "integrated" | "low" => ShellGpuPreference::Integrated,
            "nvidia" | "discrete" | "dgpu" | "high" => ShellGpuPreference::Discrete,
            "none" | "default" => ShellGpuPreference::Unspecified,
            _ => ShellGpuPreference::Integrated,
        };
    }
    match wgpu_power_pref.map(str::trim).map(str::to_ascii_lowercase) {
        Some(value) if value == "low" => ShellGpuPreference::Integrated,
        Some(value) if value == "high" => ShellGpuPreference::Discrete,
        Some(value) if value == "none" => ShellGpuPreference::Unspecified,
        _ => ShellGpuPreference::Integrated,
    }
}

pub fn preference_from_process_env() -> ShellGpuPreference {
    preference_from_env(
        std::env::var("SIRO_SHELL_GPU").ok().as_deref(),
        std::env::var("WGPU_POWER_PREF").ok().as_deref(),
    )
}

pub fn apply_shell_gpu_preference(wgpu_options: &mut egui_wgpu::WgpuConfiguration) {
    let preference = preference_from_process_env();
    let mut setup = match wgpu_options.wgpu_setup.clone() {
        WgpuSetup::CreateNew(create_new) => create_new,
        WgpuSetup::Existing(_) => return,
    };
    setup.power_preference = preference.power_preference();
    setup.native_adapter_selector = Some(adapter_selector(preference));
    wgpu_options.wgpu_setup = WgpuSetup::CreateNew(setup);
    eprintln!(
        "siro-os-shell gpu preference={} power_preference={:?}",
        preference.as_str(),
        preference.power_preference()
    );
}

fn adapter_selector(preference: ShellGpuPreference) -> egui_wgpu::NativeAdapterSelectorMethod {
    Arc::new(move |adapters, surface| select_adapter(preference, adapters, surface))
}

pub fn select_adapter(
    preference: ShellGpuPreference,
    adapters: &[wgpu::Adapter],
    surface: Option<&wgpu::Surface<'_>>,
) -> Result<wgpu::Adapter, String> {
    if adapters.is_empty() {
        return Err("no wgpu adapters available".to_owned());
    }
    let compatible: Vec<&wgpu::Adapter> = adapters
        .iter()
        .filter(|adapter| surface.is_none_or(|target| adapter.is_surface_supported(target)))
        .collect();
    let pool: Vec<&wgpu::Adapter> = if compatible.is_empty() {
        adapters.iter().collect()
    } else {
        compatible
    };

    let preferred = match preference {
        ShellGpuPreference::Integrated => pool
            .iter()
            .copied()
            .find(|adapter| adapter.get_info().device_type == DeviceType::IntegratedGpu)
            .or_else(|| {
                pool.iter()
                    .copied()
                    .find(|adapter| adapter.get_info().device_type != DeviceType::DiscreteGpu)
            }),
        ShellGpuPreference::Discrete => pool.iter().copied().find(|adapter| {
            let info = adapter.get_info();
            info.device_type == DeviceType::DiscreteGpu
                || info.name.to_ascii_lowercase().contains("nvidia")
        }),
        ShellGpuPreference::Unspecified => None,
    };

    let chosen = preferred
        .or_else(|| pool.first().copied())
        .ok_or_else(|| "no compatible wgpu adapter available".to_owned())?;
    if preferred.is_none() && preference != ShellGpuPreference::Unspecified {
        eprintln!(
            "siro-os-shell gpu fallback preference={} adapter={}",
            preference.as_str(),
            chosen.get_info().name
        );
    }
    Ok(chosen.clone())
}

pub fn log_selected_adapter(render_state: &egui_wgpu::RenderState) {
    let info = render_state.adapter.get_info();
    eprintln!(
        "siro-os-shell gpu adapter name={} backend={:?} device_type={:?} vendor={} device={}",
        info.name, info.backend, info.device_type, info.vendor, info.device
    );
}

#[cfg(test)]
mod tests {
    use super::{ShellGpuPreference, preference_from_env};

    #[test]
    fn defaults_to_integrated_gpu() {
        assert_eq!(
            preference_from_env(None, None),
            ShellGpuPreference::Integrated
        );
    }

    #[test]
    fn siro_shell_gpu_overrides_wgpu_power_pref() {
        assert_eq!(
            preference_from_env(Some("nvidia"), Some("low")),
            ShellGpuPreference::Discrete
        );
        assert_eq!(
            preference_from_env(Some("igpu"), Some("high")),
            ShellGpuPreference::Integrated
        );
    }

    #[test]
    fn wgpu_power_pref_is_honored_without_shell_override() {
        assert_eq!(
            preference_from_env(None, Some("high")),
            ShellGpuPreference::Discrete
        );
        assert_eq!(
            preference_from_env(None, Some("low")),
            ShellGpuPreference::Integrated
        );
        assert_eq!(
            preference_from_env(None, Some("none")),
            ShellGpuPreference::Unspecified
        );
    }

    #[test]
    fn unknown_shell_gpu_value_keeps_integrated_preference() {
        assert_eq!(
            preference_from_env(Some("typo"), None),
            ShellGpuPreference::Integrated
        );
    }
}
