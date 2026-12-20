use crate::audio::{Capture, Mode, NativeAudio};
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;

pub const DEFAULT_BASE_URL: &str = "http://127.0.0.1:8000";
/// Matches `pet.js` so SIRO OS shares the continuous `"browser"` session history and proactive deliveries.
pub const CONVERSATION_SESSION_ID: &str = "browser";
const MAX_CHAT_MESSAGES: usize = 120;
const MAX_LOG_LINES: usize = 200;

#[derive(Debug, Clone, Default)]
pub struct ChatMessage {
    pub role: String,
    pub text: String,
    pub timestamp: String,
}

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct WorkerStatus {
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub busy: bool,
}

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct ActiveTask {
    #[serde(default)]
    pub task: String,
    #[serde(default)]
    pub elapsed_s: u64,
}

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct UsagePeriod {
    #[serde(default)]
    pub calls: u64,
    #[serde(default)]
    pub input_tokens: u64,
    #[serde(default)]
    pub output_tokens: u64,
    #[serde(default)]
    pub total_tokens: u64,
    #[serde(default)]
    pub cost_usd: f64,
}

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct UsageSummary {
    #[serde(default)]
    pub today: UsagePeriod,
    #[serde(default)]
    pub week: UsagePeriod,
}

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct BrainStatus {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub busy: bool,
    #[serde(default)]
    pub cooldown_until: Option<serde_json::Value>,
    #[serde(default)]
    pub chat_route: Option<String>,
    #[serde(default)]
    pub workers: Vec<WorkerStatus>,
    #[serde(default)]
    pub tasks: Vec<ActiveTask>,
    #[serde(default)]
    pub queued_db: usize,
    #[serde(default)]
    pub usage: Option<UsageSummary>,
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

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct CompanionView {
    #[serde(default)]
    pub flags: std::collections::BTreeMap<String, bool>,
    #[serde(default)]
    pub telemetry: Vec<serde_json::Value>,
}

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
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

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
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

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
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

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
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

#[derive(Debug, Clone, Default, Deserialize, PartialEq)]
pub struct AvatarState {
    #[serde(default)]
    pub pose: String,
    #[serde(default)]
    pub caption: String,
}

#[derive(Debug, Clone)]
pub struct ShellState {
    pub version: u64,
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
    /// Counts sent turns, so a finished older request cannot end a newer one.
    pub turn_seq: u64,
    pub duplex: Mode,
    active_turn: Option<String>,
    stream_id: Option<String>,
    mic_epoch: u64,
    local_stt: bool,
    pub voice_enabled: bool,
    pub auto_stt_enabled: bool,
    pub microphone_allowed: bool,
    pub is_recording: bool,
    pub stt_status: String,
    pub gesture_enabled: bool,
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
            version: 1,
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
            turn_seq: 0,
            duplex: Mode::configured(),
            active_turn: None,
            stream_id: None,
            mic_epoch: 0,
            local_stt: false,
            voice_enabled: true,
            auto_stt_enabled: true,
            microphone_allowed: false,
            is_recording: false,
            stt_status: String::new(),
            gesture_enabled: false,
            questions: Vec::new(),
            windows: Vec::new(),
            projections: Vec::new(),
            last_spoken_for_gesture: None,
            emotion_name: "neutral".to_string(),
            emotion_intensity: 0.0,
        }
    }
}

impl ShellState {
    pub fn bump(&mut self) {
        self.version = self.version.wrapping_add(1);
    }
}

#[derive(Debug, Clone)]
pub enum UiCommand {
    SendChat(String),
    AnswerQuestion {
        id: String,
        action: String,
        text: String,
    },
    OsCommand {
        action: String,
        target: String,
    },
    SystemAction {
        action: String,
        value: String,
    },
    StopBackground,
    DismissProjection(String),
    ToggleVoice,
    ToggleAutoStt,
    ToggleMic,
    ToggleGesture,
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

/// Cached gateway bearer token with proactive expiry margin (gateway default TTL is 300s).
#[derive(Debug, Clone)]
struct SessionToken {
    value: String,
    expires_at: Instant,
}

impl SessionToken {
    fn from_ttl(value: String, ttl_secs: f64, now: Instant) -> Self {
        let clamped = if ttl_secs.is_finite() && ttl_secs > 10.0 {
            ttl_secs
        } else {
            300.0
        };
        Self {
            value,
            expires_at: now + Duration::from_secs_f64(clamped),
        }
    }

    /// True while at least 60 seconds remain before expiry (or half TTL for short test TTLs).
    fn is_fresh(&self, now: Instant) -> bool {
        now + Duration::from_secs(60) < self.expires_at
    }
}

type TokenHolder = Arc<Mutex<Option<SessionToken>>>;

async fn bootstrap_token(client: &reqwest::Client, base_url: &str) -> Result<SessionToken, String> {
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
    let token = val
        .get("token")
        .and_then(|v| v.as_str())
        .map(ToOwned::to_owned)
        .ok_or_else(|| "missing token in /v1/session response".to_string())?;
    let ttl = val
        .get("expires_in_seconds")
        .and_then(|v| v.as_f64())
        .unwrap_or(300.0);
    Ok(SessionToken::from_ttl(token, ttl, Instant::now()))
}

fn invalidate_token(holder: &TokenHolder) {
    *holder.lock().unwrap() = None;
}

/// Returns a fresh session token, automatically calling `/v1/session` when missing or near expiry.
async fn get_valid_token(
    client: &reqwest::Client,
    base_url: &str,
    holder: &TokenHolder,
) -> Result<String, String> {
    let now = Instant::now();
    if let Some(tok) = holder.lock().unwrap().as_ref()
        && tok.is_fresh(now)
    {
        return Ok(tok.value.clone());
    }
    let fresh = bootstrap_token(client, base_url).await?;
    let value = fresh.value.clone();
    *holder.lock().unwrap() = Some(fresh);
    Ok(value)
}

async fn synthesize_and_play(
    client: reqwest::Client,
    base_url: String,
    token_holder: TokenHolder,
    text: String,
    audio: NativeAudio,
    state: Arc<Mutex<ShellState>>,
    ctx: egui::Context,
    mut pending: tokio::sync::oneshot::Receiver<()>,
) {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return;
    }
    for attempt in 0..2 {
        let token = match get_valid_token(&client, &base_url, &token_holder).await {
            Ok(t) => t,
            Err(err) => {
                let mut s = state.lock().unwrap();
                s.route_notice = format!("語音合成取得憑證失敗：{err}");
                s.bump();
                ctx.request_repaint();
                return;
            }
        };
        let request = client
            .post(format!("{base_url}/v1/audio/speech"))
            .timeout(Duration::from_secs(90))
            .header("Origin", &base_url)
            .bearer_auth(&token)
            .json(&SpeechPayload { text: trimmed })
            .send();
        let resp = tokio::select! {
            biased;
            _ = &mut pending => return,
            response = request => response,
        };
        match resp {
            Ok(r) if r.status().as_u16() == 401 && attempt == 0 => {
                invalidate_token(&token_holder);
                continue;
            }
            Ok(r) if r.status().is_success() => {
                let bytes = tokio::select! {
                    biased;
                    _ = &mut pending => return,
                    bytes = r.bytes() => bytes,
                };
                if let Ok(bytes) = bytes {
                    audio.play_bytes(&bytes, &mut pending);
                }
                return;
            }
            Ok(r) => {
                let code = r.status().as_u16();
                let mut s = state.lock().unwrap();
                s.route_notice = format!("語音合成失敗（HTTP {code}）");
                s.bump();
                ctx.request_repaint();
                return;
            }
            Err(err) => {
                let mut s = state.lock().unwrap();
                s.route_notice = format!("語音合成逾時／失敗：{err}");
                s.bump();
                ctx.request_repaint();
                return;
            }
        }
    }
}

#[derive(Clone)]
struct SpeechStart {
    seq: u64,
    epoch: u64,
    turn: Option<String>,
    overlap: bool,
    manual: bool,
    preview: bool,
    clip: Option<Arc<crate::audio::PausedClip>>,
}

impl SpeechStart {
    fn new(s: &ShellState, overlap: bool, manual: bool) -> Self {
        Self {
            seq: s.turn_seq,
            epoch: s.mic_epoch,
            turn: s.active_turn.clone(),
            overlap,
            manual,
            preview: false,
            clip: None,
        }
    }

    fn current(&self, s: &ShellState) -> bool {
        s.connected
            && s.microphone_allowed
            && (!self.preview || s.local_stt)
            && (self.manual || s.auto_stt_enabled)
            && self.epoch == s.mic_epoch
            && self.seq == s.turn_seq
            && (s.active_turn.is_none() || self.turn == s.active_turn)
    }
}

fn listen(
    audio: &NativeAudio,
    state: &Arc<Mutex<ShellState>>,
    ctx: &egui::Context,
    tx: mpsc::Sender<(SpeechStart, Vec<u8>)>,
) {
    let mode = state.lock().unwrap().duplex;
    let gate = Arc::clone(state);
    let st = Arc::clone(state);
    let cx = ctx.clone();
    let mut started: Option<SpeechStart> = None;
    audio.start_auto_vad(
        mode,
        move || {
            let s = gate.lock().unwrap();
            (s.auto_stt_enabled && s.microphone_allowed && s.connected).then_some(s.is_streaming)
        },
        move |event| {
            let mut s = st.lock().unwrap();
            match event {
                Capture::Onset { overlap, clip } => {
                    let mut start = SpeechStart::new(&s, overlap, false);
                    start.clip = clip;
                    started = Some(start);
                }
                Capture::Discard => started = None,
                Capture::Preview(wav) => {
                    if s.local_stt
                        && tx.capacity() > 1
                        && let Some(mut start) = started.clone()
                    {
                        start.preview = true;
                        let _ = tx.try_send((start, wav));
                    }
                }
                Capture::Final(wav) => {
                    if let Some(start) = started.take()
                        && tx.try_send((start, wav)).is_err()
                    {
                        s.stt_status = "辨識忙碌，這句未送出".into();
                        s.bump();
                    }
                }
            }
            cx.request_repaint();
        },
    );
}

#[derive(Debug, PartialEq)]
enum SpeechIntent {
    Ignore,
    Acknowledge,
    Stop,
    Send,
}

fn speech_intent(text: &str, overlap: bool) -> SpeechIntent {
    let words = text.trim_matches(|c: char| c.is_whitespace() || "。！？，、.!?,".contains(c));
    if words.is_empty() {
        return SpeechIntent::Ignore;
    }
    if overlap {
        if matches!(
            words,
            "嗯" | "嗯嗯" | "喔" | "哦" | "好" | "對" | "了解" | "繼續"
        ) {
            return SpeechIntent::Acknowledge;
        }
        if matches!(
            words,
            "停" | "先停" | "停止" | "停一下" | "等一下" | "先不要說了" | "不要再說了"
        ) || words.eq_ignore_ascii_case("stop")
        {
            return SpeechIntent::Stop;
        }
    }
    SpeechIntent::Send
}

async fn cancel_speech_turn(
    client: &reqwest::Client,
    base: &str,
    holder: &TokenHolder,
    id: &str,
) -> bool {
    if id.is_empty() || id == "active" || !id.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-') {
        return false;
    }
    for attempt in 0..2 {
        let Ok(token) = get_valid_token(client, base, holder).await else {
            return false;
        };
        let Ok(resp) = client
            .post(format!("{base}/v1/turns/{id}/cancel"))
            .timeout(Duration::from_secs(3))
            .header("Origin", base)
            .bearer_auth(token)
            .json(&serde_json::json!({"reason":"speech interruption"}))
            .send()
            .await
        else {
            return false;
        };
        if resp.status().as_u16() == 401 && attempt == 0 {
            invalidate_token(holder);
            continue;
        }
        return resp.status().is_success();
    }
    false
}

async fn transcribe_and_send(
    client: &reqwest::Client,
    base_url: &str,
    token_holder: &TokenHolder,
    state: &Arc<Mutex<ShellState>>,
    ctx: &egui::Context,
    mut start: SpeechStart,
    wav: Vec<u8>,
) {
    {
        let mut s = state.lock().unwrap();
        if !start.current(&s) {
            return;
        }
        s.stt_status = if start.preview {
            "正在聽你說話…"
        } else {
            "辨識語音中…"
        }
        .into();
        s.bump();
    }
    ctx.request_repaint();

    for attempt in 0..2 {
        let token = match get_valid_token(client, base_url, token_holder).await {
            Ok(t) => t,
            Err(err) => {
                let mut s = state.lock().unwrap();
                s.stt_status = format!("尚未連上後端，剛才的語音沒有送出（{err}）");
                s.bump();
                ctx.request_repaint();
                return;
            }
        };
        if !start.current(&state.lock().unwrap()) {
            return;
        }
        let resp = client
            .post(format!("{base_url}/v1/audio/transcriptions?language=zh"))
            .header("Origin", base_url)
            .header("Content-Type", "audio/wav")
            .bearer_auth(&token)
            .body(wav.clone())
            .send()
            .await;
        if !start.current(&state.lock().unwrap()) {
            return;
        }
        match resp {
            Ok(r) if r.status().as_u16() == 401 && attempt == 0 => {
                invalidate_token(token_holder);
                continue;
            }
            Ok(r) if r.status().is_success() => {
                if let Ok(val) = r.json::<serde_json::Value>().await {
                    let heard = val
                        .get("text")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    let (duplex, running) = {
                        let mut s = state.lock().unwrap();
                        if !start.current(&s) {
                            return;
                        }
                        if start.preview {
                            s.stt_status =
                                format!("聽到：{}…", heard.chars().take(60).collect::<String>());
                            s.bump();
                            ctx.request_repaint();
                            return;
                        }
                        s.stt_status.clear();
                        s.bump();
                        (s.duplex != Mode::Off, s.is_streaming)
                    };
                    let intent = speech_intent(&heard, duplex && start.overlap);
                    if intent == SpeechIntent::Ignore || val["final"] != true {
                        break;
                    }
                    if intent == SpeechIntent::Acknowledge {
                        if let Some(clip) = &start.clip
                            && start.current(&state.lock().unwrap())
                        {
                            clip.acknowledge();
                        }
                        break;
                    }
                    start.clip.take();
                    // Do not preempt a live task for unrelated room chatter.
                    if duplex
                        && running
                        && !start.manual
                        && intent == SpeechIntent::Send
                        && ![
                            "siro",
                            "希洛",
                            "西羅",
                            "等一下",
                            "等等",
                            "不是",
                            "不對",
                            "先停",
                            "改成",
                            "改一下",
                            "補充",
                            "還有",
                            "另外",
                            "請",
                            "幫我",
                            "我想",
                            "我要",
                            "你",
                            "妳",
                        ]
                        .iter()
                        .any(|word| heard.to_lowercase().starts_with(word))
                    {
                        break;
                    }
                    if duplex && running && start.overlap {
                        let ok = match start.turn.as_deref() {
                            Some(id) => {
                                cancel_speech_turn(client, base_url, token_holder, id).await
                            }
                            None => false,
                        };
                        let mut s = state.lock().unwrap();
                        if !start.current(&s) {
                            return;
                        }
                        if !ok {
                            s.stt_status = "無法確認上一輪已停止，這句未送出".into();
                            s.bump();
                            break;
                        }
                        s.stream_id = None;
                        s.active_turn = None;
                        s.is_streaming = false;
                        s.streaming_reply.clear();
                        s.bump();
                    } else if !duplex {
                        while state.lock().unwrap().is_streaming {
                            tokio::time::sleep(Duration::from_millis(200)).await;
                            if !start.current(&state.lock().unwrap()) {
                                return;
                            }
                        }
                    }
                    if intent == SpeechIntent::Send {
                        // Never tie the STT consumer to the long-running POST /turns.
                        let (c, b, th, st, cx) = (
                            client.clone(),
                            base_url.to_owned(),
                            token_holder.clone(),
                            state.clone(),
                            ctx.clone(),
                        );
                        tokio::spawn(async move {
                            send_chat_turn(&c, &b, &th, &st, &cx, heard, Some(start)).await;
                        });
                    }
                }
                break;
            }
            Ok(r) if r.status().as_u16() == 403 => {
                let mut s = state.lock().unwrap();
                s.microphone_allowed = false;
                s.stt_status = "後端麥克風開關未啟用（403）".to_string();
                s.bump();
                break;
            }
            Ok(r) => {
                let code = r.status().as_u16();
                let mut s = state.lock().unwrap();
                s.stt_status = format!("語音辨識失敗（HTTP {code}）");
                s.bump();
                break;
            }
            Err(err) => {
                let mut s = state.lock().unwrap();
                s.stt_status = format!("語音辨識連線失敗：{err}");
                s.bump();
                break;
            }
        }
    }
    ctx.request_repaint();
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

    let token_holder: TokenHolder = Arc::new(Mutex::new(None));
    let (vad_tx, mut vad_rx) = mpsc::channel(2);
    listen(&audio, &state, &ctx, vad_tx.clone());

    // Task 0: Auto VAD utterance consumer
    {
        let c = client.clone();
        let b = base_url.clone();
        let th = Arc::clone(&token_holder);
        let st = Arc::clone(&state);
        let cx = ctx.clone();
        tokio::spawn(async move {
            let mut next = vad_rx.recv().await;
            while let Some((start, wav)) = next {
                let preview = start.preview;
                let job = transcribe_and_send(&c, &b, &th, &st, &cx, start, wav);
                if preview {
                    // A partial transcript must never delay the final or start a turn.
                    tokio::select! {
                        biased;
                        item = vad_rx.recv() => { next = item; continue; }
                        _ = job => {}
                    }
                } else {
                    job.await;
                }
                next = vad_rx.recv().await;
            }
        });
    }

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
                        let tok_val = t.value.clone();
                        *token_clone.lock().unwrap() = Some(t);
                        // Read /v1/runtime once per session to sync microphone kill switch
                        if let Ok(rt_resp) = client_clone
                            .get(format!("{base_clone}/v1/runtime"))
                            .header("Origin", &base_clone)
                            .bearer_auth(&tok_val)
                            .send()
                            .await
                            && let Ok(rt_val) = rt_resp.json::<serde_json::Value>().await
                            && let Some(mic) = rt_val
                                .pointer("/kill_switches/microphone")
                                .and_then(|v| v.as_bool())
                        {
                            let mut s = state_clone.lock().unwrap();
                            s.microphone_allowed = mic;
                            s.local_stt = rt_val.pointer("/routes/audio").and_then(|v| v.as_str())
                                == Some("local:faster-whisper-small");
                            s.bump();
                        }
                        tok_val
                    }
                    Err(err) => {
                        {
                            let mut s = state_clone.lock().unwrap();
                            s.connected = false;
                            s.gateway_error = Some(err);
                            s.bump();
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
                        if ws
                            .send(Message::Text(auth.to_string().into()))
                            .await
                            .is_ok()
                        {
                            {
                                let mut s = state_clone.lock().unwrap();
                                s.connected = true;
                                // A reply cut off by the disconnect will never send its end event.
                                s.is_streaming = false;
                                s.gateway_error = None;
                                s.bump();
                            }
                            ctx_clone.request_repaint();

                            while let Some(Ok(msg)) = ws.next().await {
                                if let Message::Text(txt) = msg
                                    && let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt)
                                {
                                    let action = handle_ws_event(&state_clone, &val);
                                    match action {
                                        WsAction::Speak(spoken_line) => {
                                            let pending = {
                                                let s = state_clone.lock().unwrap();
                                                (s.voice_enabled
                                                    && !audio_clone.is_vad_speaking()
                                                    && !s.is_recording)
                                                    .then(|| audio_clone.reserve_speech())
                                            };
                                            if let Some(pending) = pending {
                                                let c = client_clone.clone();
                                                let b = base_clone.clone();
                                                let th = Arc::clone(&token_clone);
                                                let a = audio_clone.clone();
                                                let st = Arc::clone(&state_clone);
                                                let cx = ctx_clone.clone();
                                                tokio::spawn(async move {
                                                    synthesize_and_play(
                                                        c,
                                                        b,
                                                        th,
                                                        spoken_line,
                                                        a,
                                                        st,
                                                        cx,
                                                        pending,
                                                    )
                                                    .await;
                                                });
                                            }
                                            ctx_clone.request_repaint();
                                        }
                                        WsAction::StopTts => {
                                            audio_clone.stop_playback();
                                            ctx_clone.request_repaint();
                                        }
                                        WsAction::StopMic => {
                                            let _ = audio_clone.stop_recording();
                                            ctx_clone.request_repaint();
                                        }
                                        WsAction::Repaint => ctx_clone.request_repaint(),
                                        WsAction::None => {}
                                    }
                                }
                            }
                        }
                    }
                    Err(err) => {
                        let mut s = state_clone.lock().unwrap();
                        s.connected = false;
                        s.gateway_error = Some(format!("ws error: {err}"));
                        s.bump();
                        ctx_clone.request_repaint();
                    }
                }
                {
                    let mut s = state_clone.lock().unwrap();
                    s.connected = false;
                    s.microphone_allowed = false;
                    s.mic_epoch = s.mic_epoch.wrapping_add(1);
                    s.active_turn = None;
                    s.stream_id = None;
                    s.stt_status.clear();
                    s.is_recording = false;
                    audio_clone.stop_playback();
                    s.bump();
                }
                let _ = audio_clone.stop_recording();
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        });
    }

    // Task 2: Low-frequency incremental polling (only repaints when data actually changed)
    {
        let base_clone = base_url.clone();
        let client_clone = client.clone();
        let state_clone = Arc::clone(&state);
        let ctx_clone = ctx.clone();

        tokio::spawn(async move {
            let mut after_seq: u64 = 0;
            let mut tick_count: u64 = 0;
            loop {
                let mut changed = false;

                if let Ok(resp) = client_clone
                    .get(format!(
                        "{base_clone}/v1/brain/workstation?after={after_seq}"
                    ))
                    .send()
                    .await
                    && let Ok(val) = resp.json::<serde_json::Value>().await
                {
                    let mut s = state_clone.lock().unwrap();
                    if let Some(ev_arr) = val.get("events").and_then(|v| v.as_array()) {
                        for item in ev_arr {
                            if let Ok(ev) = serde_json::from_value::<WorkstationEvent>(item.clone())
                            {
                                after_seq = after_seq.max(ev.seq);
                                s.events.push_back(ev);
                                changed = true;
                                while s.events.len() > MAX_LOG_LINES {
                                    s.events.pop_front();
                                }
                            }
                        }
                    }
                    if let Some(q) = val.get("queue").and_then(|v| v.as_u64())
                        && s.queue_len != q as usize
                    {
                        s.queue_len = q as usize;
                        changed = true;
                    }
                    // Fix: telemetry.py emits nested `system.cpu` and `system.memory`
                    let cpu = val
                        .pointer("/system/cpu")
                        .and_then(|v| v.as_f64())
                        .or_else(|| val.get("cpu_pct").and_then(|v| v.as_f64()));
                    let ram = val
                        .pointer("/system/memory")
                        .and_then(|v| v.as_f64())
                        .or_else(|| val.get("ram_pct").and_then(|v| v.as_f64()));
                    if cpu != s.cpu_pct || ram != s.ram_pct {
                        s.cpu_pct = cpu;
                        s.ram_pct = ram;
                        changed = true;
                    }
                    if changed {
                        s.bump();
                    }
                }

                if tick_count.is_multiple_of(2) {
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/status"))
                        .send()
                        .await
                        && let Ok(st) = resp.json::<BrainStatus>().await
                    {
                        let mut s = state_clone.lock().unwrap();
                        if s.brain != st {
                            s.brain = st;
                            s.bump();
                            changed = true;
                        }
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/windows"))
                        .send()
                        .await
                        && let Ok(val) = resp.json::<serde_json::Value>().await
                        && let Some(arr) = val.get("windows")
                        && let Ok(wins) = serde_json::from_value::<Vec<SwayWindow>>(arr.clone())
                    {
                        let mut s = state_clone.lock().unwrap();
                        if s.windows != wins {
                            s.windows = wins;
                            s.bump();
                            changed = true;
                        }
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/projections"))
                        .send()
                        .await
                        && let Ok(val) = resp.json::<serde_json::Value>().await
                        && let Some(arr) = val.get("cards")
                        && let Ok(cards) =
                            serde_json::from_value::<Vec<ProjectionCard>>(arr.clone())
                    {
                        let mut s = state_clone.lock().unwrap();
                        if s.projections != cards {
                            s.projections = cards;
                            s.bump();
                            changed = true;
                        }
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/avatar"))
                        .send()
                        .await
                        && let Ok(av) = resp.json::<AvatarState>().await
                    {
                        let mut s = state_clone.lock().unwrap();
                        if s.avatar != av {
                            s.avatar = av;
                            s.bump();
                            changed = true;
                        }
                    }
                }

                if tick_count.is_multiple_of(3)
                    && let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/os/system"))
                        .send()
                        .await
                    && let Ok(sys) = resp.json::<HostSystemState>().await
                {
                    let mut s = state_clone.lock().unwrap();
                    if s.host != sys {
                        s.host = sys;
                        s.bump();
                        changed = true;
                    }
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
                        let mut s = state_clone.lock().unwrap();
                        if s.questions != qs {
                            s.questions = qs;
                            s.bump();
                            changed = true;
                        }
                    }
                    if let Ok(resp) = client_clone
                        .get(format!("{base_clone}/v1/brain/companion"))
                        .send()
                        .await
                        && let Ok(cv) = resp.json::<CompanionView>().await
                    {
                        let mut s = state_clone.lock().unwrap();
                        if s.companion != cv {
                            s.companion = cv;
                            s.bump();
                            changed = true;
                        }
                    }
                }

                if changed {
                    ctx_clone.request_repaint();
                }
                tick_count = tick_count.wrapping_add(1);
                tokio::time::sleep(Duration::from_secs(3)).await;
            }
        });
    }

    // Command loop
    while let Some(cmd) = rx.recv().await {
        match cmd {
            UiCommand::SendChat(text) => {
                audio.stop_playback();
                // In its own task: the buttons and the next message must work during a reply.
                let (c, b, th) = (client.clone(), base_url.clone(), Arc::clone(&token_holder));
                let (st, cx) = (Arc::clone(&state), ctx.clone());
                tokio::spawn(async move {
                    send_chat_turn(&c, &b, &th, &st, &cx, text, None).await;
                });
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
                    let mut s = state.lock().unwrap();
                    s.questions = qs;
                    s.bump();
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
                    let mut s = state.lock().unwrap();
                    s.host = sys;
                    s.bump();
                    ctx.request_repaint();
                }
            }
            UiCommand::StopBackground => {
                for attempt in 0..2 {
                    let Ok(token) = get_valid_token(&client, &base_url, &token_holder).await else {
                        break;
                    };
                    let resp = client
                        .post(format!("{base_url}/v1/activities/stop-background"))
                        .header("Origin", &base_url)
                        .bearer_auth(&token)
                        .send()
                        .await;
                    if let Ok(r) = resp
                        && r.status().as_u16() == 401
                        && attempt == 0
                    {
                        invalidate_token(&token_holder);
                        continue;
                    }
                    break;
                }
            }
            UiCommand::DismissProjection(id) => {
                let _ = client
                    .delete(format!("{base_url}/v1/brain/os/projections/{id}"))
                    .send()
                    .await;
                let mut s = state.lock().unwrap();
                s.projections.retain(|c| c.id != id);
                s.bump();
                ctx.request_repaint();
            }
            UiCommand::ToggleVoice => {
                let mut s = state.lock().unwrap();
                s.voice_enabled = !s.voice_enabled;
                if !s.voice_enabled {
                    audio.stop_playback();
                }
                s.bump();
                ctx.request_repaint();
            }
            UiCommand::ToggleGesture => {
                let target = !state.lock().unwrap().gesture_enabled;
                if let Ok(resp) = client
                    .post(format!("{base_url}/v1/brain/gestures/toggle"))
                    .json(&serde_json::json!({ "enabled": target }))
                    .send()
                    .await
                    && let Ok(val) = resp.json::<serde_json::Value>().await
                {
                    let enabled_now = val
                        .get("enabled")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    let err = val
                        .get("error")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    let mut s = state.lock().unwrap();
                    s.gesture_enabled = enabled_now;
                    if !err.is_empty() {
                        s.route_notice = format!("手勢：{err}");
                    } else if enabled_now {
                        s.route_notice = "🖐 手勢已開啟（✋暫停語音 / 👍回主畫面）".to_string();
                    } else {
                        s.route_notice = "🖐 手勢已關閉（鏡頭已釋放）".to_string();
                    }
                    s.bump();
                    ctx.request_repaint();
                }
            }
            UiCommand::ToggleAutoStt => {
                let mut s = state.lock().unwrap();
                s.auto_stt_enabled = !s.auto_stt_enabled;
                s.mic_epoch = s.mic_epoch.wrapping_add(1);
                if !s.auto_stt_enabled {
                    audio.stop_auto_vad();
                    s.stt_status = "自動收音已暫停".to_string();
                } else {
                    s.stt_status = "自動收音已開啟（直接說話即可）".to_string();
                }
                let enable = s.auto_stt_enabled;
                s.bump();
                drop(s);
                if enable {
                    listen(&audio, &state, &ctx, vad_tx.clone());
                }
                ctx.request_repaint();
            }
            UiCommand::ToggleMic => {
                if audio.is_recording() {
                    {
                        let mut s = state.lock().unwrap();
                        s.is_recording = false;
                        s.bump();
                    }
                    ctx.request_repaint();
                    if let Ok(wav) = audio.stop_recording()
                        && !wav.is_empty()
                    {
                        let mut s = state.lock().unwrap();
                        let start = SpeechStart::new(&s, s.is_streaming, true);
                        if vad_tx.try_send((start, wav)).is_err() {
                            s.stt_status = "辨識忙碌，這句未送出".into();
                            s.bump();
                        }
                    }
                } else {
                    if !state.lock().unwrap().microphone_allowed {
                        continue;
                    }
                    audio.stop_playback();
                    match audio.start_recording() {
                        Ok(()) => {
                            let mut s = state.lock().unwrap();
                            s.is_recording = true;
                            s.stt_status = "錄音中…再按一次送出".to_string();
                            s.bump();
                        }
                        Err(e) => {
                            let mut s = state.lock().unwrap();
                            s.stt_status = e;
                            s.bump();
                        }
                    }
                    ctx.request_repaint();
                }
            }
        }
    }
    audio.stop_auto_vad();
    audio.stop_playback();
}

/// The gateway answers `/turns` only once the whole reply is done (its own limit is 900 s).
const TURN_TIMEOUT: Duration = Duration::from_secs(960);

/// Ends turn `seq` after its request returned, unless a newer turn has replaced it.
fn finish_turn(s: &mut ShellState, seq: u64, failure: Option<String>) {
    if s.turn_seq != seq {
        return;
    }
    // Also covers overheard speech, which the gateway starts but never ends with an event.
    s.is_streaming = false;
    if let Some(reason) = failure {
        s.stt_status = format!("這句沒有完成（{reason}），請再說一次");
    }
    s.bump();
}

async fn send_chat_turn(
    client: &reqwest::Client,
    base_url: &str,
    token_holder: &TokenHolder,
    state: &Arc<Mutex<ShellState>>,
    ctx: &egui::Context,
    text: String,
    speech: Option<SpeechStart>,
) {
    let input_mode = if speech.is_some() { "speech" } else { "text" };
    let seq = {
        let mut s = state.lock().unwrap();
        if speech.as_ref().is_some_and(|start| !start.current(&s)) {
            return;
        }
        s.active_turn = None;
        s.stream_id = None;
        s.turn_seq += 1;
        s.chat.push_back(ChatMessage {
            role: "user".to_string(),
            text: text.clone(),
            timestamp: now_hms(),
        });
        while s.chat.len() > MAX_CHAT_MESSAGES {
            s.chat.pop_front();
        }
        s.streaming_reply.clear();
        s.stt_status.clear();
        s.is_streaming = true;
        s.bump();
        s.turn_seq
    };
    ctx.request_repaint();
    let mut failure: Option<String> = None;
    for attempt in 0..2 {
        let token = match get_valid_token(client, base_url, token_holder).await {
            Ok(t) => t,
            Err(err) => {
                failure = Some(err);
                break;
            }
        };
        match client
            .post(format!(
                "{base_url}/v1/conversations/{CONVERSATION_SESSION_ID}/turns"
            ))
            .timeout(TURN_TIMEOUT)
            .header("Origin", base_url)
            .bearer_auth(&token)
            .json(&TurnPayload {
                text: &text,
                input_mode,
            })
            .send()
            .await
        {
            Ok(r) if r.status().as_u16() == 401 && attempt == 0 => {
                invalidate_token(token_holder);
                continue;
            }
            Ok(r) if r.status().is_success() => {
                failure = None;
                break;
            }
            Ok(r) => {
                failure = Some(format!("HTTP {}", r.status().as_u16()));
                break;
            }
            Err(err) => {
                failure = Some(err.to_string());
                break;
            }
        }
    }
    finish_turn(&mut state.lock().unwrap(), seq, failure);
    ctx.request_repaint();
}

enum WsAction {
    None,
    Repaint,
    StopTts,
    StopMic,
    Speak(String),
}

fn handle_ws_event(state: &Arc<Mutex<ShellState>>, val: &serde_json::Value) -> WsAction {
    let Some(ev_type) = val.get("type").and_then(|v| v.as_str()) else {
        return WsAction::None;
    };
    let mut s = state.lock().unwrap();
    if val["session_id"]
        .as_str()
        .is_some_and(|id| id != CONVERSATION_SESSION_ID)
    {
        return WsAction::None;
    }
    let stream = val["stream_id"].as_str();
    if matches!(ev_type, "assistant_delta" | "assistant_terminal")
        && stream != s.stream_id.as_deref()
    {
        return WsAction::None;
    }
    match ev_type {
        "turn_started" => {
            s.route_notice.clear();
            s.active_turn = val["turn_id"].as_str().map(str::to_owned);
            s.stream_id = None;
            s.streaming_reply.clear();
            s.is_streaming = true;
            s.bump();
            WsAction::StopTts
        }
        "turn_cancelled" => {
            if val["turn_id"].as_str() != s.active_turn.as_deref() {
                return WsAction::None;
            }
            s.active_turn = None;
            s.stream_id = None;
            s.streaming_reply.clear();
            s.is_streaming = false;
            s.bump();
            WsAction::StopTts
        }
        "assistant_started" => {
            s.stream_id = stream.map(str::to_owned);
            s.streaming_reply.clear();
            s.is_streaming = true;
            s.bump();
            WsAction::Repaint
        }
        "assistant_delta" => {
            if let Some(t) = val.get("text").and_then(|v| v.as_str()) {
                s.streaming_reply.push_str(t);
                s.is_streaming = true;
                s.bump();
                return WsAction::Repaint;
            }
            WsAction::None
        }
        "assistant_terminal" => {
            s.stream_id = None;
            let term_state = val
                .get("state")
                .and_then(|v| v.as_str())
                .unwrap_or("completed");
            if term_state == "cancelled"
                && val.get("error").and_then(|v| v.as_str()) == Some("superseded")
            {
                // The owner's next message replaced this reply; that newer turn is now running.
                return WsAction::StopTts;
            }
            s.is_streaming = false;
            s.active_turn = None;
            if term_state != "completed" {
                let err = val.get("error").and_then(|v| v.as_str()).unwrap_or("");
                let note = if term_state == "cancelled" {
                    "已停止這次回覆。".to_string()
                } else if !err.is_empty() {
                    format!("回覆未完成（{err}）")
                } else {
                    "回覆未完成。".to_string()
                };
                if !s.streaming_reply.is_empty() {
                    s.streaming_reply.push('\n');
                }
                s.streaming_reply.push_str(&note);
                let final_text = std::mem::take(&mut s.streaming_reply);
                s.chat.push_back(ChatMessage {
                    role: "siro".to_string(),
                    text: final_text,
                    timestamp: now_hms(),
                });
                s.bump();
                return WsAction::StopTts;
            }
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
                s.bump();
                return WsAction::Speak(final_text);
            }
            s.bump();
            WsAction::Repaint
        }
        "assistant_route_notice" => {
            // Fix: gateway emits `text` (keep fallback to `message`)
            if let Some(msg) = val
                .get("text")
                .or_else(|| val.get("message"))
                .and_then(|v| v.as_str())
            {
                s.route_notice = msg.to_string();
                s.bump();
                return WsAction::Repaint;
            }
            WsAction::None
        }
        "kill_switch" => {
            if val.get("name").and_then(|v| v.as_str()) == Some("microphone")
                && let Some(en) = val.get("enabled").and_then(|v| v.as_bool())
            {
                s.microphone_allowed = en;
                if !en {
                    s.mic_epoch = s.mic_epoch.wrapping_add(1);
                    s.stt_status.clear();
                    s.is_recording = false;
                    s.bump();
                    return WsAction::StopMic;
                }
                s.bump();
                return WsAction::Repaint;
            }
            WsAction::None
        }
        "affect_state" => {
            if let Some(dom) = val.get("dominant").and_then(|v| v.as_str()) {
                s.emotion_name = dom.to_string();
                s.emotion_intensity =
                    val.get("intensity").and_then(|v| v.as_f64()).unwrap_or(0.5) as f32;
                s.bump();
                return WsAction::Repaint;
            }
            WsAction::None
        }
        "gesture_action" => {
            let action = val.get("action").and_then(|v| v.as_str()).unwrap_or("");
            let label = val.get("label").and_then(|v| v.as_str()).unwrap_or("");
            if !label.is_empty() {
                s.route_notice = label.to_string();
            }
            if action == "toggle_mute" {
                s.voice_enabled = !s.voice_enabled;
                s.bump();
                return WsAction::StopTts;
            }
            s.bump();
            WsAction::Repaint
        }
        _ => WsAction::None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn preview_and_ack_never_open_a_turn_and_stop_targets_only_current_id() {
        use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            let stt = "/v1/audio/transcriptions?language=zh";
            for (path, body) in [
                (stt, r#"{"text":"停一下","final":true}"#),
                (stt, r#"{"text":"嗯嗯","final":true}"#),
                (stt, r#"{"text":"停一下","final":true}"#),
                ("/v1/turns/ab12/cancel", r#"{"state":"cancelling"}"#),
            ] {
                let (socket, _) = listener.accept().await.unwrap();
                let mut stream = BufReader::new(socket);
                let mut line = String::new();
                stream.read_line(&mut line).await.unwrap();
                assert_eq!(line, format!("POST {path} HTTP/1.1\r\n"));
                let mut size = 0;
                loop {
                    line.clear();
                    assert!(stream.read_line(&mut line).await.unwrap() > 0);
                    if line == "\r\n" {
                        break;
                    }
                    if let Some(n) = line.to_ascii_lowercase().strip_prefix("content-length: ") {
                        size = n.trim().parse().unwrap();
                    }
                }
                assert!(size > 0 && size < 1024);
                stream.read_exact(&mut vec![0; size]).await.unwrap();
                let response = format!(
                    "HTTP/1.1 200 OK\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
                    body.len()
                );
                stream.write_all(response.as_bytes()).await.unwrap();
            }
        });
        let state = Arc::new(Mutex::new(ShellState {
            connected: true,
            microphone_allowed: true,
            local_stt: true,
            duplex: Mode::Headphones,
            is_streaming: true,
            active_turn: Some("ab12".into()),
            ..Default::default()
        }));
        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let token = Arc::new(Mutex::new(Some(SessionToken::from_ttl(
            "synthetic".into(),
            300.0,
            Instant::now(),
        ))));
        let ctx = egui::Context::default();
        tokio::time::timeout(Duration::from_secs(5), async {
            for preview in [true, false, false] {
                assert!(state.lock().unwrap().is_streaming);
                let mut start = SpeechStart::new(&state.lock().unwrap(), true, false);
                start.preview = preview;
                transcribe_and_send(&client, &base, &token, &state, &ctx, start, vec![0; 64]).await;
            }
            server.await.unwrap();
        })
        .await
        .unwrap();
        let s = state.lock().unwrap();
        assert!(!s.is_streaming && s.chat.is_empty() && s.active_turn.is_none());
    }

    #[test]
    fn barge_in_cannot_cancel_a_newer_turn_or_revive_old_speech() {
        let state = Arc::new(Mutex::new(ShellState::default()));
        let event = |v| handle_ws_event(&state, &v);
        for n in 0..100 {
            let id = format!("{n:x}");
            event(serde_json::json!({"type":"turn_started","turn_id":id,"session_id":"browser"}));
            event(serde_json::json!({"type":"assistant_started","stream_id":id}));
            event(serde_json::json!({"type":"assistant_delta","stream_id":id,"text":"舊音"}));
            event(serde_json::json!({"type":"turn_cancelled","turn_id":id}));
            event(
                serde_json::json!({"type":"turn_started","turn_id":"new","session_id":"browser"}),
            );
            event(serde_json::json!({"type":"assistant_started","stream_id":"new-stream"}));
            for late in [
                serde_json::json!({"type":"assistant_terminal","stream_id":id,"state":"completed"}),
                serde_json::json!({"type":"assistant_delta","stream_id":id,"text":"過期"}),
                serde_json::json!({"type":"turn_cancelled","turn_id":id}),
                serde_json::json!({"type":"turn_started","session_id":"other","turn_id":"foreign"}),
            ] {
                assert!(matches!(event(late), WsAction::None));
            }
            let s = state.lock().unwrap();
            assert!(s.is_streaming && s.streaming_reply.is_empty() && s.chat.is_empty());
            assert_eq!(s.active_turn.as_deref(), Some("new"));
        }
    }

    #[test]
    fn disable_and_new_turn_fence_transcripts_and_backchannels() {
        let mut s = ShellState {
            connected: true,
            microphone_allowed: true,
            ..Default::default()
        };
        let start = SpeechStart::new(&s, true, false);
        assert!(start.current(&s));
        let mut preview = start.clone();
        preview.preview = true;
        assert!(!preview.current(&s));
        s.local_stt = true;
        assert!(preview.current(&s));
        s.mic_epoch += 1;
        assert!(!start.current(&s));
        let manual = SpeechStart::new(&s, false, true);
        s.turn_seq += 1;
        assert!(!manual.current(&s));
        assert_eq!(speech_intent("嗯嗯。", true), SpeechIntent::Acknowledge);
        assert_eq!(speech_intent("停一下！", true), SpeechIntent::Stop);
        assert_eq!(
            speech_intent("停一下，我要改時間", true),
            SpeechIntent::Send
        );
        assert_eq!(speech_intent("好", false), SpeechIntent::Send);
    }

    #[test]
    fn superseded_reply_keeps_waiting_for_the_newer_turn() {
        let state = Arc::new(Mutex::new(ShellState::default()));
        state.lock().unwrap().turn_seq = 2;
        handle_ws_event(&state, &serde_json::json!({"type": "turn_started"}));
        let old = serde_json::json!({
            "type": "assistant_terminal", "state": "cancelled", "error": "superseded"
        });
        handle_ws_event(&state, &old);
        finish_turn(&mut state.lock().unwrap(), 1, Some("timeout".into()));
        let s = state.lock().unwrap();
        assert!(s.is_streaming && s.chat.is_empty() && s.stt_status.is_empty());
    }

    #[test]
    fn overheard_speech_without_a_reply_event_frees_the_mic() {
        let state = Arc::new(Mutex::new(ShellState::default()));
        state.lock().unwrap().turn_seq = 1;
        handle_ws_event(&state, &serde_json::json!({"type": "turn_started"}));
        finish_turn(&mut state.lock().unwrap(), 1, None);
        assert!(!state.lock().unwrap().is_streaming);
    }

    #[test]
    fn session_token_triggers_refresh_before_300s_expiry() {
        let t0 = Instant::now();
        let tok = SessionToken::from_ttl("abc".to_string(), 300.0, t0);
        assert!(tok.is_fresh(t0));
        assert!(tok.is_fresh(t0 + Duration::from_secs(200)));
        assert!(!tok.is_fresh(t0 + Duration::from_secs(241)));
        assert!(!tok.is_fresh(t0 + Duration::from_secs(305)));
    }

    #[test]
    fn invalidate_token_clears_cached_entry() {
        let holder: TokenHolder = Arc::new(Mutex::new(Some(SessionToken::from_ttl(
            "abc".to_string(),
            300.0,
            Instant::now(),
        ))));
        invalidate_token(&holder);
        assert!(holder.lock().unwrap().is_none());
    }
}
