use crate::config::CooldownGateConfig;
use chrono::{DateTime, Duration, FixedOffset};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Welcome,
    Ignored,
    Annoyed,
    UserInitiated,
}

impl Outcome {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "welcome" => Ok(Self::Welcome),
            "ignored" => Ok(Self::Ignored),
            "annoyed" => Ok(Self::Annoyed),
            "user_initiated" => Ok(Self::UserInitiated),
            other => Err(format!("unknown outcome '{other}'")),
        }
    }
}

#[derive(Debug, Clone)]
pub struct CooldownGate {
    cfg: CooldownGateConfig,
    locked_state: Option<String>,
    cooldown_until: Option<DateTime<FixedOffset>>,
}

impl CooldownGate {
    pub fn new(cfg: CooldownGateConfig) -> Self {
        Self {
            cfg,
            locked_state: None,
            cooldown_until: None,
        }
    }

    /// State-boundary cooldown check (replaces exponential backoff).
    /// Returns `(allowed, reason)`.
    pub fn can_speak(
        &mut self,
        now_rfc3339: &str,
        current_user_state: &str,
        topic_created_at_rfc3339: &str,
    ) -> Result<(bool, String), String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid now timestamp '{now_rfc3339}': {e}"))?;
        let topic_created_at = DateTime::parse_from_rfc3339(topic_created_at_rfc3339)
            .map_err(|e| format!("invalid topic_created_at timestamp '{topic_created_at_rfc3339}': {e}"))?;

        let topic_age = now.signed_duration_since(topic_created_at);
        if topic_age > Duration::minutes(self.cfg.topic_expiry_minutes) {
            return Ok((false, "topic_expired".to_string()));
        }

        if let Some(ref locked) = self.locked_state {
            if locked == current_user_state {
                return Ok((false, format!("state_locked:{locked}")));
            }
            // User state transitioned -> unlock automatically.
            self.locked_state = None;
        }

        if let Some(until) = self.cooldown_until {
            if now < until {
                return Ok((false, "welcome_cooldown".to_string()));
            }
            self.cooldown_until = None;
        }

        Ok((true, "allowed".to_string()))
    }

    pub fn record_outcome(
        &mut self,
        outcome: Outcome,
        state_at_event: &str,
        now_rfc3339: &str,
    ) -> Result<(), String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid now timestamp '{now_rfc3339}': {e}"))?;
        match outcome {
            Outcome::Welcome => {
                self.locked_state = None;
                self.cooldown_until = Some(now + Duration::minutes(self.cfg.welcome_cooldown_minutes));
            }
            Outcome::Ignored | Outcome::Annoyed => {
                self.locked_state = Some(state_at_event.to_string());
                self.cooldown_until = None;
            }
            Outcome::UserInitiated => {
                self.locked_state = None;
                self.cooldown_until = None;
            }
        }
        Ok(())
    }

    pub fn locked_state(&self) -> Option<&str> {
        self.locked_state.as_deref()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gate() -> CooldownGate {
        CooldownGate::new(CooldownGateConfig {
            welcome_cooldown_minutes: 60,
            topic_expiry_minutes: 60,
        })
    }

    #[test]
    fn state_change_unlocks_ignored_and_annoyed() {
        let mut g = gate();
        g.record_outcome(Outcome::Ignored, "focused_work", "2026-12-15T10:00:00+08:00")
            .unwrap();

        let (ok1, reason1) = g
            .can_speak(
                "2026-12-15T10:20:00+08:00",
                "focused_work",
                "2026-12-15T10:15:00+08:00",
            )
            .unwrap();
        assert!(!ok1);
        assert!(reason1.starts_with("state_locked"));

        let (ok2, reason2) = g
            .can_speak(
                "2026-12-15T10:25:00+08:00",
                "idle_light",
                "2026-12-15T10:20:00+08:00",
            )
            .unwrap();
        assert!(ok2);
        assert_eq!(reason2, "allowed");
    }

    #[test]
    fn user_initiated_unlocks_cooldown_immediately() {
        let mut g = gate();
        g.record_outcome(Outcome::Annoyed, "idle_light", "2026-12-15T11:00:00+08:00")
            .unwrap();
        let (ok1, _) = g
            .can_speak(
                "2026-12-15T11:10:00+08:00",
                "idle_light",
                "2026-12-15T11:05:00+08:00",
            )
            .unwrap();
        assert!(!ok1);

        g.record_outcome(Outcome::UserInitiated, "idle_light", "2026-12-15T11:12:00+08:00")
            .unwrap();
        let (ok2, reason2) = g
            .can_speak(
                "2026-12-15T11:15:00+08:00",
                "idle_light",
                "2026-12-15T11:13:00+08:00",
            )
            .unwrap();
        assert!(ok2);
        assert_eq!(reason2, "allowed");
    }

    #[test]
    fn topic_older_than_60_minutes_is_dropped() {
        let mut g = gate();
        let (ok, reason) = g
            .can_speak(
                "2026-12-15T12:01:00+08:00",
                "idle_light",
                "2026-12-15T11:00:00+08:00",
            )
            .unwrap();
        assert!(!ok);
        assert_eq!(reason, "topic_expired");
    }

    #[test]
    fn welcome_applies_short_60m_cooldown() {
        let mut g = gate();
        g.record_outcome(Outcome::Welcome, "idle_light", "2026-12-15T12:00:00+08:00")
            .unwrap();
        let (ok1, reason1) = g
            .can_speak(
                "2026-12-15T12:59:00+08:00",
                "idle_light",
                "2026-12-15T12:55:00+08:00",
            )
            .unwrap();
        assert!(!ok1);
        assert_eq!(reason1, "welcome_cooldown");

        let (ok2, _) = g
            .can_speak(
                "2026-12-15T13:00:00+08:00",
                "idle_light",
                "2026-12-15T12:55:00+08:00",
            )
            .unwrap();
        assert!(ok2);
    }
}
