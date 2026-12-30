use crate::anti_sycophancy::AntiSycophancyFilter;
use crate::config::CompanionConfig;
use crate::cooldown_gate::{CooldownGate, Outcome};
use crate::core_stance::{CoreStance, estimate_tokens};
use crate::heartbeat_guard::{BudgetLane, HeartbeatGuard};
use crate::rhythm::{RhythmEngine, classify_outcome, classify_user_state};
use crate::rules_fep::{FepRule, FepRuleStore};
use crate::telemetry::{TelemetryRecord, TelemetryReport, append_record, load_records};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::path::Path;

fn py_err(msg: String) -> PyErr {
    PyValueError::new_err(msg)
}

#[pyclass(name = "CoreStance")]
pub struct PyCoreStance {
    inner: CoreStance,
}

#[pymethods]
impl PyCoreStance {
    #[staticmethod]
    pub fn from_file(path: &str) -> PyResult<Self> {
        let inner = CoreStance::from_file(Path::new(path)).map_err(py_err)?;
        Ok(Self { inner })
    }

    #[staticmethod]
    pub fn from_yaml(raw: &str) -> PyResult<Self> {
        let inner = CoreStance::from_yaml_str(raw).map_err(py_err)?;
        Ok(Self { inner })
    }

    pub fn render_prompt_block(&self) -> String {
        self.inner.render_prompt_block()
    }

    #[getter]
    pub fn max_prompt_tokens(&self) -> usize {
        self.inner.max_prompt_tokens
    }

    #[getter]
    pub fn read_only(&self) -> bool {
        self.inner.read_only
    }
}

#[pyclass(name = "HeartbeatGuard")]
pub struct PyHeartbeatGuard {
    inner: HeartbeatGuard,
}

#[pymethods]
impl PyHeartbeatGuard {
    #[staticmethod]
    pub fn from_config_file(path: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_file(Path::new(path)).map_err(py_err)?;
        let inner = HeartbeatGuard::new(cfg.heartbeat_guard).map_err(py_err)?;
        Ok(Self { inner })
    }

    #[staticmethod]
    pub fn from_config_yaml(raw: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_yaml_str(raw).map_err(py_err)?;
        let inner = HeartbeatGuard::new(cfg.heartbeat_guard).map_err(py_err)?;
        Ok(Self { inner })
    }

    pub fn is_quiet_hours(&self, now_rfc3339: &str) -> PyResult<bool> {
        self.inner.is_quiet_hours(now_rfc3339).map_err(py_err)
    }

    #[pyo3(signature = (lane, now_rfc3339, estimated_tokens=0, is_proactive_or_background=false))]
    pub fn check_and_consume(
        &mut self,
        lane: &str,
        now_rfc3339: &str,
        estimated_tokens: u64,
        is_proactive_or_background: bool,
    ) -> PyResult<(bool, String, u32, u32, u32, u32)> {
        let parsed_lane = match lane {
            "realtime" => BudgetLane::Realtime,
            "background" => BudgetLane::Background,
            other => return Err(py_err(format!("unknown lane '{other}'"))),
        };
        let d = self
            .inner
            .check_and_consume(
                parsed_lane,
                now_rfc3339,
                estimated_tokens,
                is_proactive_or_background,
            )
            .map_err(py_err)?;
        Ok((
            d.allowed,
            d.reason,
            d.realtime_used,
            d.realtime_limit,
            d.background_used,
            d.background_limit,
        ))
    }

    pub fn record_actual_tokens(
        &mut self,
        lane: &str,
        now_rfc3339: &str,
        additional_tokens: u64,
    ) -> PyResult<()> {
        let parsed_lane = match lane {
            "realtime" => BudgetLane::Realtime,
            "background" => BudgetLane::Background,
            other => return Err(py_err(format!("unknown lane '{other}'"))),
        };
        self.inner
            .record_actual_tokens(parsed_lane, now_rfc3339, additional_tokens)
            .map_err(py_err)
    }

    pub fn snapshot(&self) -> (u32, u32, u32, u32, u64, u64) {
        let s = self.inner.snapshot();
        (
            s.realtime_used,
            s.realtime_limit,
            s.background_used,
            s.background_limit,
            s.realtime_tokens_used,
            s.background_tokens_used,
        )
    }

    pub fn roll_day(&mut self, now_rfc3339: &str) -> PyResult<()> {
        self.inner.roll_day(now_rfc3339).map_err(py_err)
    }
}

#[pyclass(name = "CooldownGate")]
pub struct PyCooldownGate {
    inner: CooldownGate,
}

#[pymethods]
impl PyCooldownGate {
    #[staticmethod]
    pub fn from_config_file(path: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_file(Path::new(path)).map_err(py_err)?;
        Ok(Self {
            inner: CooldownGate::new(cfg.cooldown_gate),
        })
    }

    #[staticmethod]
    pub fn from_config_yaml(raw: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_yaml_str(raw).map_err(py_err)?;
        Ok(Self {
            inner: CooldownGate::new(cfg.cooldown_gate),
        })
    }

    pub fn can_speak(
        &mut self,
        now_rfc3339: &str,
        current_user_state: &str,
        topic_created_at_rfc3339: &str,
    ) -> PyResult<(bool, String)> {
        self.inner
            .can_speak(now_rfc3339, current_user_state, topic_created_at_rfc3339)
            .map_err(py_err)
    }

    pub fn record_outcome(
        &mut self,
        outcome: &str,
        state_at_event: &str,
        now_rfc3339: &str,
    ) -> PyResult<()> {
        let parsed = Outcome::parse(outcome).map_err(py_err)?;
        self.inner
            .record_outcome(parsed, state_at_event, now_rfc3339)
            .map_err(py_err)
    }

    #[getter]
    pub fn locked_state(&self) -> Option<String> {
        self.inner.locked_state().map(ToOwned::to_owned)
    }
}

#[pyclass(name = "RhythmEngine")]
pub struct PyRhythmEngine {
    inner: RhythmEngine,
}

#[pymethods]
impl PyRhythmEngine {
    #[staticmethod]
    pub fn from_config_file(path: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_file(Path::new(path)).map_err(py_err)?;
        Ok(Self {
            inner: RhythmEngine::new(cfg.rhythm),
        })
    }

    #[staticmethod]
    pub fn from_config_yaml(raw: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_yaml_str(raw).map_err(py_err)?;
        Ok(Self {
            inner: RhythmEngine::new(cfg.rhythm),
        })
    }

    pub fn energy_at(&self, now_rfc3339: &str) -> PyResult<f64> {
        self.inner.energy_at(now_rfc3339).map_err(py_err)
    }

    pub fn phase_state(&self, now_rfc3339: &str) -> PyResult<String> {
        self.inner.phase_state(now_rfc3339).map_err(py_err)
    }

    pub fn couple_daily(&mut self, user_peak_hour: f64) -> f64 {
        self.inner.couple_daily(user_peak_hour)
    }

    pub fn can_open_window(
        &self,
        now_rfc3339: &str,
        user_system_state: &str,
        minutes_since_last_chat: i64,
    ) -> PyResult<(bool, f64, String)> {
        self.inner
            .can_open_window(now_rfc3339, user_system_state, minutes_since_last_chat)
            .map_err(py_err)
    }

    #[getter]
    pub fn peak_hour(&self) -> f64 {
        self.inner.peak_hour()
    }
}

#[pyclass(name = "AntiSycophancyFilter")]
pub struct PyAntiSycophancyFilter {
    inner: AntiSycophancyFilter,
}

#[pymethods]
impl PyAntiSycophancyFilter {
    #[staticmethod]
    pub fn from_config_file(path: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_file(Path::new(path)).map_err(py_err)?;
        let inner = AntiSycophancyFilter::new(cfg.anti_sycophancy).map_err(py_err)?;
        Ok(Self { inner })
    }

    #[staticmethod]
    pub fn from_config_yaml(raw: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_yaml_str(raw).map_err(py_err)?;
        let inner = AntiSycophancyFilter::new(cfg.anti_sycophancy).map_err(py_err)?;
        Ok(Self { inner })
    }

    pub fn inspect(&self, text: &str) -> (bool, Vec<String>, bool, String) {
        let r = self.inner.inspect(text);
        (r.flagged, r.matched_patterns, r.should_rewrite, r.rewrite_instruction)
    }

    pub fn dynamic_max_tokens(&self, resonance_7d: f64, base_max_tokens: u32) -> u32 {
        self.inner.dynamic_max_tokens(resonance_7d, base_max_tokens)
    }

    #[getter]
    pub fn max_rewrites(&self) -> u32 {
        self.inner.max_rewrites()
    }
}

#[pyclass(name = "FepRuleStore")]
pub struct PyFepRuleStore {
    inner: FepRuleStore,
    cfg: crate::config::RulesFepConfig,
}

#[pymethods]
impl PyFepRuleStore {
    #[staticmethod]
    pub fn from_files(rules_path: &str, config_path: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_file(Path::new(config_path)).map_err(py_err)?;
        let inner = FepRuleStore::from_file(Path::new(rules_path)).map_err(py_err)?;
        Ok(Self {
            inner,
            cfg: cfg.rules_fep,
        })
    }

    #[staticmethod]
    pub fn from_strings(rules_json: &str, config_yaml: &str) -> PyResult<Self> {
        let cfg = CompanionConfig::from_yaml_str(config_yaml).map_err(py_err)?;
        let inner = FepRuleStore::from_json_str(rules_json).map_err(py_err)?;
        Ok(Self {
            inner,
            cfg: cfg.rules_fep,
        })
    }

    #[pyo3(signature = (id, hypothesis, confidence, now_rfc3339, half_life_days=None, probe_strategy="observe", cost=0.0))]
    pub fn add_hypothesis(
        &mut self,
        id: &str,
        hypothesis: &str,
        confidence: f64,
        now_rfc3339: &str,
        half_life_days: Option<f64>,
        probe_strategy: &str,
        cost: f64,
    ) {
        self.inner.add_hypothesis(FepRule {
            id: id.to_string(),
            hypothesis: hypothesis.to_string(),
            confidence,
            evidence_count: 0,
            last_verified_at: now_rfc3339.to_string(),
            half_life_days: half_life_days.unwrap_or(self.cfg.default_half_life_days),
            probe_strategy: probe_strategy.to_string(),
            cost,
        });
    }

    pub fn record_evidence(
        &mut self,
        rule_id: &str,
        supports: bool,
        now_rfc3339: &str,
    ) -> PyResult<String> {
        self.inner
            .record_evidence(rule_id, supports, now_rfc3339, &self.cfg)
            .map_err(py_err)
    }

    pub fn apply_half_life_decay(&mut self, now_rfc3339: &str) -> PyResult<Vec<String>> {
        self.inner
            .apply_half_life_decay(now_rfc3339, &self.cfg)
            .map_err(py_err)
    }

    pub fn to_json(&self) -> PyResult<String> {
        self.inner.to_json_pretty().map_err(py_err)
    }

    pub fn clear_rule_ids(&self) -> Vec<String> {
        self.inner.clear_rules.iter().map(|r| r.id.clone()).collect()
    }

    pub fn unclear_rule_ids(&self) -> Vec<String> {
        self.inner.unclear_rules.iter().map(|r| r.id.clone()).collect()
    }
}

#[pyfunction]
#[pyo3(signature = (config_path, now_rfc3339, idle_minutes, active_app_class=None, active_process=None, is_fullscreen=false, minutes_since_last_work_chat=None))]
pub fn py_classify_user_state(
    config_path: &str,
    now_rfc3339: &str,
    idle_minutes: i64,
    active_app_class: Option<&str>,
    active_process: Option<&str>,
    is_fullscreen: bool,
    minutes_since_last_work_chat: Option<i64>,
) -> PyResult<String> {
    let cfg = CompanionConfig::from_file(Path::new(config_path)).map_err(py_err)?;
    classify_user_state(
        now_rfc3339,
        idle_minutes,
        active_app_class,
        active_process,
        is_fullscreen,
        minutes_since_last_work_chat,
        &cfg.user_state,
    )
    .map_err(py_err)
}

#[pyfunction]
#[pyo3(signature = (config_path, reply_text=None, elapsed_minutes=0.0, ui_closed_seconds=None, turns_continued=0))]
pub fn py_classify_outcome(
    config_path: &str,
    reply_text: Option<&str>,
    elapsed_minutes: f64,
    ui_closed_seconds: Option<i64>,
    turns_continued: u32,
) -> PyResult<String> {
    let cfg = CompanionConfig::from_file(Path::new(config_path)).map_err(py_err)?;
    Ok(classify_outcome(
        reply_text,
        elapsed_minutes,
        ui_closed_seconds,
        turns_continued,
        &cfg.outcome,
    ))
}

#[pyfunction]
#[pyo3(signature = (log_path, timestamp, event_id, trigger_source, topic_age_minutes, user_system_state, interactions_in_current_window, user_outcome, reply_latency_sec=None, turns_continued=0))]
#[allow(clippy::too_many_arguments)]
pub fn py_append_telemetry(
    log_path: &str,
    timestamp: &str,
    event_id: &str,
    trigger_source: &str,
    topic_age_minutes: f64,
    user_system_state: &str,
    interactions_in_current_window: u32,
    user_outcome: &str,
    reply_latency_sec: Option<f64>,
    turns_continued: u32,
) -> PyResult<()> {
    let rec = TelemetryRecord {
        timestamp: timestamp.to_string(),
        event_id: event_id.to_string(),
        trigger_source: trigger_source.to_string(),
        topic_age_minutes,
        user_system_state: user_system_state.to_string(),
        interactions_in_current_window,
        user_outcome: user_outcome.to_string(),
        reply_latency_sec,
        turns_continued,
    };
    append_record(Path::new(log_path), &rec).map_err(py_err)
}

#[pyfunction]
pub fn py_telemetry_report_json(log_path: &str, config_path: &str) -> PyResult<String> {
    let cfg = CompanionConfig::from_file(Path::new(config_path)).map_err(py_err)?;
    let records = load_records(Path::new(log_path)).map_err(py_err)?;
    let report = TelemetryReport::from_records(
        &records,
        cfg.telemetry.min_reliable_samples,
        &cfg.telemetry.age_buckets_minutes,
    );
    serde_json::to_string(&report).map_err(|e| py_err(e.to_string()))
}

#[pyfunction]
pub fn py_estimate_tokens(text: &str) -> usize {
    estimate_tokens(text)
}

#[pymodule]
fn siro_companion(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyCoreStance>()?;
    m.add_class::<PyHeartbeatGuard>()?;
    m.add_class::<PyCooldownGate>()?;
    m.add_class::<PyRhythmEngine>()?;
    m.add_class::<PyAntiSycophancyFilter>()?;
    m.add_class::<PyFepRuleStore>()?;
    m.add_function(wrap_pyfunction!(py_classify_user_state, m)?)?;
    m.add_function(wrap_pyfunction!(py_classify_outcome, m)?)?;
    m.add_function(wrap_pyfunction!(py_append_telemetry, m)?)?;
    m.add_function(wrap_pyfunction!(py_telemetry_report_json, m)?)?;
    m.add_function(wrap_pyfunction!(py_estimate_tokens, m)?)?;
    Ok(())
}
