use chrono::DateTime;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct TelemetryRecord {
    pub timestamp: String,
    pub event_id: String,
    pub trigger_source: String,
    pub topic_age_minutes: f64,
    pub user_system_state: String,
    pub interactions_in_current_window: u32,
    pub user_outcome: String,
    pub reply_latency_sec: Option<f64>,
    pub turns_continued: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BucketStats {
    pub total: usize,
    pub annoyed: usize,
    pub welcome: usize,
    pub ignored: usize,
    pub annoyed_rate: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct TelemetryReport {
    pub total_samples: usize,
    pub min_reliable_samples: usize,
    pub low_sample_warning: bool,
    pub observed_days: usize,
    pub observed_hours: f64,
    pub daily_welcome_openings: f64,
    pub hourly_annoyed_rate: f64,
    pub annoyed_by_user_state: BTreeMap<String, BucketStats>,
    pub topic_age_vs_annoyed: BTreeMap<String, BucketStats>,
}

pub fn append_record(path: &Path, record: &TelemetryRecord) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("failed to create dir {}: {e}", parent.display()))?;
    }
    let line = serde_json::to_string(record)
        .map_err(|e| format!("failed to serialize telemetry record: {e}"))?;
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .map_err(|e| format!("failed to open {}: {e}", path.display()))?;
    writeln!(file, "{line}").map_err(|e| format!("failed to write telemetry line: {e}"))
}

pub fn load_records(path: &Path) -> Result<Vec<TelemetryRecord>, String> {
    if !path.exists() {
        return Ok(Vec::new());
    }
    let raw = fs::read_to_string(path)
        .map_err(|e| format!("failed to read {}: {e}", path.display()))?;
    let mut out = Vec::new();
    for (idx, line) in raw.lines().enumerate() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let rec: TelemetryRecord = serde_json::from_str(trimmed)
            .map_err(|e| format!("invalid jsonl at line {}: {e}", idx + 1))?;
        out.push(rec);
    }
    Ok(out)
}

fn bucket_label(age_minutes: f64, edges: &[f64]) -> String {
    let mut prev = 0.0_f64;
    for &edge in edges {
        if age_minutes < edge {
            return format!("{prev:.0}-{edge:.0}m");
        }
        prev = edge;
    }
    format!("{prev:.0}m+")
}

impl TelemetryReport {
    pub fn from_records(
        records: &[TelemetryRecord],
        min_reliable_samples: usize,
        age_buckets_minutes: &[f64],
    ) -> Self {
        let total_samples = records.len();
        let mut days = BTreeSet::new();
        let mut min_ts: Option<i64> = None;
        let mut max_ts: Option<i64> = None;
        let mut welcome_total = 0usize;
        let mut annoyed_total = 0usize;

        let mut by_state: BTreeMap<String, BucketStats> = BTreeMap::new();
        let mut by_age: BTreeMap<String, BucketStats> = BTreeMap::new();

        for rec in records {
            if let Ok(dt) = DateTime::parse_from_rfc3339(&rec.timestamp) {
                days.insert(dt.format("%Y-%m-%d").to_string());
                let secs = dt.timestamp();
                min_ts = Some(min_ts.map_or(secs, |m| m.min(secs)));
                max_ts = Some(max_ts.map_or(secs, |m| m.max(secs)));
            }
            if rec.user_outcome == "welcome" {
                welcome_total += 1;
            }
            if rec.user_outcome == "annoyed" {
                annoyed_total += 1;
            }

            let state_entry = by_state
                .entry(rec.user_system_state.clone())
                .or_insert(BucketStats {
                    total: 0,
                    annoyed: 0,
                    welcome: 0,
                    ignored: 0,
                    annoyed_rate: 0.0,
                });
            update_bucket(state_entry, &rec.user_outcome);

            let label = bucket_label(rec.topic_age_minutes, age_buckets_minutes);
            let age_entry = by_age.entry(label).or_insert(BucketStats {
                total: 0,
                annoyed: 0,
                welcome: 0,
                ignored: 0,
                annoyed_rate: 0.0,
            });
            update_bucket(age_entry, &rec.user_outcome);
        }

        for stats in by_state.values_mut() {
            if stats.total > 0 {
                stats.annoyed_rate = stats.annoyed as f64 / stats.total as f64;
            }
        }
        for stats in by_age.values_mut() {
            if stats.total > 0 {
                stats.annoyed_rate = stats.annoyed as f64 / stats.total as f64;
            }
        }

        let observed_days = days.len().max(usize::from(total_samples > 0));
        let observed_hours = match (min_ts, max_ts) {
            (Some(a), Some(b)) if b > a => ((b - a) as f64 / 3600.0).max(1.0),
            (Some(_), Some(_)) => 1.0,
            _ => 0.0,
        };

        let daily_welcome_openings = if observed_days > 0 {
            welcome_total as f64 / observed_days as f64
        } else {
            0.0
        };
        let hourly_annoyed_rate = if observed_hours > 0.0 {
            annoyed_total as f64 / observed_hours
        } else {
            0.0
        };

        Self {
            total_samples,
            min_reliable_samples,
            low_sample_warning: total_samples < min_reliable_samples,
            observed_days,
            observed_hours,
            daily_welcome_openings,
            hourly_annoyed_rate,
            annoyed_by_user_state: by_state,
            topic_age_vs_annoyed: by_age,
        }
    }

    pub fn format_human(&self) -> String {
        let mut out = String::new();
        out.push_str("=== SIRO 2.1 Telemetry Report ===\n");
        out.push_str(&format!(
            "樣本數: {} (觀測天數: {}, 觀測時數: {:.1}h)\n",
            self.total_samples, self.observed_days, self.observed_hours
        ));
        if self.low_sample_warning {
            out.push_str(&format!(
                "[僅供參考] 目前樣本數 {} 低於建議門檻 {}，統計結果僅供參考。\n",
                self.total_samples, self.min_reliable_samples
            ));
        }
        out.push_str(&format!(
            "日均受歡迎開口 (welcome/day): {:.2}\n",
            self.daily_welcome_openings
        ));
        out.push_str(&format!(
            "每小時煩人率 (annoyed/hour): {:.3}\n",
            self.hourly_annoyed_rate
        ));
        out.push_str("\n[各 user_system_state 踩雷分布]\n");
        if self.annoyed_by_user_state.is_empty() {
            out.push_str("  (無資料)\n");
        } else {
            for (state, s) in &self.annoyed_by_user_state {
                out.push_str(&format!(
                    "  - {state}: total={}, welcome={}, ignored={}, annoyed={} (煩人率 {:.1}%)\n",
                    s.total,
                    s.welcome,
                    s.ignored,
                    s.annoyed,
                    s.annoyed_rate * 100.0
                ));
            }
        }
        out.push_str("\n[topic_age_minutes 與煩人率關聯]\n");
        if self.topic_age_vs_annoyed.is_empty() {
            out.push_str("  (無資料)\n");
        } else {
            for (bucket, s) in &self.topic_age_vs_annoyed {
                out.push_str(&format!(
                    "  - {bucket}: total={}, annoyed={} (煩人率 {:.1}%)\n",
                    s.total,
                    s.annoyed,
                    s.annoyed_rate * 100.0
                ));
            }
        }
        out
    }
}

fn update_bucket(stats: &mut BucketStats, outcome: &str) {
    stats.total += 1;
    match outcome {
        "annoyed" => stats.annoyed += 1,
        "welcome" => stats.welcome += 1,
        "ignored" => stats.ignored += 1,
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn report_flags_low_sample_count_and_computes_distributions() {
        let records = vec![
            TelemetryRecord {
                timestamp: "2026-12-15T10:00:00+08:00".to_string(),
                event_id: "e1".to_string(),
                trigger_source: "initiative".to_string(),
                topic_age_minutes: 5.0,
                user_system_state: "idle_light".to_string(),
                interactions_in_current_window: 1,
                user_outcome: "welcome".to_string(),
                reply_latency_sec: Some(18.0),
                turns_continued: 3,
            },
            TelemetryRecord {
                timestamp: "2026-12-15T12:00:00+08:00".to_string(),
                event_id: "e2".to_string(),
                trigger_source: "initiative".to_string(),
                topic_age_minutes: 48.0,
                user_system_state: "focused_work".to_string(),
                interactions_in_current_window: 0,
                user_outcome: "annoyed".to_string(),
                reply_latency_sec: Some(5.0),
                turns_continued: 0,
            },
        ];
        let report = TelemetryReport::from_records(&records, 20, &[15.0, 30.0, 45.0, 60.0]);
        assert!(report.low_sample_warning);
        assert_eq!(report.total_samples, 2);
        assert!((report.daily_welcome_openings - 1.0).abs() < 1e-6);
        assert!((report.hourly_annoyed_rate - 0.5).abs() < 1e-6);
        let text = report.format_human();
        assert!(text.contains("僅供參考"));
        assert!(text.contains("focused_work"));
    }
}
