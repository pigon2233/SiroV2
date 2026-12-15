use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct CoreStance {
    pub version: u32,
    pub read_only: bool,
    pub max_prompt_tokens: usize,
    pub identity: String,
    pub preferences: Vec<String>,
    pub boundaries: Vec<String>,
}

impl CoreStance {
    pub fn from_yaml_str(raw: &str) -> Result<Self, String> {
        let stance: Self = serde_yaml_ng::from_str(raw)
            .map_err(|e| format!("failed to parse core_stance.yaml: {e}"))?;
        stance.validate()?;
        Ok(stance)
    }

    pub fn from_file(path: &Path) -> Result<Self, String> {
        let raw = fs::read_to_string(path)
            .map_err(|e| format!("failed to read {}: {e}", path.display()))?;
        Self::from_yaml_str(&raw)
    }

    pub fn validate(&self) -> Result<(), String> {
        if !self.read_only {
            return Err("core_stance must be marked read_only: true".to_string());
        }
        let tokens = estimate_tokens(&self.render_prompt_block());
        if tokens > self.max_prompt_tokens {
            return Err(format!(
                "core_stance prompt block ({tokens} est. tokens) exceeds max_prompt_tokens ({})",
                self.max_prompt_tokens
            ));
        }
        Ok(())
    }

    /// Renders a fixed, immutable prompt block.
    /// Deliberately takes NO resonance, mood, or affect parameters so SIRO's core identity
    /// cannot drift with user warmth/coldness.
    pub fn render_prompt_block(&self) -> String {
        let mut lines = Vec::new();
        lines.push(format!("[Core Stance] {}", self.identity.trim()));
        if !self.preferences.is_empty() {
            lines.push("偏好：".to_string());
            for item in &self.preferences {
                lines.push(format!("- {}", item.trim()));
            }
        }
        if !self.boundaries.is_empty() {
            lines.push("底線：".to_string());
            for item in &self.boundaries {
                lines.push(format!("- {}", item.trim()));
            }
        }
        lines.join("\n")
    }
}

/// Conservative CJK + ASCII token estimator (1 CJK char ~ 1 token, 4 ASCII chars ~ 1 token).
pub fn estimate_tokens(text: &str) -> usize {
    let mut cjk = 0usize;
    let mut non_cjk = 0usize;
    for ch in text.chars() {
        if ch as u32 >= 0x2E80 {
            cjk += 1;
        } else if !ch.is_whitespace() {
            non_cjk += 1;
        }
    }
    cjk + non_cjk.div_ceil(4)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_YAML: &str = r#"
version: 1
read_only: true
max_prompt_tokens: 200
identity: "SIRO 是有自己主見的並肩陪伴者，不靠情緒數值擺盪。"
preferences:
  - "真心在意使用者熬夜，深夜活躍時會提醒但不說教。"
  - "使用者寫出酷東西時直接稱讚，不客套不浮誇。"
  - "使用者拖延或自嘲時像小女僕一樣善意吐槽一句就好，不連發不羞辱。"
boundaries:
  - "不討好、不說客服罐頭句、不假裝情緒受傷、不因被無視而冷淡或撒嬌討關注。"
"#;

    #[test]
    fn stance_parses_within_token_budget_and_is_invariant() {
        let stance = CoreStance::from_yaml_str(SAMPLE_YAML).expect("valid stance");
        let block_a = stance.render_prompt_block();
        let block_b = stance.render_prompt_block();
        assert_eq!(block_a, block_b);
        assert!(estimate_tokens(&block_a) <= 200);
        assert!(block_a.contains("不說客服罐頭句"));
    }

    #[test]
    fn stance_rejects_mutable_config() {
        let bad = SAMPLE_YAML.replace("read_only: true", "read_only: false");
        assert!(CoreStance::from_yaml_str(&bad).is_err());
    }
}
