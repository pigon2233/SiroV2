use crate::audio::NativeAudio;
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;

pub const DEFAULT_BASE_URL: &str = "http://127.0.0.1:8000";
const MAX_CHAT_MESSAGES: usize = 120;
const MAX_LOG_LINES: usize = 200;

#[derive(Debug, Clone, Default)]
pub struct ChatMessage {
    pub role: String,
    pub text: String,
    pub timestamp: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct WorkerStatus {
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub busy: bool,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct ActiveTask {
    #[serde(default)]
    pub task: String,
    #[serde(default)]
    pub elapsed_s: u64,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct BrainStatus {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub busy: bool,
    #[serde(default)]
    pub cooldown_until: Option<f64>,
    #[serde(default)]
    pub chat_route: Option<String>,
    #[serde(default)]
    pub workers: Vec<WorkerStatus>,
    #[serde(default)]
    pub tasks: Vec<ActiveTask>,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct WorkstationEvent {
    #[serde(default)]
    pub seq: u64,
    #[serde(default)]
    pub source: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub detail: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct CompanionView {
    #[serde(default)]
    pub flags: std::collections::BTreeMap<String, bool>,
    #[serde(default)]
    pub telemetry: Vec<serde_json::Value>,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct QuestionItem {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub body: String,
    #[serde(default)]
    pub answered: bool,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct SwayWindow {
    #[serde(default)]
    pub id: i64,
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub workspace: String,
    #[serde(default)]
    pub focused: bool,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct ProjectionCard {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub body: String,
    #[serde(default)]
    pub created_at: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct HostSystemState {
    #[serde(default)]
    pub temp_c: Option<f64>,
    #[serde(default)]
    pub power_profile: String,
    #[serde(default)]
    pub volume_pct: Option<i32>,
    #[serde(default)]
    pub muted: bool,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct AvatarState {
    #[serde(default)]
    pub pose: String,
    #[serde(default)]
    pub caption: String,
}

#[derive(Debug, Clone)]
pub struct ShellState {
    pub connected: bool,
    pub gateway_error: Option<String>,
    pub route_notice: String,
    pub brain: BrainStatus,
    pub companion: CompanionView,
    pub host: HostSystemState,
    pub avatar: AvatarState,
    pub cpu_pct: Option<f64>,
    pub ram_pct: Option<f64>,
    pub queue_len: usize,
    pub events: VecDeque<WorkstationEvent>,
    pub chat: VecDeque<ChatMessage>,
    pub streaming_reply: String,
    pub is_streaming: bool,
    pub voice_enabled: bool,
    pub is_recording: bool,
    pub stt_status: String,
    pub questions: Vec<QuestionItem>,
    pub windows: Vec<SwayWindow>,
    pub projections: Vec<ProjectionCard>,
    pub last_spoken_for_gesture: Option<String>,
    pub emotion_name: String,
    pub emotion_intensity: f32,
}

impl Default for ShellState {
    fn default() -> Self {
        Self {
            connected: false,
            gateway_error: None,
            route_notice: String::new(),
            brain: BrainStatus::default(),
            companion: CompanionView::default(),
            host: HostSystemState::default(),
            avatar: AvatarState {
                pose: "idle".to_string(),
                caption: String::new(),
            },
            cpu_pct: None,
            ram_pct: None,
            queue_len: 0,
            events: VecDeque::new(),
            chat: VecDeque::new(),
            streaming_reply: String::new(),
            is_streaming: false,
            voice_enabled: true,
            is_recording: false,
            stt_status: String::new(),
            questions: Vec::new(),
            windows: Vec::new(),
            projections: Vec::new(),
            last_spoken_for_gesture: None,
            emotion_name: "neutral".to_string(),
            emotion_intensity: 0.0,
        }
    }
}

#[derive(Debug, Clone)]
pub enum UiCommand {
    SendChat(String),
    AnswerQuestion { id: String, action: String, text: String },
    OsCommand { action: String, target: String },
    SystemAction { action: String, value: String },
    StopBackground,
    DismissProjection(String),
    ToggleVoice,
    ToggleMic,
}

#[derive(Serialize)]
struct TurnPayload<'a> {
    text: &'a str,
    input_mode: &'a str,
}

#[derive(Serialize)]
struct SpeechPayload<'a> {
    text: &'a str,
}

#[derive(Serialize)]
struct AnswerPayload<'a> {
    action: &'a str,
    text: &'a str,
}

#[derive(Serialize)]
struct OsCmdPayload<'a> {
    action: &'a str,
    target: &'a str,
}

#[derive(Serialize)]
struct SysActionPayload<'a> {
    action: &'a str,
    value: &'a str,
}

fn now_hms() -> String {
    chrono::Local::now().format("%H:%M:%S").to_string()
}

pub fn spawn_backend(
    base_url: String,
    state: Arc<Mutex<ShellState>>,
    audio: NativeAudio,
    ctx: egui::Context,
) -> mpsc::UnboundedSender<UiCommand> {
    let (tx, rx) = mpsc::unbounded_channel();
    std::thread::spawn(move || {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");
        rt.block_on(run_backend(base_url, state, audio, ctx, rx));
    });
    tx
}

async fn bootstrap_token(client: &reqwest::Client, base_url: &str) -> Result<String, String> {
    let resp = client
        .post(format!("{base_url}/v1/session"))
        .header("Origin", base_url)
        .send()
        .await
        .map_err(|e| format!("session request failed: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("session HTTP {}", resp.status()));
    }
    let val: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("session json error: {e}"))?;
    val.get("token")
        .and_then(|v| v.as_str())
        .map(ToOwned::to_owned)
        .ok_or_else(|| "missing token in /v1/session response".to_string())
}

async fn synthesize_and_play(
    client: reqwest::Client,
    base_url: String,
    token: String,
    text: String,
    audio: NativeAudio,
) {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return;
    }
    let resp = client
        .post(format!("{base_url}/v1/audio/speech"))
        .header("Origin", &base_url)
        .bearer_auth(token)
        .json(&SpeechPayload { text: trimmed })
        .send()
        .await;
    if let Ok(r) = resp
        && r.status().is_success()
        && let Ok(bytes) = r.bytes().await
    {
        audio.play_bytes(&bytes);
    }
}

async fn run_backend(
    base_url: String,
    state: Arc<Mutex<ShellState>>,
    audio: NativeAudio,
    ctx: egui::Context,
    mut rx: mpsc::UnboundedReceiver<UiCommand>,
) {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .expect("reqwest client");

    let token_holder: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));

    // Task 1: WebSocket event stream (auto-reconnecting)
    {
        let ws_base = base_url
            .replacen("http://", "ws://", 1)
            .replacen("https://", "wss://", 1);
        let base_clone = base_url.clone();
        let client_clone = client.clone();
        let state_clone = Arc::clone(&state);
        let token_clone = Arc::clone(&token_holder);
        let audio_clone = audio.clone();
        let ctx_clone = ctx.clone();

        tokio::spawn(async move {
            loop {
                let token = match bootstrap_token(&client_clone, &base_clone).await {
                    Ok(t) => {
                        *token_clone.lock().unwrap() = Some(t.clone());
                        t
                    }
                    Err(err) => {
                        {
                            let mut s = state_clone.lock().unwrap();
                            s.connected = false;
                            s.gateway_error = Some(err);
                        }
                        ctx_clone.request_repaint();
                        tokio::time::sleep(Duration::from_secs(3)).await;
                        continue;
                    }
                };

                let ws_url = format!("{ws_base}/ws/control");
                let mut req = match ws_url.into_client_request() {
                    Ok(r) => r,
                    Err(_) => {
                        tokio::time::sleep(Duration::from_secs(3)).await;
                        continue;
                    }
                };
                if let Ok(origin_val) = base_clone.parse() {
                    req.headers_mut().insert("Origin", origin_val);
                }

                match tokio_tungstenite::connect_async(req).await {
                    Ok((mut ws, _)) => {
                        let auth = serde_json::json!({
                            "type": "authenticate",
                            "token": token,
                            "client": "siro-os-shell",
                        });
                        if ws.send(Message::Text(auth.to_string().into())).await.is_ok() {
                            {
                                let mut s = state_clone.lock().unwrap();
                                s.connected = true;
                                s.gateway_error = None;
                            }
                            ctx_clone.request_repaint();

                            while let Some(Ok(msg)) = ws.next().await {
                                if let Message::Text(txt) = msg
                                    && let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt)
                                {
                                    if let Some(spoken_line) = handle_ws_event(&state_clone, &val)
                                        && state_clone.lock().unwrap().voice_enabled
                                    {
                                        let c = client_clone.clone();
                                        let b = base_clone.clone();
                                        let t = token.clone();
                                        let a = audio_clone.clone();
                                        tokio::spawn(async move {
                                            synthesize_and_play(c, b, t, spoken_line, a).await;
                                        });
                                    }
                                    ctx_clone.request_repaint();
                                }
                            }
                        }
                    }
                    Err(err) => {
                        let mut s = state_clone.lock().unwrap();
                        s.connected = false;
                        s.gateway_error = Some(format!("ws error: {err}"));
                        ctx_clone.request_repaint();
                    }
                }
                state_clone.lock().unwrap().connected = false;
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        });
    }

    // Task 2: Low-frequency incremental polling
    {
        let base_clone = base_url.clone();
        let client_clone = client.clone();
        let state_clone = Arc::clone(&state);
        let ctx_clone = ctx.clone();

        tokio::spawn(async move {
            let mut after_seq: u64 = 0;
            let mut tick_count: u64 = 0;
            loop {
                if let Ok(resp) = client_clone
                    .get(format!("{base_clone}/v1/brain/workstation?after={after_seq}"))
                    .send()
                    .await
                    && let Ok(val) = resp.json::<serde_json::Value>().await
                {
                    let mut s = state_clone.lock().unwrap();
                    if let Some(ev_arr) = val.get("events").and_then(|v| v.as_array()) {
                        for item in ev_arr {
                            if let Ok(ev) = serde_json::from_value::<WorkstationEvent>(item.clone()) {
                                after_seq = after_seq.max(ev.seq);
                                s.events.push_back(ev);
                                while s.events.len() > MAX_LOG_LINES {
                                    s.events.pop_front();
                                }
                            }
                        }
                    }
                    if let Some(q) = val.get("queue").and_then(|v| v.as_u64()) {
                        s.queue_len = q as usize;
                    }
                    if let Some(cpu) = val.get("cpu_pct").and_then(|v| v.as_f64()) {
                        s.cpu_pct = Some(cpu);
                    }
                    if let Some(ram) = val.get("ram_pct").and_then(|v| v.as_f64()) {
                        s.ram_pct = Some(ram);
                    }
                }

                if tick_count.is_multiple_of(2) {
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/status"))
                        .send()
                        .await
                        && let Ok(st) = resp.json::<BrainStatus>().await
                    {
                        state_clone.lock().unwrap().brain = st;
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/windows"))
                        .send()
                        .await
                        && let Ok(val) = resp.json::<serde_json::Value>().await
                        && let Some(arr) = val.get("windows")
                        && let Ok(wins) = serde_json::from_value::<Vec<SwayWindow>>(arr.clone())
                    {
                        state_clone.lock().unwrap().windows = wins;
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/projections"))
                        .send()
                        .await
                        && let Ok(val) = resp.json::<serde_json::Value>().await
                        && let Some(arr) = val.get("cards")
                        && let Ok(cards) = serde_json::from_value::<Vec<ProjectionCard>>(arr.clone())
                    {
                        state_clone.lock().unwrap().projections = cards;
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/avatar"))
                        .send()
                        .await
                        && let Ok(av) = resp.json::<AvatarState>().await
                    {
                        state_clone.lock().unwrap().avatar = av;
                    }
                }

                if tick_count.is_multiple_of(3)
                    && let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/system"))
                        .send()
                        .await
                    && let Ok(sys) = resp.json::<HostSystemState>().await
                {
                    state_clone.lock().unwrap().host = sys;
                }

                if tick_count.is_multiple_of(5) {
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/questions"))
                        .send()
                        .await
                        && let Ok(val) = resp.json::<serde_json::Value>().await
                        && let Some(arr) = val.get("questions")
                        && let Ok(qs) = serde_json::from_value::<Vec<QuestionItem>>(arr.clone())
                    {
                        state_clone.lock().unwrap().questions = qs;
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/companion"))
                        .send()
                        .await
                        && let Ok(cv) = resp.json::<CompanionView>().await
                    {
                        state_clone.lock().unwrap().companion = cv;
                    }
                }

                ctx_clone.request_repaint();
                tick_count = tick_count.wrapping_add(1);
                tokio::time::sleep(Duration::from_secs(3)).await;
            }
        });
    }

    // Command loop
    while let Some(cmd) = rx.recv().await {
        match cmd {
            UiCommand::SendChat(text) => {
                send_chat_turn(&client, &base_url, &token_holder, &state, &ctx, text, "text").await;
            }
            UiCommand::AnswerQuestion { id, action, text } => {
                let _ = client
                    .post(format!("{base_url}/v1/brain/questions/{id}/answer"))
                    .json(&AnswerPayload {
                        action: &action,
                        text: &text,
                    })
                    .send()
                    .await;
                if let Ok(resp) = client
                    .get(format!("{base_url}/v1/brain/questions"))
                    .send()
                    .await
                    && let Ok(val) = resp.json::<serde_json::Value>().await
                    && let Some(arr) = val.get("questions")
                    && let Ok(qs) = serde_json::from_value::<Vec<QuestionItem>>(arr.clone())
                {
                    state.lock().unwrap().questions = qs;
                    ctx.request_repaint();
                }
            }
            UiCommand::OsCommand { action, target } => {
                let _ = client
                    .post(format!("{base_url}/v1/brain/os/command"))
                    .json(&OsCmdPayload {
                        action: &action,
                        target: &target,
                    })
                    .send()
                    .await;
            }
            UiCommand::SystemAction { action, value } => {
                let _ = client
                    .post(format!("{base_url}/v1/brain/os/system"))
                    .json(&SysActionPayload {
                        action: &action,
                        value: &value,
                    })
                    .send()
                    .await;
                if let Ok(resp) = client
                    .get(format!("{base_url}/v1/brain/os/system"))
                    .send()
                    .await
                    && let Ok(sys) = resp.json::<HostSystemState>().await
                {
                    state.lock().unwrap().host = sys;
                    ctx.request_repaint();
                }
            }
            UiCommand::StopBackground => {
                let tok = token_holder.lock().unwrap().clone();
                if let Some(token) = tok {
                    let _ = client
                        .post(format!("{base_url}/v1/activities/stop-background"))
                        .header("Origin", &base_url)
                        .bearer_auth(token)
                        .send()
                        .await;
                }
            }
            UiCommand::DismissProjection(id) => {
                let _ = client
                    .delete(format!("{base_url}/v1/brain/os/projections/{id}"))
                    .send()
                    .await;
                state.lock().unwrap().projections.retain(|c| c.id != id);
                ctx.request_repaint();
            }
            UiCommand::ToggleVoice => {
                let mut s = state.lock().unwrap();
                s.voice_enabled = !s.voice_enabled;
                if !s.voice_enabled {
                    audio.stop_playback();
                }
                ctx.request_repaint();
            }
            UiCommand::ToggleMic => {
                if audio.is_recording() {
                    {
                        let mut s = state.lock().unwrap();
                        s.is_recording = false;
                        s.stt_status = "辨識語音中…".to_string();
                    }
                    ctx.request_repaint();
                    if let Ok(wav) = audio.stop_recording()
                        && !wav.is_empty()
                    {
                        let tok = token_holder.lock().unwrap().clone();
                        if let Some(token) = tok
                            && let Ok(resp) = client
                                .post(format!("{base_url}/v1/audio/transcriptions?language=zh"))
                                .header("Origin", &base_url)
                                .header("Content-Type", "audio/wav")
                                .bearer_auth(token)
                                .body(wav)
                                .send()
                                .await
                            && let Ok(val) = resp.json::<serde_json::Value>().await
                        {
                            let heard = val
                                .get("text")
                                .and_then(|v| v.as_str())
                                .unwrap_or("")
                                .trim()
                                .to_string();
                            state.lock().unwrap().stt_status.clear();
                            if !heard.is_empty() {
                                send_chat_turn(
                                    &client,
                                    &base_url,
                                    &token_holder,
                                    &state,
                                    &ctx,
                                    heard,
                                    "speech",
                                )
                                .await;
                            }
                        } else {
                            state.lock().unwrap().stt_status = "語音辨識失敗或麥克風未啟用".to_string();
                        }
                    } else {
                        state.lock().unwrap().stt_status.clear();
                    }
                    ctx.request_repaint();
                } else {
                    audio.stop_playback();
                    match audio.start_recording() {
                        Ok(()) => {
                            let mut s = state.lock().unwrap();
                            s.is_recording = true;
                            s.stt_status = "錄音中…再按一次送出".to_string();
                        }
                        Err(e) => {
                            state.lock().unwrap().stt_status = e;
                        }
                    }
                    ctx.request_repaint();
                }
            }
        }
    }
}

async fn send_chat_turn(
    client: &reqwest::Client,
    base_url: &str,
    token_holder: &Arc<Mutex<Option<String>>>,
    state: &Arc<Mutex<ShellState>>,
    ctx: &egui::Context,
    text: String,
    input_mode: &str,
) {
    {
        let mut s = state.lock().unwrap();
        s.chat.push_back(ChatMessage {
            role: "user".to_string(),
            text: text.clone(),
            timestamp: now_hms(),
        });
        while s.chat.len() > MAX_CHAT_MESSAGES {
            s.chat.pop_front();
        }
        s.streaming_reply.clear();
        s.is_streaming = true;
    }
    ctx.request_repaint();
    let tok = token_holder.lock().unwrap().clone();
    if let Some(token) = tok {
        let _ = client
            .post(format!("{base_url}/v1/conversations/siro-os/turns"))
            .header("Origin", base_url)
            .bearer_auth(token)
            .json(&TurnPayload {
                text: &text,
                input_mode,
            })
            .send()
            .await;
    }
}

fn handle_ws_event(state: &Arc<Mutex<ShellState>>, val: &serde_json::Value) -> Option<String> {
    let ev_type = val.get("type").and_then(|v| v.as_str())?;
    let mut s = state.lock().unwrap();
    match ev_type {
        "assistant_delta" => {
            if let Some(t) = val.get("text").and_then(|v| v.as_str()) {
                s.streaming_reply.push_str(t);
                s.is_streaming = true;
            }
            None
        }
        "assistant_terminal" => {
            s.is_streaming = false;
            if !s.streaming_reply.trim().is_empty() {
                let final_text = std::mem::take(&mut s.streaming_reply);
                s.last_spoken_for_gesture = Some(final_text.clone());
                s.chat.push_back(ChatMessage {
                    role: "siro".to_string(),
                    text: final_text.clone(),
                    timestamp: now_hms(),
                });
                while s.chat.len() > MAX_CHAT_MESSAGES {
                    s.chat.pop_front();
                }
                return Some(final_text);
            }
            None
        }
        "affect_state" => {
            if let Some(dom) = val.get("dominant").and_then(|v| v.as_str()) {
                s.emotion_name = dom.to_string();
                s.emotion_intensity =
                    val.get("intensity").and_then(|v| v.as_f64()).unwrap_or(0.5) as f32;
            }
            None
        }
        "assistant_route_notice" => {
            if let Some(msg) = val.get("message").and_then(|v| v.as_str()) {
                s.route_notice = msg.to_string();
            }
            None
        }
        _ => None,
    }
}
