use crate::config::HeartbeatGuardConfig;
use chrono::{DateTime, FixedOffset, NaiveTime, Timelike};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BudgetLane {
    Realtime,
    Background,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct GuardDecision {
    pub allowed: bool,
    pub reason: String,
    pub realtime_used: u32,
    pub realtime_limit: u32,
    pub background_used: u32,
    pub background_limit: u32,
    pub realtime_tokens_used: u64,
    pub background_tokens_used: u64,
}

#[derive(Debug, Clone)]
pub struct HeartbeatGuard {
    cfg: HeartbeatGuardConfig,
    quiet_start: NaiveTime,
    quiet_end: NaiveTime,
    current_day: Option<String>,
    realtime_used: u32,
    background_used: u32,
    realtime_tokens_used: u64,
    background_tokens_used: u64,
}

pub fn parse_hhmm(value: &str) -> Result<NaiveTime, String> {
    NaiveTime::parse_from_str(value.trim(), "%H:%M")
        .map_err(|e| format!("invalid HH:MM time '{value}': {e}"))
}

pub fn time_in_window(current: NaiveTime, start: NaiveTime, end: NaiveTime) -> bool {
    if start == end {
        return false;
    }
    if start < end {
        current >= start && current < end
    } else {
        // Cross-midnight window, e.g. 23:00 -> 07:00
        current >= start || current < end
    }
}

impl HeartbeatGuard {
    pub fn new(cfg: HeartbeatGuardConfig) -> Result<Self, String> {
        if !(0.0..=1.0).contains(&cfg.realtime_ratio) {
            return Err(format!("realtime_ratio must be in [0, 1], got {}", cfg.realtime_ratio));
        }
        let quiet_start = parse_hhmm(&cfg.quiet_start)?;
        let quiet_end = parse_hhmm(&cfg.quiet_end)?;
        Ok(Self {
            cfg,
            quiet_start,
            quiet_end,
            current_day: None,
            realtime_used: 0,
            background_used: 0,
            realtime_tokens_used: 0,
            background_tokens_used: 0,
        })
    }

    pub fn realtime_call_limit(&self) -> u32 {
        (f64::from(self.cfg.daily_call_limit) * self.cfg.realtime_ratio).floor() as u32
    }

    pub fn background_call_limit(&self) -> u32 {
        self.cfg.daily_call_limit.saturating_sub(self.realtime_call_limit())
    }

    pub fn realtime_token_limit(&self) -> Option<u64> {
        self.cfg
            .daily_token_limit
            .map(|total| (total as f64 * self.cfg.realtime_ratio).floor() as u64)
    }

    pub fn background_token_limit(&self) -> Option<u64> {
        self.cfg.daily_token_limit.map(|total| {
            total.saturating_sub(self.realtime_token_limit().unwrap_or(0))
        })
    }

    fn maybe_roll_day(&mut self, now: DateTime<FixedOffset>) {
        let day = now.format("%Y-%m-%d").to_string();
        if self.current_day.as_deref() != Some(day.as_str()) {
            self.current_day = Some(day);
            self.realtime_used = 0;
            self.background_used = 0;
            self.realtime_tokens_used = 0;
            self.background_tokens_used = 0;
        }
    }

    pub fn is_quiet_hours(&self, now_rfc3339: &str) -> Result<bool, String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;
        let t = NaiveTime::from_hms_opt(now.hour(), now.minute(), now.second())
            .ok_or_else(|| "invalid time component".to_string())?;
        Ok(time_in_window(t, self.quiet_start, self.quiet_end))
    }

    /// Checks quiet hours (for proactive/background tasks) and lane call/token budgets.
    /// If allowed, consumes 1 call and `estimated_tokens` from the specified lane.
    /// Background exhaustion NEVER blocks realtime calls.
    pub fn check_and_consume(
        &mut self,
        lane: BudgetLane,
        now_rfc3339: &str,
        estimated_tokens: u64,
        is_proactive_or_background: bool,
    ) -> Result<GuardDecision, String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;
        self.maybe_roll_day(now);

        let rt_limit = self.realtime_call_limit();
        let bg_limit = self.background_call_limit();

        if is_proactive_or_background && self.is_quiet_hours(now_rfc3339)? {
            return Ok(self.decision(false, "quiet_hours", rt_limit, bg_limit));
        }

        match lane {
            BudgetLane::Realtime => {
                if self.realtime_used >= rt_limit {
                    return Ok(self.decision(false, "realtime_call_limit_exceeded", rt_limit, bg_limit));
                }
                if let Some(tok_limit) = self.realtime_token_limit()
                    && self.realtime_tokens_used.saturating_add(estimated_tokens) > tok_limit
                {
                    return Ok(self.decision(false, "realtime_token_limit_exceeded", rt_limit, bg_limit));
                }
                self.realtime_used += 1;
                self.realtime_tokens_used = self.realtime_tokens_used.saturating_add(estimated_tokens);
                Ok(self.decision(true, "allowed", rt_limit, bg_limit))
            }
            BudgetLane::Background => {
                if self.background_used >= bg_limit {
                    return Ok(self.decision(false, "background_call_limit_exceeded", rt_limit, bg_limit));
                }
                if let Some(tok_limit) = self.background_token_limit()
                    && self.background_tokens_used.saturating_add(estimated_tokens) > tok_limit
                {
                    return Ok(self.decision(false, "background_token_limit_exceeded", rt_limit, bg_limit));
                }
                self.background_used += 1;
                self.background_tokens_used = self.background_tokens_used.saturating_add(estimated_tokens);
                Ok(self.decision(true, "allowed", rt_limit, bg_limit))
            }
        }
    }

    pub fn record_actual_tokens(
        &mut self,
        lane: BudgetLane,
        now_rfc3339: &str,
        additional_tokens: u64,
    ) -> Result<(), String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;
        self.maybe_roll_day(now);
        match lane {
            BudgetLane::Realtime => {
                self.realtime_tokens_used = self.realtime_tokens_used.saturating_add(additional_tokens);
            }
            BudgetLane::Background => {
                self.background_tokens_used = self.background_tokens_used.saturating_add(additional_tokens);
            }
        }
        Ok(())
    }

    pub fn snapshot(&self) -> GuardDecision {
        self.decision(true, "snapshot", self.realtime_call_limit(), self.background_call_limit())
    }

    pub fn roll_day(&mut self, now_rfc3339: &str) -> Result<(), String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;
        self.maybe_roll_day(now);
        Ok(())
    }

    fn decision(&self, allowed: bool, reason: &str, rt_limit: u32, bg_limit: u32) -> GuardDecision {
        GuardDecision {
            allowed,
            reason: reason.to_string(),
            realtime_used: self.realtime_used,
            realtime_limit: rt_limit,
            background_used: self.background_used,
            background_limit: bg_limit,
            realtime_tokens_used: self.realtime_tokens_used,
            background_tokens_used: self.background_tokens_used,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn default_cfg(quiet_start: &str, quiet_end: &str) -> HeartbeatGuardConfig {
        HeartbeatGuardConfig {
            daily_call_limit: 30,
            realtime_ratio: 0.8,
            daily_token_limit: None,
            quiet_start: quiet_start.to_string(),
            quiet_end: quiet_end.to_string(),
        }
    }

    #[test]
    fn cross_midnight_quiet_hours_blocks_proactive_and_allows_realtime_chat() {
        let mut guard = HeartbeatGuard::new(default_cfg("23:00", "07:00")).unwrap();
        assert!(guard.is_quiet_hours("2026-12-15T23:30:00+08:00").unwrap());
        assert!(guard.is_quiet_hours("2026-12-16T03:15:00+08:00").unwrap());
        assert!(!guard.is_quiet_hours("2026-12-16T07:00:00+08:00").unwrap());
        assert!(!guard.is_quiet_hours("2026-12-15T22:59:00+08:00").unwrap());

        let bg = guard
            .check_and_consume(BudgetLane::Background, "2026-12-15T23:30:00+08:00", 0, true)
            .unwrap();
        assert!(!bg.allowed);
        assert_eq!(bg.reason, "quiet_hours");

        // User-initiated realtime chat is NOT blocked by quiet hours
        let rt = guard
            .check_and_consume(BudgetLane::Realtime, "2026-12-15T23:30:00+08:00", 0, false)
            .unwrap();
        assert!(rt.allowed);
    }

    #[test]
    fn budget_80_20_isolation_background_exhaustion_never_blocks_realtime() {
        let mut guard = HeartbeatGuard::new(default_cfg("01:00", "08:00")).unwrap();
        assert_eq!(guard.realtime_call_limit(), 24);
        assert_eq!(guard.background_call_limit(), 6);

        let ts = "2026-12-15T14:00:00+08:00";
        for _ in 0..6 {
            let d = guard.check_and_consume(BudgetLane::Background, ts, 0, true).unwrap();
            assert!(d.allowed);
        }
        let blocked_bg = guard.check_and_consume(BudgetLane::Background, ts, 0, true).unwrap();
        assert!(!blocked_bg.allowed);
        assert_eq!(blocked_bg.reason, "background_call_limit_exceeded");

        // Realtime lane is completely unaffected
        let rt = guard.check_and_consume(BudgetLane::Realtime, ts, 0, false).unwrap();
        assert!(rt.allowed);
        assert_eq!(rt.realtime_used, 1);
    }

    #[test]
    fn filter_rewrite_counts_toward_realtime_budget_and_resets_next_day() {
        let mut guard = HeartbeatGuard::new(default_cfg("01:00", "08:00")).unwrap();
        let day1 = "2026-12-15T15:00:00+08:00";
        // Primary reply + 1 filter rewrite = 2 realtime calls
        guard.check_and_consume(BudgetLane::Realtime, day1, 0, false).unwrap();
        let rewrite = guard.check_and_consume(BudgetLane::Realtime, day1, 0, false).unwrap();
        assert!(rewrite.allowed);
        assert_eq!(rewrite.realtime_used, 2);

        // Next day resets counters
        let day2 = "2026-12-16T09:00:00+08:00";
        let fresh = guard.check_and_consume(BudgetLane::Realtime, day2, 0, false).unwrap();
        assert!(fresh.allowed);
        assert_eq!(fresh.realtime_used, 1);
    }

    #[test]
    fn roll_day_resets_snapshot_counts_without_consuming() {
        let mut guard = HeartbeatGuard::new(default_cfg("01:00", "08:00")).unwrap();
        let day1 = "2026-12-15T15:00:00+08:00";
        guard.check_and_consume(BudgetLane::Background, day1, 0, true).unwrap();
        assert_eq!(guard.snapshot().background_used, 1);
        guard.roll_day("2026-12-16T09:00:00+08:00").unwrap();
        assert_eq!(guard.snapshot().background_used, 0);
    }
}
