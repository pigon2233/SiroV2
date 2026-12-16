use crate::api::{ShellState, UiCommand};
use egui::{Color32, CornerRadius, Frame, RichText, Stroke, Vec2};
use std::collections::HashSet;
use std::sync::{Arc, Mutex};
use tokio::sync::mpsc;

const BG_VOID: Color32 = Color32::from_rgb(7, 11, 18);
const BG_PANEL: Color32 = Color32::from_rgb(13, 20, 32);
const BG_CARD: Color32 = Color32::from_rgb(19, 29, 46);
const BORDER_SUBTLE: Color32 = Color32::from_rgb(34, 52, 78);
const ACCENT_CYAN: Color32 = Color32::from_rgb(56, 189, 248);
const ACCENT_EMERALD: Color32 = Color32::from_rgb(16, 185, 129);
const ACCENT_AMBER: Color32 = Color32::from_rgb(245, 158, 11);
const ACCENT_ROSE: Color32 = Color32::from_rgb(244, 63, 94);
const TEXT_PRIMARY: Color32 = Color32::from_rgb(226, 232, 240);
const TEXT_MUTED: Color32 = Color32::from_rgb(148, 163, 184);

pub struct SiroOsApp {
    state: Arc<Mutex<ShellState>>,
    tx: mpsc::UnboundedSender<UiCommand>,
    input: String,
    question_draft: String,
    snoozed_questions: HashSet<String>,
    show_companion_core: bool,
}

impl SiroOsApp {
    pub fn new(state: Arc<Mutex<ShellState>>, tx: mpsc::UnboundedSender<UiCommand>) -> Self {
        Self {
            state,
            tx,
            input: String::new(),
            question_draft: String::new(),
            snoozed_questions: HashSet::new(),
            show_companion_core: false,
        }
    }

    fn send_cmd(&self, cmd: UiCommand) {
        let _ = self.tx.send(cmd);
    }
}

impl eframe::App for SiroOsApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        let snap = self.state.lock().unwrap().clone();

        // Low-power repaint cadence: fast only while actively streaming
        if snap.is_streaming || snap.brain.busy {
            ctx.request_repaint_after(std::time::Duration::from_millis(80));
        } else {
            ctx.request_repaint_after(std::time::Duration::from_millis(1000));
        }

        // ---- TOP NEURAL BAR ------------------------------------------------------------
        egui::TopBottomPanel::top("siro_neural_bar")
            .exact_height(38.0)
            .frame(
                Frame::new()
                    .fill(BG_PANEL)
                    .inner_margin(egui::Margin::symmetric(12, 6))
                    .stroke(Stroke::new(1.0, BORDER_SUBTLE)),
            )
            .show(ctx, |ui| {
                ui.horizontal_centered(|ui| {
                    let dot_color = if snap.connected {
                        if snap.brain.busy {
                            ACCENT_EMERALD
                        } else {
                            ACCENT_CYAN
                        }
                    } else {
                        ACCENT_ROSE
                    };
                    if ui
                        .button(
                            RichText::new("◉ SIRO OS")
                                .color(dot_color)
                                .strong()
                                .size(14.0),
                        )
                        .clicked()
                    {
                        self.send_cmd(UiCommand::OsCommand {
                            action: "focus_home".to_string(),
                            target: String::new(),
                        });
                    }

                    ui.separator();

                    // Active Sway windows strip (click to switch; never trapped!)
                    for win in snap.windows.iter().take(6) {
                        let label = if win.name.chars().count() > 18 {
                            format!("{}…", win.name.chars().take(18).collect::<String>())
                        } else {
                            win.name.clone()
                        };
                        let text = RichText::new(format!("[{}] {}", win.workspace, label))
                            .color(if win.focused { ACCENT_CYAN } else { TEXT_MUTED })
                            .size(12.0);
                        if ui.button(text).clicked() {
                            self.send_cmd(UiCommand::OsCommand {
                                action: "focus_window".to_string(),
                                target: win.id.to_string(),
                            });
                        }
                    }

                    ui.separator();
                    if ui.small_button("◫ 並肩").clicked() {
                        self.send_cmd(UiCommand::OsCommand {
                            action: "split_side_by_side".to_string(),
                            target: String::new(),
                        });
                    }
                    if ui.small_button("終端機").clicked() {
                        self.send_cmd(UiCommand::OsCommand {
                            action: "launch".to_string(),
                            target: "x-terminal-emulator".to_string(),
                        });
                    }
                    if ui.small_button("瀏覽器").clicked() {
                        self.send_cmd(UiCommand::OsCommand {
                            action: "launch".to_string(),
                            target: "google-chrome --ozone-platform=wayland --enable-wayland-ime"
                                .to_string(),
                        });
                    }

                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        let now_str = chrono::Local::now().format("%H:%M:%S").to_string();
                        ui.label(RichText::new(now_str).color(TEXT_PRIMARY).monospace().strong());
                        ui.separator();
                        if let Some(cpu) = snap.cpu_pct {
                            ui.label(
                                RichText::new(format!("CPU {cpu:.0}%"))
                                    .color(TEXT_MUTED)
                                    .monospace()
                                    .size(12.0),
                            );
                        }
                        if let Some(ram) = snap.ram_pct {
                            ui.label(
                                RichText::new(format!("RAM {ram:.0}%"))
                                    .color(TEXT_MUTED)
                                    .monospace()
                                    .size(12.0),
                            );
                        }
                        ui.separator();
                        let status_text = format_cooldown_badge(&snap.brain);
                        ui.label(RichText::new(status_text).color(ACCENT_AMBER).size(12.0));
                    });
                });
            });

        // ---- LEFT CORE PANEL -----------------------------------------------------------
        egui::SidePanel::left("siro_core_panel")
            .default_width(290.0)
            .resizable(true)
            .frame(
                Frame::new()
                    .fill(BG_PANEL)
                    .inner_margin(egui::Margin::same(12))
                    .stroke(Stroke::new(1.0, BORDER_SUBTLE)),
            )
            .show(ctx, |ui| {
                egui::ScrollArea::vertical().show(ui, |ui| {
                    draw_neural_core(ui, &snap);
                    ui.add_space(10.0);

                    // Main & background cores
                    panel_card(ui, "S.I.R.O // CORES", |ui| {
                        let main_state = if snap.brain.busy { "運作中" } else { "待命" };
                        let main_color = if snap.brain.busy {
                            ACCENT_EMERALD
                        } else {
                            ACCENT_CYAN
                        };
                        ui.horizontal(|ui| {
                            ui.label(RichText::new("主腦").strong().color(TEXT_PRIMARY));
                            ui.label(RichText::new(main_state).color(main_color));
                            if let Some(route) = &snap.brain.chat_route {
                                ui.label(RichText::new(format!("({route})")).color(TEXT_MUTED));
                            }
                        });
                        for w in &snap.brain.workers {
                            ui.horizontal(|ui| {
                                let c = if w.busy { ACCENT_EMERALD } else { TEXT_MUTED };
                                ui.label(RichText::new(format!("• {}", w.name)).color(TEXT_PRIMARY));
                                ui.label(
                                    RichText::new(if w.busy { "執行中" } else { "待命" }).color(c),
                                );
                            });
                        }
                        if !snap.brain.tasks.is_empty() {
                            ui.add_space(4.0);
                            for t in &snap.brain.tasks {
                                ui.label(
                                    RichText::new(format!(
                                        "▶ [{}s] {}",
                                        t.elapsed_s,
                                        truncate(&t.task, 36)
                                    ))
                                    .color(ACCENT_EMERALD)
                                    .size(12.0),
                                );
                            }
                        }
                    });

                    ui.add_space(10.0);

                    // Collapsible SIRO 2.1 Companion Core
                    let toggle_label = if self.show_companion_core {
                        "▾ SIRO 2.1 陪伴核心"
                    } else {
                        "▸ SIRO 2.1 陪伴核心"
                    };
                    if ui.button(RichText::new(toggle_label).color(ACCENT_CYAN)).clicked() {
                        self.show_companion_core = !self.show_companion_core;
                    }
                    if self.show_companion_core {
                        panel_card(ui, "COMPANION FLAGS", |ui| {
                            if snap.companion.flags.is_empty() {
                                ui.label(RichText::new("尚未讀取設定").color(TEXT_MUTED));
                            } else {
                                for (k, v) in &snap.companion.flags {
                                    ui.horizontal(|ui| {
                                        let badge = if *v { "ON" } else { "OFF" };
                                        let color = if *v { ACCENT_EMERALD } else { TEXT_MUTED };
                                        ui.label(RichText::new(k).monospace().size(11.5));
                                        ui.label(RichText::new(badge).color(color).strong().size(11.5));
                                    });
                                }
                            }
                            if !snap.companion.telemetry.is_empty() {
                                ui.separator();
                                ui.label(
                                    RichText::new(format!(
                                        "近期主動開口：{} 筆",
                                        snap.companion.telemetry.len()
                                    ))
                                    .color(TEXT_MUTED)
                                    .size(11.5),
                                );
                            }
                        });
                    }
                });
            });

        // ---- RIGHT RAW EXECUTION STREAM ------------------------------------------------
        egui::SidePanel::right("siro_raw_stream")
            .default_width(360.0)
            .resizable(true)
            .frame(
                Frame::new()
                    .fill(BG_PANEL)
                    .inner_margin(egui::Margin::same(12))
                    .stroke(Stroke::new(1.0, BORDER_SUBTLE)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new("RAW EXECUTION STREAM")
                            .color(ACCENT_CYAN)
                            .strong()
                            .size(13.0),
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
                                .size(11.5),
                        );
                    });
                });
                ui.separator();
                egui::ScrollArea::vertical()
                    .stick_to_bottom(true)
                    .show(ui, |ui| {
                        if snap.events.is_empty() {
                            ui.label(
                                RichText::new("等待主腦／背景大腦執行事件…")
                                    .color(TEXT_MUTED)
                                    .size(12.0),
                            );
                        } else {
                            for ev in &snap.events {
                                let src_color = if ev.source == "main" {
                                    ACCENT_CYAN
                                } else {
                                    ACCENT_EMERALD
                                };
                                ui.horizontal_wrapped(|ui| {
                                    ui.label(
                                        RichText::new(format!("[{}]", ev.source))
                                            .color(src_color)
                                            .monospace()
                                            .size(11.5),
                                    );
                                    ui.label(
                                        RichText::new(&ev.title)
                                            .color(TEXT_PRIMARY)
                                            .monospace()
                                            .size(11.5),
                                    );
                                });
                                if !ev.detail.is_empty() {
                                    ui.label(
                                        RichText::new(truncate(&ev.detail, 160))
                                            .color(TEXT_MUTED)
                                            .monospace()
                                            .size(11.0),
                                    );
                                }
                            }
                        }
                    });
            });

        // ---- CENTER CHAT & INTENT CONSOLE ----------------------------------------------
        egui::CentralPanel::default()
            .frame(
                Frame::new()
                    .fill(BG_VOID)
                    .inner_margin(egui::Margin::same(14)),
            )
            .show(ctx, |ui| {
                if let Some(err) = &snap.gateway_error {
                    ui.label(
                        RichText::new(format!("⚠ Gateway 連線中斷：{err}"))
                            .color(ACCENT_ROSE)
                            .strong(),
                    );
                }
                if !snap.route_notice.is_empty() {
                    ui.label(
                        RichText::new(format!("路由：{}", snap.route_notice))
                            .color(TEXT_MUTED)
                            .size(11.5),
                    );
                }

                let input_height = 56.0;
                let avail_h = (ui.available_height() - input_height - 12.0).max(120.0);
                egui::ScrollArea::vertical()
                    .max_height(avail_h)
                    .stick_to_bottom(true)
                    .show(ui, |ui| {
                        ui.set_width(ui.available_width());
                        if snap.chat.is_empty() && snap.streaming_reply.is_empty() {
                            ui.add_space(40.0);
                            ui.vertical_centered(|ui| {
                                ui.label(
                                    RichText::new("SIRO OS 已就緒")
                                        .color(ACCENT_CYAN)
                                        .size(22.0)
                                        .strong(),
                                );
                                ui.add_space(6.0);
                                ui.label(
                                    RichText::new("直接對 SIRO 說話或輸入指令 — 不再切換使用者、不靠 Chrome。")
                                        .color(TEXT_MUTED)
                                        .size(13.0),
                                );
                            });
                        }
                        for msg in &snap.chat {
                            let is_user = msg.role == "user";
                            let bg = if is_user {
                                Color32::from_rgb(24, 42, 66)
                            } else {
                                BG_CARD
                            };
                            let who = if is_user { "庫洛米" } else { "SIRO" };
                            let who_color = if is_user { ACCENT_AMBER } else { ACCENT_CYAN };
                            Frame::new()
                                .fill(bg)
                                .corner_radius(CornerRadius::same(8))
                                .inner_margin(egui::Margin::same(10))
                                .stroke(Stroke::new(1.0, BORDER_SUBTLE))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width() - 24.0);
                                    ui.horizontal(|ui| {
                                        ui.label(RichText::new(who).color(who_color).strong());
                                        ui.label(
                                            RichText::new(&msg.timestamp)
                                                .color(TEXT_MUTED)
                                                .size(11.0),
                                        );
                                    });
                                    ui.label(RichText::new(&msg.text).color(TEXT_PRIMARY).size(14.0));
                                });
                            ui.add_space(8.0);
                        }
                        if !snap.streaming_reply.is_empty() {
                            Frame::new()
                                .fill(BG_CARD)
                                .corner_radius(CornerRadius::same(8))
                                .inner_margin(egui::Margin::same(10))
                                .stroke(Stroke::new(1.0, ACCENT_CYAN))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width() - 24.0);
                                    ui.label(RichText::new("SIRO 正在回覆…").color(ACCENT_CYAN).strong());
                                    ui.label(
                                        RichText::new(&snap.streaming_reply)
                                            .color(TEXT_PRIMARY)
                                            .size(14.0),
                                    );
                                });
                        }
                    });

                ui.add_space(8.0);
                ui.horizontal(|ui| {
                    let edit = egui::TextEdit::singleline(&mut self.input)
                        .hint_text("輸入給 SIRO 的訊息或系統指令（Enter 送出）…")
                        .desired_width(ui.available_width() - 84.0);
                    let resp = ui.add(edit);
                    let enter_pressed =
                        resp.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter));
                    let send_clicked = ui
                        .add_sized(Vec2::new(72.0, 28.0), egui::Button::new("送出"))
                        .clicked();
                    if (enter_pressed || send_clicked) && !self.input.trim().is_empty() {
                        let msg = std::mem::take(&mut self.input);
                        self.send_cmd(UiCommand::SendChat(msg));
                        resp.request_focus();
                    }
                });
            });

        // ---- FLOATING PROJECTION OVERLAY (questions.md + SIRO cards) -------------------
        let pending_q = snap
            .questions
            .iter()
            .find(|q| !q.answered && !self.snoozed_questions.contains(&q.id))
            .cloned();

        if let Some(q) = pending_q {
            egui::Window::new("💬 待你回答（questions.md）")
                .anchor(egui::Align2::RIGHT_TOP, Vec2::new(-16.0, 50.0))
                .collapsible(true)
                .resizable(false)
                .default_width(340.0)
                .show(ctx, |ui| {
                    ui.label(RichText::new(&q.title).color(ACCENT_AMBER).strong());
                    ui.add_space(4.0);
                    ui.label(RichText::new(truncate(&q.body, 260)).color(TEXT_PRIMARY).size(12.5));
                    ui.add_space(6.0);
                    ui.add(
                        egui::TextEdit::singleline(&mut self.question_draft)
                            .hint_text("輸入你的決定（只有按下送出才會寫入）…")
                            .desired_width(310.0),
                    );
                    ui.add_space(6.0);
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
                            self.snoozed_questions.insert(q.id.clone());
                        }
                        if ui.button("略過這題").clicked() {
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
                .anchor(egui::Align2::RIGHT_BOTTOM, Vec2::new(-16.0, -16.0))
                .collapsible(true)
                .resizable(false)
                .default_width(320.0)
                .show(ctx, |ui| {
                    ui.label(RichText::new(&card.body).color(TEXT_PRIMARY).size(12.5));
                    ui.add_space(4.0);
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

fn draw_neural_core(ui: &mut egui::Ui, snap: &ShellState) {
    let desired = Vec2::new(ui.available_width(), 148.0);
    let (rect, _) = ui.allocate_exact_size(desired, egui::Sense::hover());
    let painter = ui.painter();
    let center = rect.center();

    let core_color = if !snap.connected {
        ACCENT_ROSE
    } else if snap.brain.busy || snap.is_streaming {
        ACCENT_EMERALD
    } else if snap.brain.cooldown_until.is_some() {
        ACCENT_AMBER
    } else {
        ACCENT_CYAN
    };

    painter.rect_filled(rect, CornerRadius::same(10), BG_CARD);
    painter.rect_stroke(
        rect,
        CornerRadius::same(10),
        Stroke::new(1.0, BORDER_SUBTLE),
        egui::StrokeKind::Inside,
    );
    painter.circle_stroke(center, 52.0, Stroke::new(1.5, BORDER_SUBTLE));
    painter.circle_stroke(center, 40.0, Stroke::new(2.5, core_color));
    painter.circle_filled(center, 18.0, core_color.linear_multiply(0.35));
    painter.circle_stroke(center, 18.0, Stroke::new(1.5, core_color));

    let caption = if !snap.connected {
        "OFFLINE"
    } else if snap.is_streaming {
        "SPEAKING"
    } else if snap.brain.busy {
        "THINKING"
    } else {
        "ONLINE"
    };
    painter.text(
        center + Vec2::new(0.0, 58.0),
        egui::Align2::CENTER_CENTER,
        caption,
        egui::FontId::monospace(11.0),
        core_color,
    );
}

fn panel_card(ui: &mut egui::Ui, title: &str, body: impl FnOnce(&mut egui::Ui)) {
    Frame::new()
        .fill(BG_CARD)
        .corner_radius(CornerRadius::same(8))
        .inner_margin(egui::Margin::same(10))
        .stroke(Stroke::new(1.0, BORDER_SUBTLE))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.label(RichText::new(title).color(ACCENT_CYAN).strong().size(12.0));
            ui.add_space(4.0);
            body(ui);
        });
}

fn format_cooldown_badge(brain: &crate::api::BrainStatus) -> String {
    if let Some(until) = brain.cooldown_until {
        let now = chrono::Utc::now().timestamp() as f64;
        let rem = (until - now).max(0.0) as u64;
        if rem > 0 {
            let mins = rem / 60;
            let hrs = mins / 60;
            return format!("額度冷卻 {hrs}h{}m", mins % 60);
        }
    }
    if brain.enabled {
        "Claude 可用".to_string()
    } else {
        "主腦離線".to_string()
    }
}

fn truncate(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        s.to_string()
    } else {
        format!("{}…", s.chars().take(max_chars).collect::<String>())
    }
}
