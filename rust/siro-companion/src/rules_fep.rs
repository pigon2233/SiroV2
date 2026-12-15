use crate::config::RulesFepConfig;
use chrono::DateTime;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct FepRule {
    pub id: String,
    pub hypothesis: String,
    pub confidence: f64,
    pub evidence_count: u32,
    pub last_verified_at: String,
    pub half_life_days: f64,
    pub probe_strategy: String,
    pub cost: f64,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct FepRuleStore {
    pub clear_rules: Vec<FepRule>,
    pub unclear_rules: Vec<FepRule>,
}

impl FepRuleStore {
    pub fn from_json_str(raw: &str) -> Result<Self, String> {
        serde_json::from_str(raw).map_err(|e| format!("failed to parse rules_fep.json: {e}"))
    }

    pub fn from_file(path: &Path) -> Result<Self, String> {
        let raw = fs::read_to_string(path)
            .map_err(|e| format!("failed to read {}: {e}", path.display()))?;
        Self::from_json_str(&raw)
    }

    pub fn to_json_pretty(&self) -> Result<String, String> {
        serde_json::to_string_pretty(self).map_err(|e| format!("serialize rules_fep failed: {e}"))
    }

    pub fn add_hypothesis(&mut self, rule: FepRule) {
        if !self.clear_rules.iter().any(|r| r.id == rule.id)
            && !self.unclear_rules.iter().any(|r| r.id == rule.id)
        {
            self.unclear_rules.push(rule);
        }
    }

    /// Records a single observation.
    /// Promotes from `unclear_rules` -> `clear_rules` ONLY when
    /// `evidence_count >= promotion_min_evidence` (3) AND `confidence >= promotion_min_confidence` (0.80).
    /// Returns `"promoted" | "demoted" | "updated" | "not_found"`.
    pub fn record_evidence(
        &mut self,
        rule_id: &str,
        supports: bool,
        now_rfc3339: &str,
        cfg: &RulesFepConfig,
    ) -> Result<String, String> {
        // Validate timestamp format even if only stored.
        DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;

        if let Some(pos) = self.unclear_rules.iter().position(|r| r.id == rule_id) {
            let rule = &mut self.unclear_rules[pos];
            if supports {
                rule.evidence_count = rule.evidence_count.saturating_add(1);
                rule.confidence = (rule.confidence + cfg.evidence_confidence_step).clamp(0.0, 1.0);
            } else {
                rule.confidence = (rule.confidence - cfg.negative_confidence_step).clamp(0.0, 1.0);
            }
            rule.last_verified_at = now_rfc3339.to_string();

            if rule.evidence_count >= cfg.promotion_min_evidence
                && rule.confidence >= cfg.promotion_min_confidence
            {
                let promoted = self.unclear_rules.remove(pos);
                self.clear_rules.push(promoted);
                return Ok("promoted".to_string());
            }
            return Ok("updated".to_string());
        }

        if let Some(pos) = self.clear_rules.iter().position(|r| r.id == rule_id) {
            let rule = &mut self.clear_rules[pos];
            if supports {
                rule.evidence_count = rule.evidence_count.saturating_add(1);
                rule.confidence = (rule.confidence + cfg.evidence_confidence_step).clamp(0.0, 1.0);
            } else {
                rule.confidence = (rule.confidence - cfg.negative_confidence_step).clamp(0.0, 1.0);
            }
            rule.last_verified_at = now_rfc3339.to_string();

            if rule.confidence < cfg.demotion_confidence_threshold {
                let demoted = self.clear_rules.remove(pos);
                self.unclear_rules.push(demoted);
                return Ok("demoted".to_string());
            }
            return Ok("updated".to_string());
        }

        Ok("not_found".to_string())
    }

    /// Anti-dark-room half-life decay:
    /// Decays `clear_rules` confidence based on elapsed days since `last_verified_at`.
    /// Any rule falling below `demotion_confidence_threshold` is moved back to `unclear_rules`.
    /// Returns the IDs of demoted rules.
    pub fn apply_half_life_decay(
        &mut self,
        now_rfc3339: &str,
        cfg: &RulesFepConfig,
    ) -> Result<Vec<String>, String> {
        let now = DateTime::parse_from_rfc3339(now_rfc3339)
            .map_err(|e| format!("invalid RFC3339 timestamp '{now_rfc3339}': {e}"))?;

        let mut remaining_clear = Vec::with_capacity(self.clear_rules.len());
        let mut demoted_ids = Vec::new();

        for mut rule in self.clear_rules.drain(..) {
            let last = DateTime::parse_from_rfc3339(&rule.last_verified_at)
                .map_err(|e| format!("invalid last_verified_at '{}': {e}", rule.last_verified_at))?;
            let elapsed_secs = now.signed_duration_since(last).num_seconds();
            if elapsed_secs > 0 {
                let elapsed_days = (elapsed_secs as f64) / 86_400.0;
                let half_life = if rule.half_life_days > 0.0 {
                    rule.half_life_days
                } else {
                    cfg.default_half_life_days
                };
                rule.confidence *= 0.5_f64.powf(elapsed_days / half_life);
            }
            if rule.confidence < cfg.demotion_confidence_threshold {
                demoted_ids.push(rule.id.clone());
                self.unclear_rules.push(rule);
            } else {
                remaining_clear.push(rule);
            }
        }
        self.clear_rules = remaining_clear;
        Ok(demoted_ids)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fep_cfg() -> RulesFepConfig {
        RulesFepConfig {
            promotion_min_evidence: 3,
            promotion_min_confidence: 0.80,
            default_half_life_days: 30.0,
            demotion_confidence_threshold: 0.60,
            evidence_confidence_step: 0.15,
            negative_confidence_step: 0.25,
        }
    }

    fn sample_rule(id: &str, confidence: f64, evidence_count: u32, verified: &str) -> FepRule {
        FepRule {
            id: id.to_string(),
            hypothesis: "owner prefers concise replies while coding".to_string(),
            confidence,
            evidence_count,
            last_verified_at: verified.to_string(),
            half_life_days: 30.0,
            probe_strategy: "observe_reply_length".to_string(),
            cost: 0.0,
        }
    }

    #[test]
    fn requires_three_consistent_evidences_and_high_confidence_to_promote() {
        let cfg = fep_cfg();
        let mut store = FepRuleStore::default();
        store.add_hypothesis(sample_rule("r1", 0.50, 0, "2026-12-01T10:00:00+08:00"));

        // 1st evidence -> 0.65, count 1
        assert_eq!(
            store.record_evidence("r1", true, "2026-12-02T10:00:00+08:00", &cfg).unwrap(),
            "updated"
        );
        // 2nd evidence -> 0.80, count 2 (must NOT promote!)
        assert_eq!(
            store.record_evidence("r1", true, "2026-12-03T10:00:00+08:00", &cfg).unwrap(),
            "updated"
        );
        assert!(store.clear_rules.is_empty());
        assert_eq!(store.unclear_rules.len(), 1);

        // 3rd evidence -> 0.95, count 3 -> promotes!
        assert_eq!(
            store.record_evidence("r1", true, "2026-12-04T10:00:00+08:00", &cfg).unwrap(),
            "promoted"
        );
        assert_eq!(store.clear_rules.len(), 1);
        assert!(store.unclear_rules.is_empty());
    }

    #[test]
    fn thirty_day_half_life_demotes_unverified_clear_rule() {
        let cfg = fep_cfg();
        let mut store = FepRuleStore {
            clear_rules: vec![sample_rule("r1", 0.90, 3, "2026-11-01T10:00:00+08:00")],
            unclear_rules: vec![],
        };

        // After 30 days: 0.90 * 0.5 = 0.45 < 0.60 -> demoted back to unclear_rules
        let demoted = store
            .apply_half_life_decay("2026-12-01T10:00:00+08:00", &cfg)
            .unwrap();
        assert_eq!(demoted, vec!["r1".to_string()]);
        assert!(store.clear_rules.is_empty());
        assert_eq!(store.unclear_rules.len(), 1);
        assert!((store.unclear_rules[0].confidence - 0.45).abs() < 1e-6);
    }
}
