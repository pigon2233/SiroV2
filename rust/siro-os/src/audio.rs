use std::collections::VecDeque;
use std::io::Read;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

struct EnvelopePlayback {
    started_at: Instant,
    fps: f32,
    samples: Vec<f32>,
}

/// Hands-free VAD parameters ported from `src/siro/services/presentation/static/pet.js`.
pub const VAD_RATE: u32 = 16_000;
const VAD_FRAME_MS: f32 = 30.0;
const VAD_FRAME_SAMPLES: usize = (VAD_RATE as usize * 30) / 1000; // 480 samples
const VAD_FRAME_BYTES: usize = VAD_FRAME_SAMPLES * 2; // s16le mono
const VAD_START_MS: f32 = 150.0;
const VAD_END_SILENCE_MS: f32 = 800.0;
const VAD_PREROLL_FRAMES: usize = 10; // 300ms
const VAD_TAIL_HOLD_MS: u64 = 1500;
const VAD_MIN_VOICED_MS: f32 = 350.0;
const VAD_MAX_MS: f32 = 29_000.0;
/// Ignore the first frames of a fresh capture: the codec emits a DC step while it settles.
const VAD_SETTLE_FRAMES: usize = 25; // 750ms
/// Noise floor = 10th percentile of the recent band-passed levels (about 5 s).
const VAD_FLOOR_WINDOW: usize = 167;
const VAD_FLOOR_MIN_HISTORY: usize = 10;
// Measured on the built-in mic: noise peaks at 1.35x this floor, speech syllables at 2-5x.
const VAD_START_RATIO: f32 = 2.0;
const VAD_END_RATIO: f32 = 1.5;
/// How fast the speech counter drains on a soft frame, so gaps between syllables do not reset it.
const VAD_LEAK_MS: f32 = 12.0;
const VAD_MIN_THRESHOLD: f32 = 0.0005;
/// Minimum normalized autocorrelation at a voice pitch for a loud frame to count as speech.
/// Measured on the built-in mic: room noise and clipping peak at 0.57, speech averages 0.84.
const VAD_MIN_VOICING: f32 = 0.65;
const VAD_PITCH_LAGS: std::ops::RangeInclusive<usize> = 40..=200; // 400 Hz down to 80 Hz
/// Share of full-scale samples that means the analog gain is wrong, not that someone is loud.
const CLIPPED_RATIO: f32 = 0.01;
const GAIN_REPAIR_INTERVAL: Duration = Duration::from_secs(10);
/// The laptop's built-in analog mic clips permanently at 100% (60 dB of analog gain); at 0.2 its
/// noise floor is about 0.002 and speech is clean. Override with `SIRO_MIC_VOLUME`.
const BUILTIN_MIC_VOLUME: &str = "0.2";

fn private_audio_dir() -> PathBuf {
    if let Ok(xdg) = std::env::var("XDG_RUNTIME_DIR")
        && !xdg.trim().is_empty()
    {
        let dir = PathBuf::from(xdg).join("siro-os-audio");
        if std::fs::create_dir_all(&dir).is_ok() {
            return dir;
        }
    }
    std::env::temp_dir()
}

/// Pick the capture source from `pw-dump` JSON: `(node id, node name)` of the built-in PCI mic.
fn builtin_mic_from_dump(dump: &serde_json::Value) -> Option<(u64, String)> {
    dump.as_array()?.iter().find_map(|obj| {
        let props = obj.pointer("/info/props")?;
        if props.get("media.class")?.as_str()? != "Audio/Source" {
            return None;
        }
        let name = props.get("node.name")?.as_str()?;
        name.starts_with("alsa_input.pci-")
            .then(|| Some((obj.get("id")?.as_u64()?, name.to_string())))?
    })
}

/// Prefer the laptop's built-in mic over USB webcam mics unless `SIRO_MIC_SOURCE` overrides it,
/// and put it at a usable gain. Uses `pw-dump`/`wpctl` because `pactl` is not installed.
/// `None` means "let PipeWire use its default source".
pub fn prepare_mic_target() -> Option<String> {
    if let Ok(explicit) = std::env::var("SIRO_MIC_SOURCE") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    let out = Command::new("pw-dump")
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    let dump = serde_json::from_slice(&out.stdout).ok()?;
    let (id, name) = builtin_mic_from_dump(&dump)?;
    let volume = std::env::var("SIRO_MIC_VOLUME")
        .ok()
        .filter(|v| v.trim().parse::<f32>().is_ok())
        .unwrap_or_else(|| BUILTIN_MIC_VOLUME.to_string());
    let id = id.to_string();
    for args in [["set-mute", &id, "0"], ["set-volume", &id, volume.trim()]] {
        let _ = Command::new("wpctl")
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    Some(name)
}

/// Second-order IIR section (RBJ cookbook, Q = 0.707).
struct Biquad {
    b: [f32; 3],
    a: [f32; 2],
    z: [f32; 2],
}

impl Biquad {
    fn new(cutoff_hz: f32, high_pass: bool) -> Self {
        let w = 2.0 * std::f32::consts::PI * cutoff_hz / VAD_RATE as f32;
        let (cos, alpha) = (w.cos(), w.sin() * std::f32::consts::FRAC_1_SQRT_2);
        let a0 = 1.0 + alpha;
        let (edge, mid) = if high_pass {
            ((1.0 + cos) / 2.0, -(1.0 + cos))
        } else {
            ((1.0 - cos) / 2.0, 1.0 - cos)
        };
        Self {
            b: [edge / a0, mid / a0, edge / a0],
            a: [-2.0 * cos / a0, (1.0 - alpha) / a0],
            z: [0.0; 2],
        }
    }

    fn step(&mut self, x: f32) -> f32 {
        let y = self.b[0] * x + self.z[0];
        self.z[0] = self.b[1] * x - self.a[0] * y + self.z[1];
        self.z[1] = self.b[2] * x - self.a[1] * y;
        y
    }
}

/// Splits a stream of 30 ms PCM frames into utterances. Levels are measured in the 300-3400 Hz
/// voice band so DC offset, hum and fan rumble neither trigger nor mask speech.
struct UtteranceDetector {
    high_pass: Biquad,
    low_pass: Biquad,
    settle: usize,
    /// Band-passed samples of the previous and the current frame, for pitch detection.
    band: Vec<f32>,
    clipped: f32,
    levels: VecDeque<f32>,
    preroll: VecDeque<Vec<u8>>,
    captured: Vec<u8>,
    speaking: bool,
    loud_ms: f32,
    quiet_ms: f32,
    spoken_ms: f32,
    mic_hot: bool,
}

impl UtteranceDetector {
    fn new() -> Self {
        Self {
            high_pass: Biquad::new(300.0, true),
            low_pass: Biquad::new(3400.0, false),
            settle: VAD_SETTLE_FRAMES,
            band: vec![0.0; VAD_FRAME_SAMPLES * 2],
            clipped: 0.0,
            levels: VecDeque::with_capacity(VAD_FLOOR_WINDOW + 1),
            preroll: VecDeque::with_capacity(VAD_PREROLL_FRAMES + 1),
            captured: Vec::new(),
            speaking: false,
            loud_ms: 0.0,
            quiet_ms: 0.0,
            spoken_ms: 0.0,
            mic_hot: false,
        }
    }

    /// Drop any partial utterance (SIRO is talking or busy) but keep the learned noise floor.
    fn reset(&mut self) {
        self.preroll.clear();
        self.captured.clear();
        self.clipped = 0.0;
        self.speaking = false;
        self.loud_ms = 0.0;
        self.quiet_ms = 0.0;
        self.spoken_ms = 0.0;
        self.mic_hot = false;
    }

    fn voice_level(&mut self, frame: &[u8]) -> f32 {
        let count = frame.len() / 2;
        let mut sum = 0.0_f32;
        let mut full_scale = 0usize;
        self.band.drain(..count.min(self.band.len()));
        for c in frame.chunks_exact(2) {
            let x = f32::from(i16::from_le_bytes([c[0], c[1]])) / 32768.0;
            full_scale += usize::from(x.abs() >= 0.98);
            let y = self.low_pass.step(self.high_pass.step(x));
            sum += y * y;
            self.band.push(y);
        }
        let count = count.max(1) as f32;
        self.clipped = self.clipped * 0.97 + full_scale as f32 / count * 0.03;
        (sum / count).sqrt()
    }

    /// Voices repeat at their pitch; hiss, clicks, fans and clipping do not.
    fn is_voiced(&self) -> bool {
        VAD_PITCH_LAGS.into_iter().any(|lag| {
            let (a, b) = (&self.band[..self.band.len() - lag], &self.band[lag..]);
            let (mut ab, mut aa, mut bb) = (0.0_f32, 0.0_f32, 0.0_f32);
            for (x, y) in a.iter().zip(b) {
                ab += x * y;
                aa += x * x;
                bb += y * y;
            }
            ab > VAD_MIN_VOICING * (aa * bb).sqrt() + 1e-12
        })
    }

    /// The analog gain is too high (another login session shares and resets the same mixer).
    fn is_clipping(&self) -> bool {
        self.settle == 0 && self.clipped > CLIPPED_RATIO
    }

    fn floor(&self) -> f32 {
        let mut sorted: Vec<f32> = self.levels.iter().copied().collect();
        sorted.sort_by(f32::total_cmp);
        sorted.get(sorted.len() / 10).copied().unwrap_or(0.0)
    }

    /// Feed one frame; returns the utterance's PCM once it has ended.
    fn push(&mut self, frame: &[u8]) -> Option<Vec<u8>> {
        let level = self.voice_level(frame);
        if self.settle > 0 {
            self.settle -= 1;
            return None;
        }
        // The window keeps sliding while speaking, so a fan spinning up cannot hold the
        // detector open: within seconds it becomes the new floor.
        self.levels.push_back(level);
        if self.levels.len() > VAD_FLOOR_WINDOW {
            self.levels.pop_front();
        }
        let floor = self.floor();
        let start = (floor * VAD_START_RATIO).max(VAD_MIN_THRESHOLD);
        let end = (floor * VAD_END_RATIO).max(VAD_MIN_THRESHOLD * 0.65);
        self.mic_hot = level > start && self.is_voiced();

        if !self.speaking {
            self.preroll.push_back(frame.to_vec());
            if self.preroll.len() > VAD_PREROLL_FRAMES {
                self.preroll.pop_front();
            }
            if self.levels.len() < VAD_FLOOR_MIN_HISTORY {
                return None;
            }
            self.loud_ms = if self.mic_hot {
                self.loud_ms + VAD_FRAME_MS
            } else {
                (self.loud_ms - VAD_LEAK_MS).max(0.0)
            };
            if self.loud_ms >= VAD_START_MS {
                self.speaking = true;
                self.quiet_ms = 0.0;
                self.spoken_ms = self.loud_ms;
                self.captured = self.preroll.drain(..).flatten().collect();
            }
            return None;
        }

        self.captured.extend_from_slice(frame);
        self.spoken_ms += VAD_FRAME_MS;
        if level > end {
            self.quiet_ms = 0.0;
        } else {
            self.quiet_ms += VAD_FRAME_MS;
        }
        if self.quiet_ms < VAD_END_SILENCE_MS && self.spoken_ms < VAD_MAX_MS {
            return None;
        }
        let valid = self.spoken_ms - self.quiet_ms >= VAD_MIN_VOICED_MS;
        let pcm = std::mem::take(&mut self.captured);
        self.reset();
        valid.then_some(pcm)
    }
}

/// Native PipeWire audio controller:
/// - TTS playback via `pw-play` (private XDG_RUNTIME_DIR temp file, deleted after play) + RMS lip-sync
/// - Manual Push-to-Talk via `pw-record`
/// - Hands-free Auto VAD STT streaming PCM from `pw-record` with 1500ms post-TTS echo suppression
#[derive(Clone, Default)]
pub struct NativeAudio {
    recorder: Arc<Mutex<Option<(Child, PathBuf)>>>,
    player: Arc<Mutex<Option<(Child, PathBuf)>>>,
    envelope: Arc<Mutex<Option<EnvelopePlayback>>>,
    /// Bumped by every start/stop; a listener thread lives only while its number is current.
    auto_generation: Arc<AtomicU64>,
    vad_speaking: Arc<AtomicBool>,
    mic_hot: Arc<AtomicBool>,
}

impl NativeAudio {
    pub fn play_bytes(&self, bytes: &[u8]) {
        if bytes.is_empty() {
            return;
        }
        self.stop_playback();
        let ext = if bytes.starts_with(b"RIFF") { "wav" } else { "mp3" };
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let path = private_audio_dir().join(format!("tts-{}-{stamp}.{ext}", std::process::id()));
        if std::fs::write(&path, bytes).is_err() {
            return;
        }

        let env_samples = extract_wav_envelope(bytes, 30);
        if let Ok(child) = Command::new("pw-play")
            .arg(&path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            *self.player.lock().unwrap() = Some((child, path));
            if !env_samples.is_empty() {
                *self.envelope.lock().unwrap() = Some(EnvelopePlayback {
                    started_at: Instant::now(),
                    fps: 30.0,
                    samples: env_samples,
                });
            }
        } else {
            let _ = std::fs::remove_file(&path);
        }
    }

    pub fn is_playing(&self) -> bool {
        let mut guard = self.player.lock().unwrap();
        let Some((child, path)) = guard.as_mut() else {
            return false;
        };
        match child.try_wait() {
            Ok(Some(_)) | Err(_) => {
                let cleanup = path.clone();
                *guard = None;
                let _ = std::fs::remove_file(cleanup);
                false
            }
            Ok(None) => true,
        }
    }

    pub fn current_mouth_level(&self) -> f32 {
        let mut guard = self.envelope.lock().unwrap();
        let Some(pb) = guard.as_ref() else {
            return 0.0;
        };
        let idx = (pb.started_at.elapsed().as_secs_f32() * pb.fps) as usize;
        if idx >= pb.samples.len() {
            *guard = None;
            return 0.0;
        }
        pb.samples[idx]
    }

    pub fn stop_playback(&self) {
        if let Some((mut child, path)) = self.player.lock().unwrap().take() {
            let _ = child.kill();
            let _ = child.wait();
            let _ = std::fs::remove_file(path);
        }
        *self.envelope.lock().unwrap() = None;
    }

    pub fn start_recording(&self) -> Result<(), String> {
        let mut guard = self.recorder.lock().unwrap();
        if guard.is_some() {
            return Ok(());
        }
        let path = private_audio_dir().join(format!("mic-{}.wav", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let mut cmd = Command::new("pw-record");
        if let Some(target) = prepare_mic_target() {
            cmd.arg("--target").arg(target);
        }
        let child = cmd
            .args(["--format=s16", "--rate=16000", "--channels=1"])
            .arg(&path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("pw-record failed: {e}"))?;
        *guard = Some((child, path));
        Ok(())
    }

    pub fn stop_recording(&self) -> Result<Vec<u8>, String> {
        let item = self.recorder.lock().unwrap().take();
        let Some((mut child, path)) = item else {
            return Ok(Vec::new());
        };
        let _ = Command::new("kill")
            .args(["-INT", &child.id().to_string()])
            .status();
        let _ = child.wait();
        let bytes = std::fs::read(&path).map_err(|e| format!("read recorded wav failed: {e}"))?;
        let _ = std::fs::remove_file(&path);
        Ok(bytes)
    }

    pub fn is_recording(&self) -> bool {
        self.recorder.lock().unwrap().is_some()
    }

    /// Starts background hands-free VAD listener streaming raw s16le PCM from `pw-record`.
    /// Calls `on_utterance(wav_bytes)` whenever a complete utterance is detected.
    pub fn start_auto_vad<F, B>(&self, is_busy: B, on_utterance: F)
    where
        F: Fn(Vec<u8>) + Send + 'static,
        B: Fn() -> bool + Send + 'static,
    {
        let mine = self.auto_generation.fetch_add(1, Ordering::SeqCst) + 1;
        let generation = Arc::clone(&self.auto_generation);
        let vad_speaking_flag = Arc::clone(&self.vad_speaking);
        let mic_hot_flag = Arc::clone(&self.mic_hot);
        let audio = self.clone();

        std::thread::spawn(move || {
            let current = || generation.load(Ordering::SeqCst) == mine;
            while current() {
                let mut cmd = Command::new("pw-record");
                if let Some(target) = prepare_mic_target() {
                    cmd.arg("--target").arg(target);
                }
                let mut child = match cmd
                    .args([
                        "--raw",
                        "--format=s16",
                        "--rate=16000",
                        "--channels=1",
                        "-",
                    ])
                    .stdin(Stdio::null())
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .spawn()
                {
                    Ok(c) => c,
                    Err(_) => {
                        std::thread::sleep(Duration::from_secs(1));
                        continue;
                    }
                };

                let Some(mut stdout) = child.stdout.take() else {
                    let _ = child.kill();
                    let _ = child.wait();
                    std::thread::sleep(Duration::from_secs(1));
                    continue;
                };

                let mut frame = vec![0u8; VAD_FRAME_BYTES];
                let mut detector = UtteranceDetector::new();
                let mut hold_until = Instant::now();
                let mut gain_repaired_at = Instant::now();

                while current() {
                    if stdout.read_exact(&mut frame).is_err() {
                        break;
                    }
                    let busy = audio.is_playing() || audio.is_recording() || is_busy();
                    if busy {
                        hold_until = Instant::now() + Duration::from_millis(VAD_TAIL_HOLD_MS);
                    }
                    let finished = if busy || Instant::now() < hold_until {
                        detector.reset();
                        None
                    } else {
                        detector.push(&frame)
                    };
                    if !current() {
                        break;
                    }
                    if detector.is_clipping() && gain_repaired_at.elapsed() > GAIN_REPAIR_INTERVAL {
                        gain_repaired_at = Instant::now();
                        prepare_mic_target();
                        detector = UtteranceDetector::new();
                        vad_speaking_flag.store(false, Ordering::Relaxed);
                        mic_hot_flag.store(false, Ordering::Relaxed);
                        continue;
                    }
                    vad_speaking_flag.store(detector.speaking, Ordering::Relaxed);
                    mic_hot_flag.store(detector.mic_hot, Ordering::Relaxed);
                    if let Some(pcm) = finished {
                        on_utterance(wrap_pcm_as_wav(&normalize_pcm_s16le(&pcm), VAD_RATE, 1));
                    }
                }

                let _ = child.kill();
                let _ = child.wait();
                if current() {
                    vad_speaking_flag.store(false, Ordering::Relaxed);
                    mic_hot_flag.store(false, Ordering::Relaxed);
                    std::thread::sleep(Duration::from_secs(1));
                }
            }
        });
    }

    pub fn stop_auto_vad(&self) {
        self.auto_generation.fetch_add(1, Ordering::SeqCst);
        self.vad_speaking.store(false, Ordering::Relaxed);
        self.mic_hot.store(false, Ordering::Relaxed);
    }

    pub fn is_vad_speaking(&self) -> bool {
        self.vad_speaking.load(Ordering::Relaxed)
    }

    /// True while the mic currently hears something above the room's noise floor.
    pub fn is_mic_hot(&self) -> bool {
        self.mic_hot.load(Ordering::Relaxed)
    }
}

/// Apply gentle peak normalization (up to 12x gain) to quiet s16le PCM captures so Whisper
/// transcribes quiet USB webcam microphones cleanly without clipping.
pub fn normalize_pcm_s16le(pcm: &[u8]) -> Vec<u8> {
    if pcm.len() < 2 {
        return pcm.to_vec();
    }
    let mut peak: i32 = 0;
    for chunk in pcm.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as i32;
        peak = peak.max(s.abs());
    }
    // Skip if virtually silent or already loud (>= 30% full scale)
    if peak < 60 || peak >= 9800 {
        return pcm.to_vec();
    }
    let gain = (23_000.0 / peak as f32).min(12.0);
    let mut out = Vec::with_capacity(pcm.len());
    for chunk in pcm.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as f32;
        let scaled = (s * gain).clamp(-32767.0, 32767.0) as i16;
        out.extend_from_slice(&scaled.to_le_bytes());
    }
    out
}

#[cfg(test)]
fn pcm_rms(bytes: &[u8]) -> f32 {
    if bytes.len() < 2 {
        return 0.0;
    }
    let mut sum_sq = 0.0_f64;
    let mut count = 0usize;
    for chunk in bytes.chunks_exact(2) {
        let s = i16::from_le_bytes([chunk[0], chunk[1]]) as f64 / 32768.0;
        sum_sq += s * s;
        count += 1;
    }
    if count == 0 {
        0.0
    } else {
        (sum_sq / count as f64).sqrt() as f32
    }
}

pub fn wrap_pcm_as_wav(pcm: &[u8], sample_rate: u32, channels: u16) -> Vec<u8> {
    let data_len = pcm.len() as u32;
    let byte_rate = sample_rate * u32::from(channels) * 2;
    let block_align = channels * 2;
    let mut wav = Vec::with_capacity(44 + pcm.len());
    wav.extend_from_slice(b"RIFF");
    wav.extend_from_slice(&(36 + data_len).to_le_bytes());
    wav.extend_from_slice(b"WAVEfmt ");
    wav.extend_from_slice(&16u32.to_le_bytes());
    wav.extend_from_slice(&1u16.to_le_bytes()); // PCM
    wav.extend_from_slice(&channels.to_le_bytes());
    wav.extend_from_slice(&sample_rate.to_le_bytes());
    wav.extend_from_slice(&byte_rate.to_le_bytes());
    wav.extend_from_slice(&block_align.to_le_bytes());
    wav.extend_from_slice(&16u16.to_le_bytes()); // 16-bit
    wav.extend_from_slice(b"data");
    wav.extend_from_slice(&data_len.to_le_bytes());
    wav.extend_from_slice(pcm);
    wav
}

fn extract_wav_envelope(bytes: &[u8], fps: usize) -> Vec<f32> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Vec::new();
    }
    let mut pos = 12usize;
    let mut channels: u16 = 1;
    let mut sample_rate: u32 = 24000;
    let mut bits_per_sample: u16 = 16;
    let mut pcm_data: &[u8] = &[];

    while pos + 8 <= bytes.len() {
        let chunk_id = &bytes[pos..pos + 4];
        let chunk_size = u32::from_le_bytes([
            bytes[pos + 4],
            bytes[pos + 5],
            bytes[pos + 6],
            bytes[pos + 7],
        ]) as usize;
        let data_start = pos + 8;
        let data_end = (data_start + chunk_size).min(bytes.len());
        if chunk_id == b"fmt " && data_end - data_start >= 16 {
            channels = u16::from_le_bytes([bytes[data_start + 2], bytes[data_start + 3]]);
            sample_rate = u32::from_le_bytes([
                bytes[data_start + 4],
                bytes[data_start + 5],
                bytes[data_start + 6],
                bytes[data_start + 7],
            ]);
            bits_per_sample = u16::from_le_bytes([bytes[data_start + 14], bytes[data_start + 15]]);
        } else if chunk_id == b"data" {
            pcm_data = &bytes[data_start..data_end];
            break;
        }
        pos = data_start + chunk_size + (chunk_size & 1);
    }

    if bits_per_sample != 16 || sample_rate == 0 || channels == 0 || pcm_data.is_empty() {
        return Vec::new();
    }
    let frames_per_bin = ((sample_rate as usize) / fps.max(1)).max(1);
    let bytes_per_frame = (channels as usize) * 2;
    let total_frames = pcm_data.len() / bytes_per_frame;
    let mut out = Vec::with_capacity(total_frames / frames_per_bin + 1);

    let mut f = 0usize;
    while f < total_frames {
        let end = (f + frames_per_bin).min(total_frames);
        let mut sum_sq = 0.0_f64;
        let mut count = 0usize;
        for frame in f..end {
            let off = frame * bytes_per_frame;
            if off + 2 <= pcm_data.len() {
                let s = i16::from_le_bytes([pcm_data[off], pcm_data[off + 1]]) as f64 / 32768.0;
                sum_sq += s * s;
                count += 1;
            }
        }
        let rms = if count > 0 {
            (sum_sq / count as f64).sqrt() as f32
        } else {
            0.0
        };
        out.push((rms * 4.2).clamp(0.0, 1.0));
        f = end;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrap_pcm_as_wav_produces_valid_riff_header_and_rms() {
        let mut pcm = Vec::new();
        for _ in 0..480 {
            pcm.extend_from_slice(&16384i16.to_le_bytes());
        }
        let rms = pcm_rms(&pcm);
        assert!((rms - 0.5).abs() < 0.01);

        let wav = wrap_pcm_as_wav(&pcm, 16_000, 1);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(wav.len(), 44 + pcm.len());
    }

    #[test]
    fn normalize_pcm_boosts_quiet_webcam_audio_without_clipping() {
        let mut quiet = Vec::new();
        for _ in 0..480 {
            quiet.extend_from_slice(&500i16.to_le_bytes()); // ~0.015 amplitude
        }
        let boosted = normalize_pcm_s16le(&quiet);
        let rms_before = pcm_rms(&quiet);
        let rms_after = pcm_rms(&boosted);
        assert!(rms_after > rms_before * 8.0);
        assert!(rms_after <= 0.8);
    }

    /// 30 ms frame: deterministic noise of amplitude `noise` plus a 700 Hz "voice" and DC.
    fn frame(index: usize, noise: f32, voice: f32, dc: f32) -> Vec<u8> {
        let mut seed = index as u32 * 7919 + 1;
        (0..VAD_FRAME_SAMPLES)
            .flat_map(|i| {
                seed = seed.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                let n = (seed >> 16) as f32 / 32768.0 - 1.0;
                let t = (index * VAD_FRAME_SAMPLES + i) as f32 / VAD_RATE as f32;
                let v = (t * 700.0 * std::f32::consts::TAU).sin();
                let x = (n * noise + v * voice + dc).clamp(-1.0, 1.0);
                ((x * 32767.0) as i16).to_le_bytes()
            })
            .collect()
    }

    fn run(d: &mut UtteranceDetector, range: std::ops::Range<usize>, n: f32, v: f32, dc: f32) -> usize {
        range.filter(|&i| d.push(&frame(i, n, v, dc)).is_some()).count()
    }

    #[test]
    fn detector_captures_speech_at_both_loud_and_very_quiet_mic_levels() {
        for scale in [1.0, 0.1] {
            let mut d = UtteranceDetector::new();
            assert_eq!(run(&mut d, 0..100, 0.004 * scale, 0.0, 0.0), 0);
            assert!(!d.speaking);
            assert_eq!(run(&mut d, 100..140, 0.004 * scale, 0.02 * scale, 0.0), 0);
            assert!(d.speaking);
            assert_eq!(run(&mut d, 140..180, 0.004 * scale, 0.0, 0.0), 1);
            assert!(!d.speaking);
        }
    }

    #[test]
    fn detector_ignores_dc_offset_and_recovers_from_a_noise_step() {
        let mut d = UtteranceDetector::new();
        run(&mut d, 0..100, 0.004, 0.0, 0.0);
        run(&mut d, 100..200, 0.004, 0.0, 0.3);
        assert!(!d.speaking);
        // Fan spins up to 5x: must settle in seconds instead of staying open until VAD_MAX_MS.
        run(&mut d, 200..500, 0.02, 0.0, 0.3);
        assert!(!d.speaking);
        assert!(!d.mic_hot);
    }

    #[test]
    fn detector_ignores_loud_unvoiced_noise_and_reports_clipping() {
        let mut d = UtteranceDetector::new();
        run(&mut d, 0..100, 0.004, 0.0, 0.0);
        for burst in 0..5 {
            let at = 100 + burst * 60;
            assert_eq!(run(&mut d, at..at + 20, 0.05, 0.0, 0.0), 0);
            assert!(!d.speaking);
            assert_eq!(run(&mut d, at + 20..at + 60, 0.004, 0.0, 0.0), 0);
        }
        assert!(!d.is_clipping());
        run(&mut d, 400..450, 0.5, 0.0, 0.9);
        assert!(d.is_clipping());
    }

    #[test]
    fn builtin_mic_is_picked_over_usb_and_monitors() {
        let node = |id: u64, class: &str, name: &str| {
            serde_json::json!({"id": id, "info": {"props": {"media.class": class, "node.name": name}}})
        };
        let usb = node(48, "Audio/Source", "alsa_input.usb-w300.analog-stereo");
        let dump = serde_json::json!([
            {"id": 1, "info": null},
            node(5, "Audio/Sink", "alsa_output.pci-0000.analog-stereo"),
            usb,
            node(67, "Audio/Source", "alsa_input.pci-0000.analog-stereo"),
        ]);
        assert_eq!(
            builtin_mic_from_dump(&dump),
            Some((67, "alsa_input.pci-0000.analog-stereo".to_string()))
        );
        assert_eq!(builtin_mic_from_dump(&serde_json::json!([usb])), None);
    }

    /// Replays a real recording: `SIRO_VAD_WAV=clip.wav cargo test -- --ignored --nocapture replay`
    #[test]
    #[ignore = "needs a local 16 kHz mono recording"]
    fn replay_recording() {
        let wav = std::fs::read(std::env::var("SIRO_VAD_WAV").unwrap()).unwrap();
        let mut d = UtteranceDetector::new();
        for (i, f) in wav[44..].chunks_exact(VAD_FRAME_BYTES).enumerate() {
            let before = d.speaking;
            let done = d.push(f);
            if d.speaking != before {
                println!("{:.2}s speaking={} pcm={:?}", i as f32 * 0.03, d.speaking, done.map(|p| p.len() / 32));
            }
        }
    }
}
