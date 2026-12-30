use crate::eventlog;
use glam::{Quat, Vec3};
use serde_json::json;
use std::collections::HashMap;
use std::path::Path;

pub const CROSSFADE_SECONDS: f32 = 0.35;

pub const MENU_GESTURES: &[(&str, &str)] = &[
    ("wave", "揮手"),
    ("bow", "鞠躬"),
    ("bye", "掰掰"),
    ("nod", "點頭"),
    ("shake", "搖頭"),
    ("think", "思考"),
    ("attention", "注意"),
    ("sit", "坐下"),
    ("clap", "拍手"),
    ("stretch", "伸懶腰"),
    ("hum", "哼歌"),
    ("notebook", "看筆記"),
    ("walk", "散步"),
];

const TALK_GESTURES: &[&str] = &["talk_offer", "talk_both", "talk_explain", "talk_self"];

#[derive(Clone)]
pub struct RotationTrack {
    pub times: Vec<f32>,
    pub values: Vec<Quat>,
}

#[derive(Clone)]
pub struct TranslationTrack {
    pub times: Vec<f32>,
    pub values: Vec<Vec3>,
}

#[derive(Clone)]
pub struct VrmaClip {
    pub name: String,
    pub duration: f32,
    pub looping: bool,
    pub rotations: HashMap<String, RotationTrack>,
    pub hips_translation: Option<TranslationTrack>,
}

impl VrmaClip {
    pub fn sample_bone_rot(&self, bone: &str, t: f32) -> Option<Quat> {
        let track = self.rotations.get(bone)?;
        if track.times.is_empty() || track.values.is_empty() {
            return None;
        }
        if track.times.len() == 1 || t <= track.times[0] {
            return Some(track.values[0]);
        }
        let last = track.times.len() - 1;
        if t >= track.times[last] {
            return Some(track.values[last]);
        }
        let idx = track.times.partition_point(|&k| k <= t).saturating_sub(1);
        let next = (idx + 1).min(last);
        let dt = (track.times[next] - track.times[idx]).max(1e-6);
        let frac = ((t - track.times[idx]) / dt).clamp(0.0, 1.0);
        Some(track.values[idx].slerp(track.values[next], frac).normalize())
    }

    pub fn sample_hips_trans(&self, t: f32) -> Option<Vec3> {
        let track = self.hips_translation.as_ref()?;
        if track.times.is_empty() || track.values.is_empty() {
            return None;
        }
        if track.times.len() == 1 || t <= track.times[0] {
            return Some(track.values[0]);
        }
        let last = track.times.len() - 1;
        if t >= track.times[last] {
            return Some(track.values[last]);
        }
        let idx = track.times.partition_point(|&k| k <= t).saturating_sub(1);
        let next = (idx + 1).min(last);
        let dt = (track.times[next] - track.times[idx]).max(1e-6);
        let frac = ((t - track.times[idx]) / dt).clamp(0.0, 1.0);
        Some(track.values[idx].lerp(track.values[next], frac))
    }
}

pub struct SampledPose {
    pub rotations: HashMap<String, Quat>,
    pub hips_translation: Option<Vec3>,
    pub expressions: HashMap<String, f32>,
}

struct ActiveClip {
    name: String,
    elapsed: f32,
    looping: bool,
}

struct HoldState {
    kind: String, // "sit" | "notebook"
    phase: u8,    // 0=enter, 1=loop, 2=exit
    until: f32,
    auto: bool,
}

pub struct MotionController {
    clips: HashMap<String, VrmaClip>,
    current: Option<ActiveClip>,
    previous: Option<ActiveClip>,
    fade_elapsed: f32,
    hold: Option<HoldState>,
    last_time: f32,
    next_blink_at: f32,
    blink_start: f32,
    next_talk_gesture_at: f32,
    talk_gesture_idx: usize,
    last_pose_signal: String,
    active_emotion: String,
    active_emotion_intensity: f32,
    emotion_weights: HashMap<String, f32>,
    reaction: Option<(String, f32, f32)>, // (expr, start, duration)
    mouth_smooth: f32,
    last_pose_log_at: f32,
}

impl MotionController {
    pub fn load_dir(motions_dir: &Path) -> Self {
        let mut clips = HashMap::new();
        let mut loop_flags: HashMap<String, bool> = HashMap::new();

        // Read pack.json if present for loop flags
        let pack_path = motions_dir.join("pack.json");
        if let Ok(raw) = std::fs::read_to_string(&pack_path)
            && let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw)
            && let Some(arr) = val.get("activities").and_then(|v| v.as_array())
        {
            for item in arr {
                if let (Some(act), Some(lp)) = (
                    item.get("activity").and_then(|v| v.as_str()),
                    item.get("loop").and_then(|v| v.as_bool()),
                ) {
                    loop_flags.insert(act.to_string(), lp);
                }
            }
        }

        if let Ok(entries) = std::fs::read_dir(motions_dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|s| s.to_str()) != Some("vrma") {
                    continue;
                }
                let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                    continue;
                };
                let default_loop = stem.starts_with("idle")
                    || stem == "sit_loop"
                    || stem == "notebook_read"
                    || stem == "walk"
                    || stem == "dangle";
                let looping = loop_flags.get(stem).copied().unwrap_or(default_loop);
                if let Ok(clip) = load_vrma_clip(&path, stem, looping) {
                    clips.insert(stem.to_string(), clip);
                }
            }
        }

        let current = if clips.contains_key("idle") {
            Some(ActiveClip {
                name: "idle".to_string(),
                elapsed: 0.0,
                looping: true,
            })
        } else {
            None
        };

        Self {
            clips,
            current,
            previous: None,
            fade_elapsed: CROSSFADE_SECONDS,
            hold: None,
            last_time: 0.0,
            next_blink_at: 2.2,
            blink_start: -1.0,
            next_talk_gesture_at: 2.0,
            talk_gesture_idx: 0,
            last_pose_signal: "idle".to_string(),
            active_emotion: "neutral".to_string(),
            active_emotion_intensity: 0.0,
            emotion_weights: HashMap::new(),
            reaction: None,
            mouth_smooth: 0.0,
            last_pose_log_at: -1.0,
        }
    }

    pub fn clip_count(&self) -> usize {
        self.clips.len()
    }

    pub fn set_emotion(&mut self, emotion: &str, intensity: f32) {
        self.active_emotion = emotion.to_string();
        self.active_emotion_intensity = intensity.clamp(0.0, 1.0);
        eventlog::emit(
            "body.expression.v1",
            "siro-os.vrma",
            json!({
                "name": self.active_emotion,
                "intensity": self.active_emotion_intensity,
            }),
        );
    }

    pub fn perform(&mut self, name: &str, now: f32) {
        if name == "sit" {
            self.start_hold("sit", now, 10.0, false);
            return;
        }
        if name == "notebook" {
            self.start_hold("notebook", now, 25.0, false);
            return;
        }
        if name == "pat" {
            self.reaction = Some(("happy".to_string(), now, 2.4));
        } else if name == "poke" {
            self.reaction = Some(("surprised".to_string(), now, 0.8));
        }
        self.hold = None;
        self.play_clip(name, None);
    }

    pub fn trigger_for_speech_text(&mut self, text: &str, now: f32) {
        let t = text.trim();
        let gesture = if contains_any(t, &["再見", "掰掰", "拜拜", "晚安", "下次見", "明天見", "bye"]) {
            Some("bye")
        } else if starts_with_any(t, &["你好", "您好", "嗨", "哈囉", "早安", "午安", "早啊", "hello", "hi"]) {
            Some("wave")
        } else if contains_any(t, &["謝謝", "感謝", "多謝", "抱歉", "對不起", "不好意思", "thank", "sorry"]) {
            Some("bow")
        } else if starts_with_any(t, &["不是", "不對", "不行", "不可以", "不會吧", "才不"]) {
            Some("shake")
        } else if starts_with_any(t, &["嗯", "讓我想想", "我想想", "想一下", "這個嘛"]) {
            Some("think")
        } else if starts_with_any(t, &["對", "是的", "沒錯", "好啊", "好的", "當然", "可以"]) {
            Some("nod")
        } else {
            None
        };
        if let Some(g) = gesture {
            self.perform(g, now);
        }
    }

    fn start_hold(&mut self, kind: &str, now: f32, duration: f32, auto: bool) {
        let enter_clip = if kind == "sit" { "sit_down" } else { "notebook_out" };
        if self.clips.contains_key(enter_clip) {
            self.hold = Some(HoldState {
                kind: kind.to_string(),
                phase: 0,
                until: now + duration,
                auto,
            });
            self.play_clip(enter_clip, Some(false));
        }
    }

    fn play_clip(&mut self, name: &str, override_loop: Option<bool>) {
        let Some(clip) = self.clips.get(name) else {
            return;
        };
        if let Some(cur) = &self.current
            && cur.name == name
            && cur.looping
        {
            return;
        }
        let looping = override_loop.unwrap_or(clip.looping);
        if let Some(cur) = &self.current {
            let finished = self
                .clips
                .get(&cur.name)
                .is_some_and(|c| !cur.looping && cur.elapsed >= c.duration);
            eventlog::emit(
                "body.clip.v1",
                "siro-os.vrma",
                json!({
                    "name": cur.name,
                    "phase": if finished { "end" } else { "interrupted" },
                    "elapsed": cur.elapsed,
                    "looping": cur.looping,
                }),
            );
        }
        self.previous = self.current.take();
        self.current = Some(ActiveClip {
            name: name.to_string(),
            elapsed: 0.0,
            looping,
        });
        self.fade_elapsed = 0.0;
        eventlog::emit(
            "body.clip.v1",
            "siro-os.vrma",
            json!({
                "name": name,
                "phase": "start",
                "looping": looping,
            }),
        );
    }

    fn desired_idle_clip(&self) -> &'static str {
        if self.active_emotion_intensity >= 0.45 {
            match self.active_emotion.as_str() {
                "happy" if self.clips.contains_key("idle_happy") => return "idle_happy",
                "sad" if self.clips.contains_key("idle_sad") => return "idle_sad",
                "angry" if self.clips.contains_key("idle_angry") => return "idle_angry",
                "relaxed" if self.clips.contains_key("idle_relaxed") => return "idle_relaxed",
                _ => {}
            }
        }
        "idle"
    }

    pub fn update(
        &mut self,
        now: f32,
        pose_signal: &str,
        is_speaking: bool,
        mouth_level: f32,
    ) -> SampledPose {
        let dt = (now - self.last_time).clamp(0.0, 0.1);
        self.last_time = now;

        // Follow real state signal (signal.py / /v1/brain/os/avatar) — never fake notebook!
        if pose_signal != self.last_pose_signal {
            self.last_pose_signal = pose_signal.to_string();
            match pose_signal {
                "notebook" => self.start_hold("notebook", now, 25.0, true),
                "sit" => self.start_hold("sit", now, 25.0, true),
                "think" => self.perform("think", now),
                "stretch" => self.perform("stretch", now),
                "look_around" => self.perform("look_around", now),
                "walk" => self.play_clip("walk", Some(true)),
                "attention" | "idle" => {
                    if let Some(h) = &mut self.hold
                        && h.auto
                    {
                        h.until = now;
                    }
                    let idle_name = self.desired_idle_clip();
                    self.play_clip(idle_name, Some(true));
                }
                _ => {}
            }
        }

        // Periodic natural hand gestures while speaking (only when in idle)
        if is_speaking {
            if let Some(h) = &mut self.hold
                && h.auto
            {
                h.until = now;
            }
            if now >= self.next_talk_gesture_at {
                let in_idle = self
                    .current
                    .as_ref()
                    .is_some_and(|c| c.name.starts_with("idle"));
                if in_idle {
                    let g = TALK_GESTURES[self.talk_gesture_idx % TALK_GESTURES.len()];
                    self.talk_gesture_idx = self.talk_gesture_idx.wrapping_add(1);
                    self.play_clip(g, Some(false));
                }
                self.next_talk_gesture_at = now + 4.5;
            }
        } else {
            self.next_talk_gesture_at = now + 1.8;
        }

        // Advance active & previous clips
        self.fade_elapsed = (self.fade_elapsed + dt).min(CROSSFADE_SECONDS);
        if let Some(prev) = &mut self.previous {
            prev.elapsed += dt;
        }
        let mut finished_current = false;
        if let Some(cur) = &mut self.current {
            cur.elapsed += dt;
            if let Some(clip) = self.clips.get(&cur.name) {
                if cur.looping && clip.duration > 0.0 {
                    cur.elapsed %= clip.duration;
                } else if cur.elapsed >= clip.duration {
                    finished_current = true;
                }
            }
        }

        // Handle held states (sit_down -> sit_loop -> stand_up, notebook_out -> notebook_read -> notebook_away)
        let mut next_clip_to_play: Option<(String, bool)> = None;
        if let Some(h) = &mut self.hold {
            if h.phase == 0 && finished_current {
                h.phase = 1;
                let loop_name = if h.kind == "sit" { "sit_loop" } else { "notebook_read" };
                next_clip_to_play = Some((loop_name.to_string(), true));
            } else if h.phase == 1 && now >= h.until {
                h.phase = 2;
                let exit_name = if h.kind == "sit" { "stand_up" } else { "notebook_away" };
                next_clip_to_play = Some((exit_name.to_string(), false));
            } else if h.phase == 2 && finished_current {
                self.hold = None;
                let idle_name = self.desired_idle_clip().to_string();
                next_clip_to_play = Some((idle_name, true));
            }
        } else if finished_current {
            let idle_name = self.desired_idle_clip().to_string();
            next_clip_to_play = Some((idle_name, true));
        }

        if let Some((name, looping)) = next_clip_to_play {
            self.play_clip(&name, Some(looping));
        }

        // Sample bone rotations & hips translation with crossfade slerp
        let mut rotations: HashMap<String, Quat> = HashMap::new();
        let mut hips_translation: Option<Vec3> = None;

        if let Some(cur) = &self.current
            && let Some(cur_clip) = self.clips.get(&cur.name)
        {
            for bone in cur_clip.rotations.keys() {
                if let Some(q) = cur_clip.sample_bone_rot(bone, cur.elapsed) {
                    rotations.insert(bone.clone(), q);
                }
            }
            hips_translation = cur_clip.sample_hips_trans(cur.elapsed);

            let alpha = (self.fade_elapsed / CROSSFADE_SECONDS).clamp(0.0, 1.0);
            if alpha < 1.0
                && let Some(prev) = &self.previous
                && let Some(prev_clip) = self.clips.get(&prev.name)
            {
                for (bone, cur_q) in &mut rotations {
                    if let Some(prev_q) = prev_clip.sample_bone_rot(bone, prev.elapsed) {
                        *cur_q = prev_q.slerp(*cur_q, alpha).normalize();
                    }
                }
                if let (Some(ct), Some(pt)) =
                    (&mut hips_translation, prev_clip.sample_hips_trans(prev.elapsed))
                {
                    *ct = pt.lerp(*ct, alpha);
                }
            }
        }

        // Compute facial expressions (blink + lip-sync + gesture faces + emotion + sleep)
        let expressions = self.compute_expressions(now, dt, pose_signal, is_speaking, mouth_level);

        if now - self.last_pose_log_at >= 0.25 {
            self.last_pose_log_at = now;
            let clip = self
                .current
                .as_ref()
                .map(|c| c.name.clone())
                .unwrap_or_else(|| "none".to_string());
            let mut bones = serde_json::Map::new();
            for bone in ["hips", "spine", "chest", "head", "leftUpperArm", "rightUpperArm"] {
                if let Some(q) = rotations.get(bone) {
                    bones.insert(bone.to_string(), json!([q.x, q.y, q.z, q.w]));
                }
            }
            eventlog::emit(
                "body.pose.v1",
                "siro-os.vrma",
                json!({
                    "clip": clip,
                    "emotion": self.active_emotion,
                    "emotion_intensity": self.active_emotion_intensity,
                    "bones": bones,
                    "expressions": expressions,
                    "hz": 4,
                }),
            );
        }

        SampledPose {
            rotations,
            hips_translation,
            expressions,
        }
    }

    fn compute_expressions(
        &mut self,
        now: f32,
        dt: f32,
        pose_signal: &str,
        is_speaking: bool,
        mouth_level: f32,
    ) -> HashMap<String, f32> {
        let mut out: HashMap<String, f32> = HashMap::new();

        // 1. Natural blink (every 2.8 - 5.5s, 0.16s smooth cycle; closed only when truly sleeping & silent)
        let mut blink_w: f32 = if pose_signal == "sleep" && !is_speaking && mouth_level <= 0.03 {
            1.0
        } else {
            if now >= self.next_blink_at {
                self.blink_start = now;
                let jitter = ((now * 1.73).sin().abs()) * 2.7;
                self.next_blink_at = now + 2.8 + jitter;
            }
            if self.blink_start >= 0.0 {
                let b_t = now - self.blink_start;
                if b_t < 0.16 {
                    (std::f32::consts::PI * (b_t / 0.16)).sin()
                } else {
                    0.0
                }
            } else {
                0.0
            }
        };

        // 2. Smooth emotion blend
        for name in ["happy", "sad", "angry", "surprised", "relaxed"] {
            let target = if self.active_emotion == name {
                self.active_emotion_intensity
            } else {
                0.0
            };
            let cur = self.emotion_weights.entry(name.to_string()).or_insert(0.0);
            *cur += (target - *cur) * (dt * 4.0).min(1.0);
            if *cur > 0.01 {
                out.insert(name.to_string(), *cur);
            }
        }

        // 3. Touch reaction overlay (pat / poke)
        if let Some((expr, start, dur)) = &self.reaction {
            let rt = now - *start;
            if rt >= 0.0 && rt < *dur {
                let w = (std::f32::consts::PI * (rt / *dur)).sin().clamp(0.0, 1.0);
                let entry = out.entry(expr.clone()).or_insert(0.0);
                *entry = entry.max(w);
                if expr == "happy" {
                    blink_w = blink_w.max(w * 0.85);
                }
            } else {
                self.reaction = None;
            }
        }

        // 4. Gesture-linked faces (matching GESTURE_FACES in renderers/vrm/src/main.js)
        let mut gesture_aa = 0.0_f32;
        if let Some(cur) = &self.current {
            let t = cur.elapsed;
            match cur.name.as_str() {
                "yawn" => {
                    gesture_aa = window_weight(t, 0.5, 2.4, 0.7);
                    blink_w = blink_w.max(window_weight(t, 0.6, 2.3, 1.0));
                }
                "stretch" => {
                    blink_w = blink_w.max(window_weight(t, 0.9, 2.1, 0.85));
                    gesture_aa = window_weight(t, 1.0, 2.0, 0.2);
                }
                "sigh" => {
                    let w = window_weight(t, 0.2, 2.8, 0.6);
                    *out.entry("relaxed".to_string()).or_insert(0.0) = w;
                    blink_w = blink_w.max(window_weight(t, 1.2, 2.4, 0.6));
                }
                "clap" => {
                    *out.entry("happy".to_string()).or_insert(0.0) = window_weight(t, 0.0, 2.2, 0.8);
                }
                "hum" => {
                    *out.entry("happy".to_string()).or_insert(0.0) = window_weight(t, 0.4, 3.8, 0.45);
                    blink_w = blink_w.max(window_weight(t, 0.7, 3.6, 0.75));
                }
                "fix_hair" => {
                    *out.entry("happy".to_string()).or_insert(0.0) = window_weight(t, 0.3, 2.4, 0.25);
                }
                _ => {}
            }
        }

        if blink_w > 0.01 {
            out.insert("blink".to_string(), blink_w.clamp(0.0, 1.0));
        }

        // 5. Real audio-driven Lip-Sync (aa / ih / ou / ee / oh)
        let target_mouth = if mouth_level > 0.03 {
            mouth_level.clamp(0.0, 1.0)
        } else if is_speaking {
            // Subtle syllable cadence while streaming text before/during audio
            (0.22 + 0.22 * (now * 11.5).sin().abs()) * (0.5 + 0.5 * (now * 4.3).cos())
        } else {
            0.0
        };
        self.mouth_smooth += (target_mouth - self.mouth_smooth) * (dt * 18.0).min(1.0);
        let m = self.mouth_smooth.max(gesture_aa);
        if m > 0.02 {
            let phase = (now * 6.5).rem_euclid(5.0);
            let aa = (m * (0.55 + 0.45 * (phase * 1.2).sin().abs())).clamp(0.0, 0.9);
            let oh = (m * 0.35 * ((phase - 1.5).cos().max(0.0))).clamp(0.0, 0.6);
            let ih = (m * 0.28 * ((phase - 3.0).cos().max(0.0))).clamp(0.0, 0.5);
            out.insert("aa".to_string(), aa.max(gesture_aa));
            if oh > 0.02 {
                out.insert("oh".to_string(), oh);
            }
            if ih > 0.02 {
                out.insert("ih".to_string(), ih);
            }
        }

        out
    }
}

fn window_weight(t: f32, start: f32, end: f32, peak: f32) -> f32 {
    if t < start || t > end {
        return 0.0;
    }
    let fade = 0.25_f32.min((end - start) * 0.35);
    let in_w = ((t - start) / fade).clamp(0.0, 1.0);
    let out_w = ((end - t) / fade).clamp(0.0, 1.0);
    peak * in_w.min(out_w)
}

fn contains_any(text: &str, patterns: &[&str]) -> bool {
    let lower = text.to_ascii_lowercase();
    patterns.iter().any(|p| text.contains(p) || lower.contains(p))
}

fn starts_with_any(text: &str, patterns: &[&str]) -> bool {
    let lower = text.to_ascii_lowercase();
    patterns
        .iter()
        .any(|p| text.starts_with(p) || lower.starts_with(p))
}

fn parse_vrma_bone_map(path: &Path) -> HashMap<usize, String> {
    let mut node_to_bone = HashMap::new();
    let Ok(bytes) = std::fs::read(path) else {
        return node_to_bone;
    };
    if bytes.len() < 20 || &bytes[0..4] != b"glTF" {
        return node_to_bone;
    }
    let chunk_len = u32::from_le_bytes([bytes[12], bytes[13], bytes[14], bytes[15]]) as usize;
    if bytes.len() < 20 + chunk_len {
        return node_to_bone;
    }
    let Ok(root) = serde_json::from_slice::<serde_json::Value>(&bytes[20..20 + chunk_len]) else {
        return node_to_bone;
    };
    if let Some(hb) = root
        .pointer("/extensions/VRMC_vrm_animation/humanoid/humanBones")
        .and_then(|v| v.as_object())
    {
        for (bone_name, obj) in hb {
            if let Some(idx) = obj.get("node").and_then(|n| n.as_u64()) {
                node_to_bone.insert(idx as usize, bone_name.clone());
            }
        }
    }
    node_to_bone
}

fn load_vrma_clip(path: &Path, name: &str, looping: bool) -> Result<VrmaClip, String> {
    let node_to_bone = parse_vrma_bone_map(path);
    let (doc, buffers, _) = gltf::import(path).map_err(|e| format!("vrma import error: {e}"))?;
    let Some(anim) = doc.animations().next() else {
        return Err("no animation in vrma".to_string());
    };

    let mut rotations = HashMap::new();
    let mut hips_translation = None;
    let mut duration: f32 = 0.0;

    for channel in anim.channels() {
        let node_idx = channel.target().node().index();
        let Some(bone_name) = node_to_bone.get(&node_idx) else {
            continue;
        };
        let reader = channel.reader(|b| Some(&buffers[b.index()].0[..]));
        let Some(inputs) = reader.read_inputs() else {
            continue;
        };
        let times: Vec<f32> = inputs.collect();
        if let Some(&last_t) = times.last() {
            duration = duration.max(last_t);
        }
        let Some(outputs) = reader.read_outputs() else {
            continue;
        };
        match outputs {
            gltf::animation::util::ReadOutputs::Rotations(rots) => {
                let values: Vec<Quat> = rots
                    .into_f32()
                    .map(|q| Quat::from_xyzw(q[0], q[1], q[2], q[3]).normalize())
                    .collect();
                rotations.insert(bone_name.clone(), RotationTrack { times, values });
            }
            gltf::animation::util::ReadOutputs::Translations(trans) if bone_name == "hips" => {
                let values: Vec<Vec3> = trans.map(Vec3::from).collect();
                hips_translation = Some(TranslationTrack { times, values });
            }
            _ => {}
        }
    }

    Ok(VrmaClip {
        name: name.to_string(),
        duration,
        looping,
        rotations,
        hips_translation,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_real_vrma_pack_and_samples_crossfade_and_expressions() {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../models/vrm-renderer/motions");
        let mut ctrl = MotionController::load_dir(&dir);
        assert!(
            ctrl.clip_count() >= 30,
            "expected >= 30 .vrma clips, got {}",
            ctrl.clip_count()
        );

        let idle = ctrl.update(0.1, "idle", false, 0.0);
        assert!(idle.rotations.contains_key("hips"));
        assert!(idle.rotations.contains_key("head"));

        ctrl.trigger_for_speech_text("你好呀庫洛米", 0.2);
        let waving = ctrl.update(0.35, "attention", true, 0.75);
        assert!(waving.rotations.contains_key("rightUpperArm"));
        assert!(
            waving.expressions.get("aa").copied().unwrap_or(0.0) > 0.1,
            "expected lip-sync aa morph while speaking"
        );

        // Hand gestures must start while she talks and the idle clip is playing.
        let mut talker = MotionController::load_dir(&dir);
        for i in 0..60 {
            talker.update(i as f32 * 0.05, "idle", true, 0.5);
        }
        let playing = talker.current.as_ref().unwrap().name.clone();
        assert!(playing.starts_with("talk_"), "playing {playing}");

        let sleeping = ctrl.update(1.0, "sleep", false, 0.0);
        assert!((sleeping.expressions.get("blink").copied().unwrap_or(0.0) - 1.0).abs() < 1e-4);
    }
}
