use crate::api::{ShellState, UiCommand};
use crate::audio::NativeAudio;
use crate::vrm::VrmRenderer;
use crate::vrma::MENU_GESTURES;
use egui::{Color32, CornerRadius, Frame, Pos2, Rect, RichText, Stroke, Vec2};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::mpsc;

const SNOOZE_SECONDS: u64 = 3 * 3600;

const GLASS_BG: Color32 = Color32::from_rgba_premultiplied(8, 13, 22, 198);
const GLASS_SUBTLE: Color32 = Color32::from_rgba_premultiplied(11, 18, 30, 170);
const BORDER_GLOW: Color32 = Color32::from_rgba_premultiplied(56, 189, 248, 85);
const ACCENT_CYAN: Color32 = Color32::from_rgb(56, 189, 248);
const ACCENT_EMERALD: Color32 = Color32::from_rgb(16, 185, 129);
const ACCENT_AMBER: Color32 = Color32::from_rgb(245, 158, 11);
const ACCENT_ROSE: Color32 = Color32::from_rgb(244, 63, 94);
const TEXT_PRIMARY: Color32 = Color32::from_rgb(236, 242, 250);
const TEXT_MUTED: Color32 = Color32::from_rgb(148, 163, 184);

/// Distance of the command strip from the bottom edge, and its maximum height.
const STRIP_MARGIN: f32 = 8.0;
const STRIP_HEIGHT: f32 = 44.0;
/// Bottom / top bands covered by the command strip and the top bar; SIRO stands between them.
const STAGE_BOTTOM_INSET: f32 = STRIP_MARGIN + STRIP_HEIGHT + 8.0;
const STAGE_TOP_INSET: f32 = 50.0;
const SIDE_MARGIN: f32 = 14.0;

/// Width of the free column on each side of SIRO's body.
fn side_column_width(screen: Vec2) -> f32 {
    let body_half = crate::vrm::body_half_width(screen, STAGE_TOP_INSET, STAGE_BOTTOM_INSET);
    (screen.x * 0.5 - body_half - SIDE_MARGIN * 2.0).clamp(180.0, 420.0)
}

pub struct SiroOsApp {
    state: Arc<Mutex<ShellState>>,
    tx: mpsc::UnboundedSender<UiCommand>,
    audio: NativeAudio,
    vrm: Option<VrmRenderer>,
    vrm_error: Option<String>,
    motions_warning: Option<String>,
    started_at: Instant,
    input: String,
    question_draft: String,
    snoozed_questions: HashMap<String, u64>,
    cached_state: ShellState,
    cached_version: u64,
    show_hud: bool,
    show_chat_history: bool,
    show_companion_core: bool,
    show_gesture_menu: bool,
    strip_collapsed: bool,
    last_pointer_pos: Option<Pos2>,
    last_user_activity_at: f32,
}

fn snooze_file_path() -> PathBuf {
    if let Ok(xdg) = std::env::var("XDG_STATE_HOME")
        && !xdg.trim().is_empty()
    {
        return PathBuf::from(xdg).join("siro-os/snooze.json");
    }
    if let Ok(home) = std::env::var("HOME") {
        return PathBuf::from(home).join(".local/state/siro-os/snooze.json");
    }
    std::env::temp_dir().join("siro-os-snooze.json")
}

fn now_epoch() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn load_snoozes() -> HashMap<String, u64> {
    let path = snooze_file_path();
    let Ok(raw) = std::fs::read_to_string(path) else {
        return HashMap::new();
    };
    let mut map: HashMap<String, u64> = serde_json::from_str(&raw).unwrap_or_default();
    let now = now_epoch();
    map.retain(|_, &mut until| until > now);
    map
}

fn save_snoozes(map: &HashMap<String, u64>) {
    let path = snooze_file_path();
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    if let Ok(json) = serde_json::to_string_pretty(map) {
        let _ = std::fs::write(path, json);
    }
}

fn motions_warning(dir: Option<&std::path::Path>, clips: usize) -> Option<String> {
    match dir {
        None => Some("⚠ 找不到 motions 目錄，SIRO 不會有動作".to_string()),
        Some(d) if clips == 0 => Some(format!("⚠ 動作包是空的（0 clips）：{}", d.display())),
        Some(_) => None,
    }
}

impl SiroOsApp {
    pub fn new(
        state: Arc<Mutex<ShellState>>,
        tx: mpsc::UnboundedSender<UiCommand>,
        audio: NativeAudio,
        vrm: Option<VrmRenderer>,
        vrm_error: Option<String>,
        motions_dir: Option<PathBuf>,
    ) -> Self {
        let motions_warning = vrm
            .as_ref()
            .and_then(|v| motions_warning(motions_dir.as_deref(), v.loaded_clip_count()));
        Self {
            state,
            tx,
            audio,
            vrm,
            vrm_error,
            motions_warning,
            started_at: Instant::now(),
            input: String::new(),
            question_draft: String::new(),
            snoozed_questions: load_snoozes(),
            cached_state: ShellState::default(),
            cached_version: 0,
            show_hud: true,
            show_chat_history: false,
            show_companion_core: false,
            show_gesture_menu: false,
            strip_collapsed: false,
            last_pointer_pos: None,
            last_user_activity_at: 0.0,
        }
    }

    fn send_cmd(&self, cmd: UiCommand) {
        let _ = self.tx.send(cmd);
    }
}

impl eframe::App for SiroOsApp {
    fn update(&mut self, ctx: &egui::Context, frame: &mut eframe::Frame) {
        // Only clone ShellState when its version changed (zero per-frame deep clones while idle!)
        let spoken_cue = {
            let mut guard = self.state.lock().unwrap();
            let cue = guard.last_spoken_for_gesture.take();
            if guard.version != self.cached_version {
                self.cached_state = guard.clone();
                self.cached_version = guard.version;
            }
            cue
        };
        let snap = self.cached_state.clone();
        let audio_playing = self.audio.is_playing();
        // The voice only starts after the text stream has ended, so both count as speaking.
        let is_speaking = audio_playing || (snap.is_streaming && !snap.streaming_reply.is_empty());
        let elapsed = self.started_at.elapsed().as_secs_f32();
        if let Some(vrm) = self.vrm.as_mut() {
            vrm.set_emotion(&snap.emotion_name, snap.emotion_intensity);
            if let Some(text) = spoken_cue {
                vrm.trigger_speech_gesture(&text, elapsed);
            }
        }

        // F9 toggles spatial HUD panels so user can enjoy pure full-screen 3D VRM anytime
        if ctx.input(|i| i.key_pressed(egui::Key::F9)) {
            self.show_hud = !self.show_hud;
        }

        // Track live user interaction so SIRO wakes up & opens her eyes whenever you are here
        let had_input = ctx.input(|i| {
            !i.events.is_empty() || i.pointer.any_click() || i.pointer.delta().length_sq() > 0.5
        });
        if had_input || snap.is_streaming || audio_playing || self.audio.is_vad_speaking()
        {
            self.last_user_activity_at = elapsed;
        }
        let user_awake = (elapsed - self.last_user_activity_at) <= 180.0
            || snap.is_streaming
            || snap.brain.busy
            || audio_playing;
        let effective_pose = if snap.avatar.pose == "sleep" && user_awake {
            "idle"
        } else {
            snap.avatar.pose.as_str()
        };

        // Adaptive FPS: 30 fps when speaking/busy/typing/tracking cursor, 12 fps (~83ms) when calm idle
        let cursor_active = self
            .vrm
            .as_ref()
            .is_some_and(|v| v.is_cursor_active(elapsed));
        let text_focused = ctx.wants_keyboard_input();
        let active_motion = snap.is_streaming
            || snap.brain.busy
            || audio_playing
            || cursor_active
            || text_focused
            || had_input
            || effective_pose != "idle";
        let frame_ms = if active_motion { 33 } else { 83 };
        ctx.request_repaint_after(std::time::Duration::from_millis(frame_ms));

        // ---- 1. FULL-SCREEN 3D VRM STAGE (ALWAYS THE HERO OF SIRO OS) ------------------
        egui::CentralPanel::default()
            .frame(Frame::NONE.fill(Color32::from_rgb(14, 18, 28)))
            .show(ctx, |ui| {
                let rect = ui.max_rect();
                let ppp = ctx.pixels_per_point();
                let px_w = (rect.width() * ppp).round() as u32;
                let px_h = (rect.height() * ppp).round() as u32;

                // Fixed full-body stage: cursor look-at + tap to pat/poke + right-click gesture menu
                // (no drag-orbit or scroll-zoom so full body stays cleanly framed)
                let stage_resp = ui.interact(
                    rect,
                    ui.id().with("vrm_stage_interact"),
                    egui::Sense::click(),
                );
                if let Some(vrm) = self.vrm.as_mut() {
                    if let Some(ptr) = ctx.input(|i| i.pointer.latest_pos())
                        && self.last_pointer_pos != Some(ptr)
                    {
                        self.last_pointer_pos = Some(ptr);
                        let nx = ((ptr.x - rect.center().x) / (rect.width() * 0.5).max(1.0))
                            .clamp(-1.0, 1.0);
                        let ny = ((rect.center().y - ptr.y) / (rect.height() * 0.5).max(1.0))
                            .clamp(-1.0, 1.0);
                        vrm.set_cursor_look(nx, ny, elapsed);
                    }
                    if stage_resp.clicked()
                        && let Some(pos) = stage_resp.interact_pointer_pos()
                    {
                        let rel_y = (pos.y - rect.top()) / rect.height().max(1.0);
                        if rel_y < 0.34 {
                            vrm.perform_gesture("pat", elapsed);
                        } else {
                            vrm.perform_gesture("poke", elapsed);
                        }
                    }
                    stage_resp.context_menu(|ui| {
                        ui.label(RichText::new("SIRO 動作選單").color(ACCENT_CYAN).strong());
                        ui.separator();
                        for &(id, label) in MENU_GESTURES {
                            if ui.button(label).clicked() {
                                vrm.perform_gesture(id, elapsed);
                                ui.close_menu();
                            }
                        }
                    });

                    if let Some(rs) = frame.wgpu_render_state() {
                        let mouth_level = self.audio.current_mouth_level();
                        let tex_id = vrm.render_to_texture(
                            rs,
                            px_w,
                            px_h,
                            elapsed,
                            effective_pose,
                            is_speaking,
                            snap.brain.busy,
                            mouth_level,
                            STAGE_TOP_INSET / rect.height().max(1.0),
                            STAGE_BOTTOM_INSET / rect.height().max(1.0),
                        );
                        ui.painter().image(
                            tex_id,
                            rect,
                            Rect::from_min_max(Pos2::ZERO, Pos2::new(1.0, 1.0)),
                            Color32::WHITE,
                        );
                    }
                } else {
                    ui.vertical_centered(|ui| {
                        ui.add_space(rect.height() * 0.4);
                        ui.label(
                            RichText::new("SIRO OS // 3D VRM 未載入")
                                .color(ACCENT_AMBER)
                                .size(20.0)
                                .strong(),
                        );
                        if let Some(err) = &self.vrm_error {
                            ui.label(RichText::new(err).color(TEXT_MUTED));
                        }
                    });
                }
            });

        // ---- 2. FLOATING TOP NEURAL BAR ------------------------------------------------
        egui::Area::new(egui::Id::new("siro_top_bar"))
            .anchor(egui::Align2::CENTER_TOP, Vec2::new(0.0, 8.0))
            .show(ctx, |ui| {
                let max_w = (ctx.screen_rect().width() - 24.0).max(400.0);
                Frame::new()
                    .fill(GLASS_BG)
                    .corner_radius(CornerRadius::same(10))
                    .inner_margin(egui::Margin::symmetric(12, 6))
                    .stroke(Stroke::new(1.0_f32, BORDER_GLOW))
                    .show(ui, |ui| {
                        ui.set_width(max_w);
                        ui.horizontal(|ui| {
                            let dot = if snap.connected {
                                if snap.brain.busy || snap.is_streaming {
                                    ACCENT_EMERALD
                                } else {
                                    ACCENT_CYAN
                                }
                            } else {
                                ACCENT_ROSE
                            };
                            if ui
                                .button(RichText::new("◉ SIRO OS").color(dot).strong().size(13.5))
                                .clicked()
                            {
                                self.send_cmd(UiCommand::OsCommand {
                                    action: "focus_home".to_string(),
                                    target: String::new(),
                                });
                            }
                            ui.separator();

                            for win in snap.windows.iter().take(5) {
                                let name = truncate(&win.name, 14);
                                let lbl = RichText::new(format!("[{}] {name}", win.workspace))
                                    .color(if win.focused { ACCENT_CYAN } else { TEXT_MUTED })
                                    .size(11.5);
                                if ui.button(lbl).clicked() {
                                    self.send_cmd(UiCommand::OsCommand {
                                        action: "focus_window".to_string(),
                                        target: win.id.to_string(),
                                    });
                                }
                            }
                            if ui.small_button("◫ 並肩").clicked() {
                                self.send_cmd(UiCommand::OsCommand {
                                    action: "split_side_by_side".to_string(),
                                    target: String::new(),
                                });
                            }
                            if ui.small_button("終端").clicked() {
                                self.send_cmd(UiCommand::OsCommand {
                                    action: "launch".to_string(),
                                    target: "terminal".to_string(),
                                });
                            }
                            if ui.small_button("瀏覽器").clicked() {
                                self.send_cmd(UiCommand::OsCommand {
                                    action: "launch".to_string(),
                                    target: "browser".to_string(),
                                });
                            }

                            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                let now = chrono::Local::now().format("%H:%M").to_string();
                                ui.label(RichText::new(now).color(TEXT_PRIMARY).monospace().strong());
                                if ui
                                    .small_button(if self.show_hud { "HUD ON" } else { "HUD OFF" })
                                    .clicked()
                                {
                                    self.show_hud = !self.show_hud;
                                }
                                let gest_txt = if snap.gesture_enabled {
                                    RichText::new("🖐 手勢 ON").color(ACCENT_EMERALD).size(11.5)
                                } else {
                                    RichText::new("🖐 手勢 OFF").color(TEXT_MUTED).size(11.5)
                                };
                                if ui
                                    .small_button(gest_txt)
                                    .on_hover_text(
                                        "0-AI 本機手勢控制（關閉即釋放鏡頭）\n✋ 張開手掌 0.6s：暫停／恢復語音\n👍 比讚 0.6s：切回 SIRO 主畫面",
                                    )
                                    .clicked()
                                {
                                    self.send_cmd(UiCommand::ToggleGesture);
                                }
                                // Power profile quick cycle
                                let prof = if snap.host.power_profile.is_empty() {
                                    "balanced"
                                } else {
                                    snap.host.power_profile.as_str()
                                };
                                let next_prof = match prof {
                                    "balanced" => "power-saver",
                                    "power-saver" => "performance",
                                    _ => "balanced",
                                };
                                if ui.small_button(format!("⚡{prof}")).clicked() {
                                    self.send_cmd(UiCommand::SystemAction {
                                        action: "power_profile".to_string(),
                                        value: next_prof.to_string(),
                                    });
                                }
                                if let Some(t) = snap.host.temp_c {
                                    let tc = if t >= 82.0 { ACCENT_ROSE } else { TEXT_MUTED };
                                    ui.label(
                                        RichText::new(format!("{t:.0}°C"))
                                            .color(tc)
                                            .monospace()
                                            .size(11.5),
                                    );
                                }
                                if let Some(cpu) = snap.cpu_pct {
                                    ui.label(
                                        RichText::new(format!("CPU {cpu:.0}%"))
                                            .color(TEXT_MUTED)
                                            .monospace()
                                            .size(11.5),
                                    );
                                }
                                let badge = format_cooldown_badge(&snap.brain);
                                ui.label(RichText::new(badge).color(ACCENT_AMBER).size(11.5));
                            });
                        });
                    });
            });

        // ---- 3. FLOATING LEFT TELEMETRY PILL (S.I.R.O CORES + REAL ACTION) -------------
        if self.show_hud {
            egui::Area::new(egui::Id::new("siro_left_hud"))
                .anchor(egui::Align2::LEFT_TOP, Vec2::new(14.0, 56.0))
                .show(ctx, |ui| {
                    Frame::new()
                        .fill(GLASS_SUBTLE)
                        .corner_radius(CornerRadius::same(10))
                        .inner_margin(egui::Margin::same(10))
                        .stroke(Stroke::new(1.0_f32, BORDER_GLOW))
                        .show(ui, |ui| {
                            ui.set_width(250.0);
                            let act_line = if !snap.avatar.caption.is_empty() {
                                snap.avatar.caption.clone()
                            } else if snap.is_streaming {
                                "正在回應你".to_string()
                            } else if snap.brain.busy {
                                "正在背景處理任務".to_string()
                            } else {
                                format!("待命中（{}）", snap.avatar.pose)
                            };
                            ui.label(RichText::new("S.I.R.O // STATUS").color(ACCENT_CYAN).strong().size(11.5));
                            ui.label(RichText::new(act_line).color(TEXT_PRIMARY).size(12.5));
                            if let Some(vrm) = &self.vrm {
                                ui.label(
                                    RichText::new(format!("動作包 {} clips", vrm.loaded_clip_count()))
                                        .color(if self.motions_warning.is_some() {
                                            ACCENT_ROSE
                                        } else {
                                            TEXT_MUTED
                                        })
                                        .size(10.8),
                                );
                            }
                            ui.separator();

                            // Main + 3 background workers
                            ui.horizontal(|ui| {
                                ui.label(RichText::new("主腦").strong().size(12.0));
                                ui.label(
                                    RichText::new(if snap.brain.busy { "運作中" } else { "待命" })
                                        .color(if snap.brain.busy { ACCENT_EMERALD } else { ACCENT_CYAN })
                                        .size(12.0),
                                );
                            });
                            for w in &snap.brain.workers {
                                ui.horizontal(|ui| {
                                    ui.label(RichText::new(format!("• {}", w.name)).size(11.5));
                                    ui.label(
                                        RichText::new(if w.busy { "執行中" } else { "待命" })
                                            .color(if w.busy { ACCENT_EMERALD } else { TEXT_MUTED })
                                            .size(11.5),
                                    );
                                });
                            }
                            for t in snap.brain.tasks.iter().take(3) {
                                ui.label(
                                    RichText::new(format!("▶ [{}s] {}", t.elapsed_s, truncate(&t.task, 28)))
                                        .color(ACCENT_EMERALD)
                                        .size(11.0),
                                );
                            }
                            if snap.brain.cooldown_until.is_some() {
                                ui.label(
                                    RichText::new("⏳ 額度冷卻中（任務排隊，恢復後自動續跑）")
                                        .color(ACCENT_ROSE)
                                        .size(10.8),
                                );
                            }
                            if snap.brain.queued_db > 0 {
                                ui.label(
                                    RichText::new(format!("📋 佇列待執行：{} 件", snap.brain.queued_db))
                                        .color(ACCENT_CYAN)
                                        .size(10.8),
                                );
                            }
                            if let Some(usage) = &snap.brain.usage {
                                ui.add_space(3.0);
                                ui.label(
                                    RichText::new(format!(
                                        "今日 {} 次 (${:.2}) · 週 {} 次 (${:.2})",
                                        usage.today.calls,
                                        usage.today.cost_usd,
                                        usage.week.calls,
                                        usage.week.cost_usd
                                    ))
                                    .color(TEXT_MUTED)
                                    .monospace()
                                    .size(10.5),
                                );
                            }

                            ui.add_space(4.0);
                            if ui
                                .small_button(if self.show_companion_core {
                                    "▾ SIRO 2.1 核心"
                                } else {
                                    "▸ SIRO 2.1 核心"
                                })
                                .clicked()
                            {
                                self.show_companion_core = !self.show_companion_core;
                            }
                            if self.show_companion_core {
                                for (k, v) in &snap.companion.flags {
                                    ui.horizontal(|ui| {
                                        ui.label(RichText::new(k).monospace().size(10.5));
                                        ui.label(
                                            RichText::new(if *v { "ON" } else { "OFF" })
                                                .color(if *v { ACCENT_EMERALD } else { TEXT_MUTED })
                                                .size(10.5),
                                        );
                                    });
                                }
                            }
                        });
                });

            // ---- 4. FLOATING RIGHT RAW EXECUTION STREAM -------------------------------
            egui::Area::new(egui::Id::new("siro_right_raw"))
                .anchor(egui::Align2::RIGHT_TOP, Vec2::new(-14.0, 56.0))
                .show(ctx, |ui| {
                    Frame::new()
                        .fill(GLASS_SUBTLE)
                        .corner_radius(CornerRadius::same(10))
                        .inner_margin(egui::Margin::same(10))
                        .stroke(Stroke::new(1.0_f32, BORDER_GLOW))
                        .show(ui, |ui| {
                            ui.set_width(330.0);
                            ui.horizontal(|ui| {
                                ui.label(
                                    RichText::new("RAW STREAM")
                                        .color(ACCENT_CYAN)
                                        .strong()
                                        .size(11.5),
                                );
                                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                                    if ui
                                        .small_button(RichText::new("停止背景").color(ACCENT_ROSE))
                                        .clicked()
                                    {
                                        self.send_cmd(UiCommand::StopBackground);
                                    }
                                    ui.label(
                                        RichText::new(format!("Q:{}", snap.queue_len))
                                            .color(TEXT_MUTED)
                                            .monospace()
                                            .size(11.0),
                                    );
                                });
                            });
                            ui.separator();
                            egui::ScrollArea::vertical()
                                .max_height(280.0)
                                .stick_to_bottom(true)
                                .show(ui, |ui| {
                                    if snap.events.is_empty() {
                                        ui.label(RichText::new("等待執行串流…").color(TEXT_MUTED).size(11.0));
                                    } else {
                                        for ev in snap.events.iter().rev().take(40).rev() {
                                            ui.label(
                                                RichText::new(format!(
                                                    "[{}] {}",
                                                    ev.source,
                                                    truncate(&ev.title, 44)
                                                ))
                                                .color(if ev.source == "main" {
                                                    ACCENT_CYAN
                                                } else {
                                                    ACCENT_EMERALD
                                                })
                                                .monospace()
                                                .size(10.5),
                                            );
                                            if !ev.detail.is_empty() {
                                                ui.label(
                                                    RichText::new(truncate(&ev.detail, 90))
                                                        .color(TEXT_MUTED)
                                                        .monospace()
                                                        .size(10.0),
                                                );
                                            }
                                        }
                                    }
                                });
                        });
                });
        }

        // ---- 5. BOTTOM COMMAND STRIP + LEFT SUBTITLE COLUMN (both clear of SIRO's body) ----
        let screen = ctx.screen_rect().size();
        let column_w = side_column_width(screen);
        let above_strip = -(STAGE_BOTTOM_INSET + 4.0);
        egui::Area::new(egui::Id::new("siro_bottom_voice_bar"))
            .anchor(egui::Align2::CENTER_BOTTOM, Vec2::new(0.0, -STRIP_MARGIN))
            .show(ctx, |ui| {
                if self.strip_collapsed {
                    if ui.button("展開輸入列").clicked() {
                        self.strip_collapsed = false;
                    }
                    return;
                }
                let bar_w = (screen.x * 0.56).clamp(480.0, 780.0);
                // Keep this row's widgets fixed: an optional widget here would rename the input,
                // dropping focus and aborting IME composition. Status lines go in the column.
                Frame::new()
                    .fill(GLASS_BG)
                    .corner_radius(CornerRadius::same(12))
                    .inner_margin(egui::Margin::symmetric(10, 6))
                    .stroke(Stroke::new(1.0_f32, BORDER_GLOW))
                    .show(ui, |ui| {
                        ui.set_width(bar_w);
                        ui.horizontal(|ui| {
                            let auto_lbl = if !snap.auto_stt_enabled {
                                "🎙 手動"
                            } else if self.audio.is_vad_speaking() {
                                "🎙 收音中"
                            } else if self.audio.is_mic_hot() {
                                "🎙 自動●"
                            } else {
                                "🎙 自動"
                            };
                            let auto_color = if snap.auto_stt_enabled && snap.microphone_allowed
                            {
                                ACCENT_EMERALD
                            } else {
                                TEXT_MUTED
                            };
                            if ui
                                .button(RichText::new(auto_lbl).color(auto_color))
                                .on_hover_text("切換免手動自動收音（VAD）")
                                .clicked()
                            {
                                self.send_cmd(UiCommand::ToggleAutoStt);
                            }
                            let mic_lbl = if snap.is_recording { "⏹" } else { "🎤" };
                            let mic_color = if snap.is_recording { ACCENT_ROSE } else { ACCENT_CYAN };
                            if ui
                                .button(RichText::new(mic_lbl).color(mic_color))
                                .on_hover_text("手動按一下錄音／再按送出")
                                .clicked()
                            {
                                self.send_cmd(UiCommand::ToggleMic);
                            }
                            let spk_lbl = if snap.voice_enabled { "🔊" } else { "🔇" };
                            if ui.button(spk_lbl).clicked() {
                                self.send_cmd(UiCommand::ToggleVoice);
                            }
                            if ui.button("紀錄").clicked() {
                                self.show_chat_history = !self.show_chat_history;
                            }
                            if ui.button("動作").clicked() {
                                self.show_gesture_menu = !self.show_gesture_menu;
                            }

                            if ui.button("收起").on_hover_text("收起輸入列").clicked() {
                                self.strip_collapsed = true;
                            }

                            let edit = egui::TextEdit::singleline(&mut self.input)
                                .id(egui::Id::new("siro_chat_input"))
                                .hint_text("對 SIRO 說話、下系統指令，或 Enter 送出…")
                                .desired_width((bar_w - 310.0).max(140.0));
                            let resp = ui.add(edit);
                            let enter =
                                resp.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
                            if (enter || ui.button("送出").clicked()) && !self.input.trim().is_empty() {
                                let msg = std::mem::take(&mut self.input);
                                self.send_cmd(UiCommand::SendChat(msg));
                                resp.request_focus();
                            }
                        });
                    });
            });

        let subtitle = if !snap.streaming_reply.is_empty() {
            Some(snap.streaming_reply.as_str())
        } else {
            snap.chat
                .iter()
                .rev()
                .find(|m| m.role != "user")
                .map(|m| m.text.as_str())
        };
        let mut status: Vec<(String, Color32)> = Vec::new();
        if let Some(warn) = &self.motions_warning {
            status.push((warn.clone(), ACCENT_ROSE));
        }
        if snap.connected && snap.auto_stt_enabled && snap.microphone_allowed {
            use crate::audio::Mode;
            match snap.duplex {
                Mode::Aec if !self.audio.aec_ready() => status.push((
                    "回音消除尚未就緒，播放時暫停收音".into(), ACCENT_ROSE,
                )),
                Mode::Aec => status.push(("回音消除已接通 · 可插話".into(), ACCENT_EMERALD)),
                Mode::Headphones => status.push(("耳機插話模式 · 請勿外放".into(), ACCENT_CYAN)),
                Mode::Off => {}
            }
        }
        if !snap.route_notice.is_empty() {
            status.push((truncate(&snap.route_notice, 90), ACCENT_CYAN));
        }
        if !snap.stt_status.is_empty() {
            status.push((snap.stt_status.clone(), ACCENT_EMERALD));
        } else if self.audio.is_vad_speaking() {
            status.push(("● 正在聽你說話…".to_string(), ACCENT_EMERALD));
        }
        if snap.is_streaming && snap.streaming_reply.is_empty() {
            status.push(("SIRO 正在想…".to_string(), ACCENT_CYAN));
        }
        if let Some(err) = &snap.gateway_error {
            status.push((format!("⚠ {err}"), ACCENT_ROSE));
        }
        let show_history = self.show_chat_history && !snap.chat.is_empty();
        let mut column_top = above_strip;
        if show_history || subtitle.is_some() || !status.is_empty() {
            let column = egui::Area::new(egui::Id::new("siro_subtitle_column"))
                .anchor(egui::Align2::LEFT_BOTTOM, Vec2::new(SIDE_MARGIN, above_strip))
                .show(ctx, |ui| {
                    Frame::new()
                        .fill(GLASS_BG)
                        .corner_radius(CornerRadius::same(12))
                        .inner_margin(egui::Margin::symmetric(12, 8))
                        .stroke(Stroke::new(
                            1.0_f32,
                            if snap.is_streaming { ACCENT_EMERALD } else { BORDER_GLOW },
                        ))
                        .show(ui, |ui| {
                            ui.set_width(column_w - 24.0);
                            for (line, color) in &status {
                                ui.label(RichText::new(line).color(*color).size(11.5));
                            }
                            egui::ScrollArea::vertical()
                                .max_height(screen.y * 0.26)
                                .min_scrolled_height(screen.y * 0.26)
                                .stick_to_bottom(true)
                                .show(ui, |ui| {
                                    if show_history {
                                        for msg in snap.chat.iter().rev().take(16).rev() {
                                            let (who, c) = if msg.role == "user" {
                                                ("庫洛米", ACCENT_AMBER)
                                            } else {
                                                ("SIRO", ACCENT_CYAN)
                                            };
                                            ui.horizontal_wrapped(|ui| {
                                                ui.label(
                                                    RichText::new(format!("{who}："))
                                                        .color(c)
                                                        .strong()
                                                        .size(12.5),
                                                );
                                                ui.label(
                                                    RichText::new(&msg.text)
                                                        .color(TEXT_PRIMARY)
                                                        .size(12.5),
                                                );
                                            });
                                        }
                                        if !snap.streaming_reply.is_empty() {
                                            ui.label(
                                                RichText::new(&snap.streaming_reply)
                                                    .color(TEXT_PRIMARY)
                                                    .size(12.5),
                                            );
                                        }
                                    } else if let Some(line) = subtitle {
                                        ui.label(RichText::new(line).color(TEXT_PRIMARY).size(14.5));
                                    }
                                });
                        });
                });
            column_top = column.response.rect.top() - screen.y - 8.0;
        }

        if self.show_gesture_menu
            && let Some(vrm) = self.vrm.as_mut()
        {
            egui::Window::new(format!("🎭 動作包（{} clips）", vrm.loaded_clip_count()))
                .anchor(egui::Align2::RIGHT_CENTER, Vec2::new(-SIDE_MARGIN, 60.0))
                .collapsible(false)
                .resizable(false)
                .show(ctx, |ui| {
                    ui.horizontal_wrapped(|ui| {
                        ui.set_max_width(column_w - 24.0);
                        for &(id, label) in MENU_GESTURES {
                            if ui.button(label).clicked() {
                                vrm.perform_gesture(id, elapsed);
                            }
                        }
                    });
                });
        }

        // ---- 6. NON-FOCUS-STEALING PROJECTION CARDS (questions.md + SIRO pushes) -------
        let now_sec = now_epoch();
        let pending_q = snap
            .questions
            .iter()
            .find(|q| {
                !q.answered
                    && self
                        .snoozed_questions
                        .get(&q.id)
                        .copied()
                        .unwrap_or(0)
                        <= now_sec
            })
            .cloned();

        if let Some(q) = pending_q {
            egui::Window::new("💬 待你回答（questions.md）")
                .anchor(egui::Align2::RIGHT_BOTTOM, Vec2::new(-SIDE_MARGIN, above_strip))
                .collapsible(true)
                .resizable(false)
                .default_width(column_w - 14.0)
                .show(ctx, |ui| {
                    ui.set_max_width(column_w - 14.0);
                    ui.label(RichText::new(&q.title).color(ACCENT_AMBER).strong());
                    ui.label(RichText::new(truncate(&q.body, 220)).color(TEXT_PRIMARY).size(12.0));
                    ui.add_space(4.0);
                    ui.add(
                        egui::TextEdit::singleline(&mut self.question_draft)
                            .id(egui::Id::new("siro_question_input"))
                            .hint_text("輸入回覆（按下送出才寫入）…")
                            .desired_width(column_w - 24.0),
                    );
                    ui.horizontal(|ui| {
                        if ui.button("送出").clicked() && !self.question_draft.trim().is_empty() {
                            let txt = std::mem::take(&mut self.question_draft);
                            self.send_cmd(UiCommand::AnswerQuestion {
                                id: q.id.clone(),
                                action: "answer".to_string(),
                                text: txt,
                            });
                        }
                        if ui.button("稍後").clicked() {
                            self.snoozed_questions
                                .insert(q.id.clone(), now_epoch() + SNOOZE_SECONDS);
                            save_snoozes(&self.snoozed_questions);
                        }
                        if ui.button("略過").clicked() {
                            self.send_cmd(UiCommand::AnswerQuestion {
                                id: q.id.clone(),
                                action: "skip".to_string(),
                                text: String::new(),
                            });
                        }
                    });
                });
        }

        if let Some(card) = snap.projections.last().cloned() {
            egui::Window::new(format!("📌 {}", card.title))
                .anchor(egui::Align2::LEFT_BOTTOM, Vec2::new(SIDE_MARGIN, column_top))
                .collapsible(true)
                .resizable(false)
                .default_width(column_w - 14.0)
                .show(ctx, |ui| {
                    ui.set_max_width(column_w - 14.0);
                    egui::ScrollArea::vertical().max_height(screen.y * 0.22).show(ui, |ui| {
                        ui.label(RichText::new(&card.body).color(TEXT_PRIMARY).size(12.5));
                    });
                    ui.horizontal(|ui| {
                        ui.label(RichText::new(&card.created_at).color(TEXT_MUTED).size(10.5));
                        if ui.small_button("關閉").clicked() {
                            self.send_cmd(UiCommand::DismissProjection(card.id));
                        }
                    });
                });
        }
    }
}

fn format_cooldown_badge(brain: &crate::api::BrainStatus) -> String {
    if let Some(raw) = &brain.cooldown_until {
        let until_ts = raw.as_f64().or_else(|| {
            raw.as_str()
                .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
                .map(|dt| dt.timestamp() as f64)
        });
        if let Some(until) = until_ts {
            let now = chrono::Utc::now().timestamp() as f64;
            let rem = (until - now).max(0.0) as u64;
            if rem > 0 {
                let mins = rem / 60;
                let hrs = mins / 60;
                return format!("冷卻 {hrs}h{}m", mins % 60);
            }
        }
    }
    if brain.enabled {
        "Claude ON".to_string()
    } else {
        "離線".to_string()
    }
}

fn truncate(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        s.to_string()
    } else {
        format!("{}…", s.chars().take(max_chars).collect::<String>())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    #[test]
    fn motions_warning_covers_missing_dir_and_empty_pack() {
        assert!(motions_warning(None, 0).unwrap().contains("找不到"));
        assert!(motions_warning(Some(Path::new("/m")), 0).unwrap().contains("0 clips"));
        assert!(motions_warning(Some(Path::new("/m")), 37).is_none());
    }

    #[test]
    fn side_columns_never_reach_the_body_on_laptop_screens() {
        for (w, h) in [(1280.0, 720.0), (1440.0, 900.0), (1920.0, 1080.0), (2560.0, 1440.0)] {
            let screen = Vec2::new(w, h);
            let body = crate::vrm::body_half_width(screen, STAGE_TOP_INSET, STAGE_BOTTOM_INSET);
            assert!(SIDE_MARGIN + side_column_width(screen) <= w * 0.5 - body);
        }
    }
}
