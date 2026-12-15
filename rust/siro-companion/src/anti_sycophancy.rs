use crate::config::AntiSycophancyConfig;
use regex::Regex;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FilterResult {
    pub flagged: bool,
    pub matched_patterns: Vec<String>,
    pub should_rewrite: bool,
    pub rewrite_instruction: String,
}

#[derive(Debug, Clone)]
pub struct AntiSycophancyFilter {
    cfg: AntiSycophancyConfig,
    compiled: Vec<(String, Regex)>,
}

impl AntiSycophancyFilter {
    pub fn new(cfg: AntiSycophancyConfig) -> Result<Self, String> {
        let mut compiled = Vec::with_capacity(cfg.patterns.len());
        for pat in &cfg.patterns {
            let re = Regex::new(pat)
                .map_err(|e| format!("invalid anti_sycophancy regex '{pat}': {e}"))?;
            compiled.push((pat.clone(), re));
        }
        Ok(Self { cfg, compiled })
    }

    pub fn inspect(&self, text: &str) -> FilterResult {
        let mut matched = Vec::new();
        for (pat, re) in &self.compiled {
            if re.is_match(text) {
                matched.push(pat.clone());
            }
        }
        let flagged = !matched.is_empty();
        FilterResult {
            flagged,
            matched_patterns: matched,
            should_rewrite: flagged && self.cfg.rewrite_on_match && self.cfg.max_rewrites > 0,
            rewrite_instruction: self.cfg.rewrite_instruction.clone(),
        }
    }

    pub fn max_rewrites(&self) -> u32 {
        self.cfg.max_rewrites
    }

    /// Maps 7-day resonance in [0.0, 1.0] to a dynamic max_tokens budget.
    pub fn dynamic_max_tokens(&self, resonance_7d: f64, base_max_tokens: u32) -> u32 {
        let clamped = resonance_7d.clamp(0.0, 1.0);
        let ratio = self.cfg.min_tokens_ratio
            + (self.cfg.max_tokens_ratio - self.cfg.min_tokens_ratio) * clamped;
        ((f64::from(base_max_tokens) * ratio).round() as u32).max(1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_filter() -> AntiSycophancyFilter {
        AntiSycophancyFilter::new(AntiSycophancyConfig {
            rewrite_on_match: true,
            max_rewrites: 1,
            patterns: vec![
                "我完全理解您的感受".to_string(),
                "如果您還有任何需要".to_string(),
                "隨時告訴我".to_string(),
                "很樂意為您效勞".to_string(),
            ],
            rewrite_instruction: "請去掉客服客套句，直接用自然口語重說一次。".to_string(),
            min_tokens_ratio: 0.4,
            max_tokens_ratio: 1.0,
        })
        .unwrap()
    }

    #[test]
    fn catches_canned_customer_service_phrases() {
        let f = sample_filter();
        let res = f.inspect("好的，如果您還有任何需要，歡迎隨時告訴我！");
        assert!(res.flagged);
        assert!(res.should_rewrite);
        assert_eq!(res.matched_patterns.len(), 2);
    }

    #[test]
    fn passes_natural_companion_reply() {
        let f = sample_filter();
        let res = f.inspect("這段 Rust 寫得滿俐落的，不過兩點了還不睡喔？");
        assert!(!res.flagged);
        assert!(!res.should_rewrite);
    }
}
