//! Select the wgpu adapter for `siro-os-shell`.
//!
//! `scripts/start-siro-os` can pin Sway to the iGPU with `WLR_DRM_DEVICES`, but
//! egui-wgpu 0.31 defaults to `PowerPreference::HighPerformance`, which wakes a
//! discrete NVIDIA GPU. Prefer the integrated GPU unless the operator overrides.
//!
//! The VRM shader reads joints from a vertex-stage storage buffer, so GL and
//! CPU/software adapters are never selected: GL requests zero storage buffers
//! and llvmpipe would render on the CPU.

use eframe::egui_wgpu::{self, WgpuSetup};
use eframe::wgpu::{self, Backend, DeviceType, PowerPreference};
use std::sync::Arc;

/// Vertex-stage storage buffer used by `vrm.wgsl` binding 1.
const MIN_STORAGE_BUFFERS_PER_STAGE: u32 = 1;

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

/// Snapshot of one adapter, used by selection and unit tests.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct AdapterHint {
    pub name: String,
    pub backend: Backend,
    pub device_type: DeviceType,
    pub storage_buffers_per_stage: u32,
}

impl AdapterHint {
    fn from_adapter(adapter: &wgpu::Adapter) -> Self {
        let info = adapter.get_info();
        Self {
            name: info.name,
            backend: info.backend,
            device_type: info.device_type,
            storage_buffers_per_stage: adapter.limits().max_storage_buffers_per_shader_stage,
        }
    }

    fn usable_for_vrm(&self) -> bool {
        self.backend != Backend::Gl
            && self.device_type != DeviceType::Cpu
            && self.storage_buffers_per_stage >= MIN_STORAGE_BUFFERS_PER_STAGE
    }

    fn is_discrete(&self) -> bool {
        self.device_type == DeviceType::DiscreteGpu
            || self.name.to_ascii_lowercase().contains("nvidia")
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
    // Unspecified keeps wgpu's own ranking. Installing a selector here would
    // otherwise take the first enumerated adapter and skip that ranking.
    setup.native_adapter_selector = if preference == ShellGpuPreference::Unspecified {
        None
    } else {
        Some(adapter_selector(preference))
    };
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

/// Rank usable hardware adapters the way wgpu would, after dropping GL/CPU.
pub fn choose_adapter_index(
    preference: ShellGpuPreference,
    hints: &[AdapterHint],
) -> Option<usize> {
    let usable: Vec<usize> = hints
        .iter()
        .enumerate()
        .filter(|(_, hint)| hint.usable_for_vrm())
        .map(|(index, _)| index)
        .collect();
    if usable.is_empty() {
        return None;
    }
    let preferred = match preference {
        ShellGpuPreference::Integrated => usable
            .iter()
            .copied()
            .find(|&index| hints[index].device_type == DeviceType::IntegratedGpu),
        ShellGpuPreference::Discrete => usable
            .iter()
            .copied()
            .find(|&index| hints[index].is_discrete()),
        ShellGpuPreference::Unspecified => None,
    };
    preferred.or_else(|| {
        usable
            .iter()
            .copied()
            .min_by_key(|&index| rank_hint(&hints[index], preference))
    })
}

fn rank_hint(hint: &AdapterHint, preference: ShellGpuPreference) -> u8 {
    match preference {
        ShellGpuPreference::Integrated => match hint.device_type {
            DeviceType::IntegratedGpu => 0,
            // Some drivers report the iGPU as Other rather than IntegratedGpu.
            DeviceType::Other => 1,
            DeviceType::VirtualGpu => 2,
            DeviceType::DiscreteGpu => 3,
            DeviceType::Cpu => 4,
        },
        ShellGpuPreference::Discrete | ShellGpuPreference::Unspecified => match hint.device_type {
            DeviceType::DiscreteGpu => 0,
            DeviceType::IntegratedGpu => 1,
            DeviceType::VirtualGpu => 2,
            DeviceType::Other => 3,
            DeviceType::Cpu => 4,
        },
    }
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
    let hints: Vec<AdapterHint> = pool
        .iter()
        .map(|adapter| AdapterHint::from_adapter(adapter))
        .collect();
    let index = choose_adapter_index(preference, &hints).ok_or_else(|| {
        "no wgpu adapter can run the VRM shader (need a non-GL, non-CPU adapter with vertex storage buffers)"
            .to_owned()
    })?;
    let chosen = pool[index];
    let hint = &hints[index];
    eprintln!(
        "siro-os-shell gpu adapter name={} backend={:?} device_type={:?} preference={}",
        hint.name,
        hint.backend,
        hint.device_type,
        preference.as_str()
    );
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
    use super::{
        AdapterHint, Backend, DeviceType, ShellGpuPreference, choose_adapter_index,
        preference_from_env,
    };

    fn hint(
        name: &str,
        backend: Backend,
        device_type: DeviceType,
        storage_buffers_per_stage: u32,
    ) -> AdapterHint {
        AdapterHint {
            name: name.to_owned(),
            backend,
            device_type,
            storage_buffers_per_stage,
        }
    }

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

    #[test]
    fn integrated_preference_skips_gl_and_cpu_when_igpu_is_unmarked() {
        let hints = [
            hint("llvmpipe", Backend::Vulkan, DeviceType::Cpu, 8),
            hint("AMD Radeon Graphics", Backend::Gl, DeviceType::Other, 0),
            hint(
                "AMD Radeon Graphics (RADV RENOIR)",
                Backend::Vulkan,
                DeviceType::Other,
                8,
            ),
            hint(
                "NVIDIA GeForce RTX 3050",
                Backend::Vulkan,
                DeviceType::DiscreteGpu,
                8,
            ),
        ];
        let index = choose_adapter_index(ShellGpuPreference::Integrated, &hints).unwrap();
        assert_eq!(hints[index].name, "AMD Radeon Graphics (RADV RENOIR)");
    }

    #[test]
    fn integrated_preference_does_not_fall_back_to_software_or_gl() {
        let hints = [
            hint("llvmpipe", Backend::Vulkan, DeviceType::Cpu, 8),
            hint("softpipe", Backend::Gl, DeviceType::Other, 0),
        ];
        assert_eq!(
            choose_adapter_index(ShellGpuPreference::Integrated, &hints),
            None
        );
    }

    #[test]
    fn discrete_preference_picks_nvidia_when_present() {
        let hints = [
            hint(
                "AMD Radeon Graphics",
                Backend::Vulkan,
                DeviceType::IntegratedGpu,
                8,
            ),
            hint(
                "NVIDIA GeForce RTX 3050",
                Backend::Vulkan,
                DeviceType::DiscreteGpu,
                8,
            ),
        ];
        let index = choose_adapter_index(ShellGpuPreference::Discrete, &hints).unwrap();
        assert_eq!(hints[index].device_type, DeviceType::DiscreteGpu);
    }
}
