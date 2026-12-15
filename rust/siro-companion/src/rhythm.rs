use crate::config::{OutcomeConfig, RhythmConfig, UserStateConfig};
use crate::heartbeat_guard::{parse_hhmm, time_in_window};
use chrono::{DateTime, NaiveTime, Timelike};
use std::f64::consts::PI;

#[derive(Debug, Clone)]
pub struct RhythmEngine {
    cfg: RhythmConfig,
    peak_hour: f64,
}

fn wrap_hour(h: f64) -> f64 {
    h.rem_euclid(24.0)
}

fn shortest_hour_diff(target: f64, current: f64) -> f64 {
    let mut diff = (target - current).rem_euclid(24.0);
    if diff > 12.0 {
        diff -= 24.0;
    }
    diff
}

impl RhythmEngine {
    pub fn new(cfg: RhythmConfig) -> Self {
        let peak_hour = wrap_hour(cfg.initial_peak_hour);
        Self { cfg, peak_hour }
    }

    pub fn peak_hour(&self) -> f64 {
        self.peak_hour
    }

    pub fn energy_at(&self, now_rfc3339: &str) -> Result<f64, String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;
        let local_hour = f64::from(now.hour())
            + f64::from(now.minute()) / 60.0
            + f64::from(now.second()) / 3600.0;
        let radians = 2.0 * PI * (local_hour - self.peak_hour) / 24.0;
        Ok(0.5 + 0.5 * radians.cos())
    }

    pub fn phase_state(&self, now_rfc3339: &str) -> Result<String, String> {
        let e = self.energy_at(now_rfc3339)?;
        if e >= self.cfg.awake_threshold {
            Ok("awake_active".to_string())
        } else if e >= self.cfg.idle_threshold {
            Ok("quiet_idle".to_string())
        } else {
            Ok("low_battery_nap".to_string())
        }
    }

    /// Nudges SIRO's peak_hour slightly toward the user's daily activity peak,
    /// while preserving at least `min_phase_offset_hours` of independent phase offset.
    pub fn couple_daily(&mut self, user_peak_hour: f64) -> f64 {
        let target = wrap_hour(user_peak_hour);
        let diff = shortest_hour_diff(target, self.peak_hour);
        let abs_diff = diff.abs();
        if abs_diff <= self.cfg.min_phase_offset_hours {
            return self.peak_hour;
        }
        let max_step = abs_diff - self.cfg.min_phase_offset_hours;
        let step = (abs_diff * self.cfg.coupling_rate).min(max_step) * diff.signum();
        self.peak_hour = wrap_hour(self.peak_hour + step);
        self.peak_hour
    }

    pub fn is_low_focus_window(&self, user_system_state: &str, minutes_since_last_chat: i64) -> bool {
        let state_ok = self
            .cfg
            .low_focus_states
            .iter()
            .any(|s| s == user_system_state);
        state_ok && minutes_since_last_chat >= self.cfg.min_silence_minutes
    }

    pub fn can_open_window(
        &self,
        now_rfc3339: &str,
        user_system_state: &str,
        minutes_since_last_chat: i64,
    ) -> Result<(bool, f64, String), String> {
        let energy = self.energy_at(now_rfc3339)?;
        if energy < self.cfg.speak_energy_threshold {
            return Ok((false, energy, "energy_below_threshold".to_string()));
        }
        if !self.is_low_focus_window(user_system_state, minutes_since_last_chat) {
            return Ok((false, energy, "not_low_focus_window".to_string()));
        }
        Ok((true, energy, "window_open".to_string()))
    }
}

pub fn classify_user_state(
    now_rfc3339: &str,
    idle_minutes: i64,
    active_app_class: Option<&str>,
    active_process: Option<&str>,
    is_fullscreen: bool,
    minutes_since_last_work_chat: Option<i64>,
    cfg: &UserStateConfig,
) -> Result<String, String> {
    if idle_minutes > cfg.away_idle_minutes {
        return Ok("away".to_string());
    }
    if is_fullscreen
        && let Some(proc_name) = active_process
    {
        let lower = proc_name.to_ascii_lowercase();
        if cfg
            .gaming_processes
            .iter()
            .any(|g| lower.contains(&g.to_ascii_lowercase()))
        {
            return Ok("gaming_fullscreen".to_string());
        }
    }
    if let Some(app_cls) = active_app_class
        && cfg.focused_app_classes.iter().any(|c| c == app_cls)
        && idle_minutes <= cfg.focused_recent_input_minutes
    {
        return Ok("focused_work".to_string());
    }
    if let Some(work_chat_mins) = minutes_since_last_work_chat
        && work_chat_mins < cfg.focused_recent_input_minutes
    {
        return Ok("focused_work".to_string());
    }

    let now = DateTime::parse_from_rfc3339(now_rfc3339)
        .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;
    let t = NaiveTime::from_hms_opt(now.hour(), now.minute(), now.second())
        .ok_or_else(|| "invalid time component".to_string())?;
    let late_start = parse_hhmm(&cfg.late_night_start)?;
    let late_end = parse_hhmm(&cfg.late_night_end)?;
    if time_in_window(t, late_start, late_end) {
        return Ok("late_night".to_string());
    }

    Ok("idle_light".to_string())
}

pub fn classify_outcome(
    reply_text: Option<&str>,
    elapsed_minutes: f64,
    ui_closed_seconds: Option<i64>,
    turns_continued: u32,
    cfg: &OutcomeConfig,
) -> String {
    if let Some(closed_sec) = ui_closed_seconds
        && closed_sec <= cfg.ui_close_window_seconds
    {
        return "annoyed".to_string();
    }
    let Some(raw_text) = reply_text else {
        if elapsed_minutes >= cfg.reply_window_minutes as f64 {
            return "ignored".to_string();
        }
        return "pending".to_string();
    };
    let text = raw_text.trim();
    if cfg.annoyed_keywords.iter().any(|kw| text.contains(kw)) {
        return "annoyed".to_string();
    }
    let char_count = text.chars().count();
    if char_count <= cfg.short_brushoff_max_chars
        && turns_continued == 0
        && cfg.short_brushoff_words.iter().any(|w| w == text)
    {
        return "annoyed".to_string();
    }
    if elapsed_minutes <= cfg.reply_window_minutes as f64 {
        return "welcome".to_string();
    }
    "user_initiated".to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_rhythm_cfg() -> RhythmConfig {
        RhythmConfig {
            initial_peak_hour: 20.0,
            coupling_rate: 0.05,
            min_phase_offset_hours: 1.5,
            awake_threshold: 0.65,
            idle_threshold: 0.35,
            speak_energy_threshold: 0.50,
            min_silence_minutes: 10,
            low_focus_states: vec!["idle_light".to_string(), "late_night".to_string()],
        }
    }

    #[test]
    fn energy_peaks_at_peak_hour_and_troughs_12h_away() {
        let eng = RhythmEngine::new(sample_rhythm_cfg());
        let peak = eng.energy_at("2026-12-15T20:00:00+08:00").unwrap();
        let trough = eng.energy_at("2026-12-15T08:00:00+08:00").unwrap();
        assert!((peak - 1.0).abs() < 1e-6);
        assert!(trough.abs() < 1e-6);
        assert_eq!(eng.phase_state("2026-12-15T20:00:00+08:00").unwrap(), "awake_active");
        assert_eq!(eng.phase_state("2026-12-15T08:00:00+08:00").unwrap(), "low_battery_nap");
    }

    #[test]
    fn phase_coupling_preserves_independent_offset() {
        let mut eng = RhythmEngine::new(sample_rhythm_cfg());
        for _ in 0..200 {
            eng.couple_daily(14.0);
        }
        let diff = shortest_hour_diff(14.0, eng.peak_hour()).abs();
        assert!(diff >= 1.5 - 1e-6);
    }
}
