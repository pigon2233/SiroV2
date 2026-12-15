use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HeartbeatGuardConfig {
    pub daily_call_limit: u32,
    pub realtime_ratio: f64,
    pub daily_token_limit: Option<u64>,
    pub quiet_start: String,
    pub quiet_end: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CooldownGateConfig {
    pub welcome_cooldown_minutes: i64,
    pub topic_expiry_minutes: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RhythmConfig {
    pub initial_peak_hour: f64,
    pub coupling_rate: f64,
    pub min_phase_offset_hours: f64,
    pub awake_threshold: f64,
    pub idle_threshold: f64,
    pub speak_energy_threshold: f64,
    pub min_silence_minutes: i64,
    pub low_focus_states: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AntiSycophancyConfig {
    pub rewrite_on_match: bool,
    pub max_rewrites: u32,
    pub patterns: Vec<String>,
    pub rewrite_instruction: String,
    pub min_tokens_ratio: f64,
    pub max_tokens_ratio: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RulesFepConfig {
    pub promotion_min_evidence: u32,
    pub promotion_min_confidence: f64,
    pub default_half_life_days: f64,
    pub demotion_confidence_threshold: f64,
    pub evidence_confidence_step: f64,
    pub negative_confidence_step: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UserStateConfig {
    pub away_idle_minutes: i64,
    pub focused_recent_input_minutes: i64,
    pub late_night_start: String,
    pub late_night_end: String,
    pub focused_app_classes: Vec<String>,
    pub gaming_processes: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OutcomeConfig {
    pub reply_window_minutes: i64,
    pub annoyed_keywords: Vec<String>,
    pub short_brushoff_max_chars: usize,
    pub short_brushoff_words: Vec<String>,
    pub ui_close_window_seconds: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TelemetryConfig {
    pub log_path: String,
    pub min_reliable_samples: usize,
    pub age_buckets_minutes: Vec<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CompanionConfig {
    pub heartbeat_guard: HeartbeatGuardConfig,
    pub cooldown_gate: CooldownGateConfig,
    pub rhythm: RhythmConfig,
    pub anti_sycophancy: AntiSycophancyConfig,
    pub rules_fep: RulesFepConfig,
    pub user_state: UserStateConfig,
    pub outcome: OutcomeConfig,
    pub telemetry: TelemetryConfig,
}

impl CompanionConfig {
    pub fn from_yaml_str(raw: &str) -> Result<Self, String> {
        serde_yaml_ng::from_str(raw).map_err(|e| format!("failed to parse companion config: {e}"))
    }

    pub fn from_file(path: &Path) -> Result<Self, String> {
        let raw = fs::read_to_string(path)
            .map_err(|e| format!("failed to read config {}: {e}", path.display()))?;
        Self::from_yaml_str(&raw)
    }
}
