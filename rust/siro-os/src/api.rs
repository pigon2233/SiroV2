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
    #[serde(default)]
    pub available: bool,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct ActiveTask {
    #[serde(default)]
    pub task: String,
    #[serde(default)]
    pub worker: String,
    #[serde(default)]
    pub elapsed_s: u64,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct BrainStatus {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub available: bool,
    #[serde(default)]
    pub busy: bool,
    #[serde(default)]
    pub cooldown_until: Option<f64>,
    #[serde(default)]
    pub model: Option<String>,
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
    pub ts: f64,
    #[serde(default)]
    pub source: String,
    #[serde(default)]
    pub kind: String,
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
    pub limits: serde_json::Value,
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
    pub app_id: String,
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
    pub kind: String,
    #[serde(default)]
    pub created_at: String,
}

#[derive(Debug, Clone, Default)]
pub struct ShellState {
    pub connected: bool,
    pub gateway_error: Option<String>,
    pub route_notice: String,
    pub brain: BrainStatus,
    pub companion: CompanionView,
    pub cpu_pct: Option<f64>,
    pub ram_pct: Option<f64>,
    pub queue_len: usize,
    pub events: VecDeque<WorkstationEvent>,
    pub chat: VecDeque<ChatMessage>,
    pub streaming_reply: String,
    pub is_streaming: bool,
    pub questions: Vec<QuestionItem>,
    pub windows: Vec<SwayWindow>,
    pub projections: Vec<ProjectionCard>,
}

#[derive(Debug, Clone)]
pub enum UiCommand {
    SendChat(String),
    AnswerQuestion { id: String, action: String, text: String },
    OsCommand { action: String, target: String },
    StopBackground,
    DismissProjection(String),
}

#[derive(Serialize)]
struct TurnPayload<'a> {
    text: &'a str,
    input_mode: &'a str,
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

fn now_hms() -> String {
    chrono::Local::now().format("%H:%M:%S").to_string()
}

pub fn spawn_backend(
    base_url: String,
    state: Arc<Mutex<ShellState>>,
    ctx: egui::Context,
) -> mpsc::UnboundedSender<UiCommand> {
    let (tx, rx) = mpsc::unbounded_channel();
    std::thread::spawn(move || {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");
        rt.block_on(run_backend(base_url, state, ctx, rx));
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

async fn run_backend(
    base_url: String,
    state: Arc<Mutex<ShellState>>,
    ctx: egui::Context,
    mut rx: mpsc::UnboundedReceiver<UiCommand>,
) {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(10))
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
                                    handle_ws_event(&state_clone, &val);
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
                {
                    let mut s = state_clone.lock().unwrap();
                    s.connected = false;
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        });
    }

    // Task 2: Low-frequency incremental polling for workstation, status, windows, questions
    {
        let base_clone = base_url.clone();
        let client_clone = client.clone();
        let state_clone = Arc::clone(&state);
        let ctx_clone = ctx.clone();

        tokio::spawn(async move {
            let mut after_seq: u64 = 0;
            let mut tick_count: u64 = 0;
            loop {
                // Every 3s: incremental workstation log + cpu/ram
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

                // Every 6s: brain status + sway windows + projections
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
                }

                // Every 15s: questions.md + SIRO 2.1 companion view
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

    // Command loop from UI
    while let Some(cmd) = rx.recv().await {
        match cmd {
            UiCommand::SendChat(text) => {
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
                        .header("Origin", &base_url)
                        .bearer_auth(token)
                        .json(&TurnPayload {
                            text: &text,
                            input_mode: "text",
                        })
                        .send()
                        .await;
                }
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
                let mut s = state.lock().unwrap();
                s.projections.retain(|c| c.id != id);
                ctx.request_repaint();
            }
        }
    }
}

fn handle_ws_event(state: &Arc<Mutex<ShellState>>, val: &serde_json::Value) {
    let Some(ev_type) = val.get("type").and_then(|v| v.as_str()) else {
        return;
    };
    let mut s = state.lock().unwrap();
    match ev_type {
        "assistant_delta" => {
            if let Some(t) = val.get("text").and_then(|v| v.as_str()) {
                s.streaming_reply.push_str(t);
                s.is_streaming = true;
            }
        }
        "assistant_terminal" => {
            if !s.streaming_reply.trim().is_empty() {
                let final_text = std::mem::take(&mut s.streaming_reply);
                s.chat.push_back(ChatMessage {
                    role: "siro".to_string(),
                    text: final_text,
                    timestamp: now_hms(),
                });
                while s.chat.len() > MAX_CHAT_MESSAGES {
                    s.chat.pop_front();
                }
            }
            s.is_streaming = false;
        }
        "assistant_route_notice" => {
            if let Some(msg) = val.get("message").and_then(|v| v.as_str()) {
                s.route_notice = msg.to_string();
            }
        }
        _ => {}
    }
}
