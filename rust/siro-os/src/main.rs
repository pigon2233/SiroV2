mod api;
mod audio;
mod ui;
mod vrm;
mod vrma;

use api::{DEFAULT_BASE_URL, ShellState, spawn_backend};
use audio::NativeAudio;
use egui::{FontData, FontDefinitions, FontFamily};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use ui::SiroOsApp;
use vrm::VrmRenderer;

fn configure_cjk_fonts(ctx: &egui::Context) {
    let mut fonts = FontDefinitions::default();
    let candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-DemiLight.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    ];
    for path in candidates {
        if let Ok(bytes) = std::fs::read(path) {
            fonts
                .font_data
                .insert("cjk".to_owned(), Arc::new(FontData::from_owned(bytes)));
            fonts
                .families
                .entry(FontFamily::Proportional)
                .or_default()
                .insert(0, "cjk".to_owned());
            fonts
                .families
                .entry(FontFamily::Monospace)
                .or_default()
                .push("cjk".to_owned());
            break;
        }
    }
    ctx.set_fonts(fonts);
}

fn locate_vrm_model() -> Option<PathBuf> {
    if let Ok(env_path) = std::env::var("SIRO_VRM_PATH") {
        let p = PathBuf::from(env_path);
        if p.is_file() {
            return Some(p);
        }
    }
    let candidates = [
        PathBuf::from("config/body-assets/siro-vrm/model.vrm"),
        PathBuf::from("/home/siro/siro/current/config/body-assets/siro-vrm/model.vrm"),
        PathBuf::from("/home/jasonliao/文件/Siro/SiroV2/config/body-assets/siro-vrm/model.vrm"),
    ];
    candidates.into_iter().find(|p| p.is_file())
}

fn locate_motions_dir() -> Option<PathBuf> {
    if let Ok(env_path) = std::env::var("SIRO_VRM_MOTIONS_DIR") {
        let p = PathBuf::from(env_path);
        if p.is_dir() {
            return Some(p);
        }
    }
    let candidates = [
        PathBuf::from("models/vrm-renderer/motions"),
        PathBuf::from("/home/siro/siro/current/models/vrm-renderer/motions"),
        PathBuf::from("/home/jasonliao/文件/Siro/SiroV2/models/vrm-renderer/motions"),
    ];
    candidates.into_iter().find(|p| p.is_dir())
}

fn main() -> eframe::Result {
    let base_url =
        std::env::var("SIRO_GATEWAY_URL").unwrap_or_else(|_| DEFAULT_BASE_URL.to_string());
    let native_options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("SIRO OS")
            .with_app_id("siro-os-shell")
            .with_inner_size([1440.0, 900.0]),
        ..Default::default()
    };

    eframe::run_native(
        "SIRO OS",
        native_options,
        Box::new(move |cc| {
            configure_cjk_fonts(&cc.egui_ctx);
            cc.egui_ctx.set_visuals(egui::Visuals::dark());

            let motions_dir = locate_motions_dir();
            let mut loaded_vrm = None;
            let mut vrm_err = None;
            if let Some(rs) = &cc.wgpu_render_state {
                match locate_vrm_model() {
                    Some(path) => match VrmRenderer::load(
                        &path,
                        motions_dir.as_deref(),
                        &rs.device,
                        &rs.queue,
                    ) {
                        Ok(r) => loaded_vrm = Some(r),
                        Err(e) => vrm_err = Some(e),
                    },
                    None => {
                        vrm_err = Some(
                            "找不到 model.vrm（可設 SIRO_VRM_PATH 指定路徑）".to_string(),
                        );
                    }
                }
            } else {
                vrm_err = Some("wgpu render state unavailable".to_string());
            }

            let state = Arc::new(Mutex::new(ShellState::default()));
            let audio = NativeAudio::default();
            let tx = spawn_backend(
                base_url.clone(),
                Arc::clone(&state),
                audio.clone(),
                cc.egui_ctx.clone(),
            );
            Ok(Box::new(SiroOsApp::new(state, tx, audio, loaded_vrm, vrm_err)))
        }),
    )
}
