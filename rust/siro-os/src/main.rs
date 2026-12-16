mod api;
mod ui;

use api::{DEFAULT_BASE_URL, ShellState, spawn_backend};
use egui::{FontData, FontDefinitions, FontFamily};
use std::sync::{Arc, Mutex};
use ui::SiroOsApp;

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
            let state = Arc::new(Mutex::new(ShellState::default()));
            let tx = spawn_backend(base_url.clone(), Arc::clone(&state), cc.egui_ctx.clone());
            Ok(Box::new(SiroOsApp::new(state, tx)))
        }),
    )
}
