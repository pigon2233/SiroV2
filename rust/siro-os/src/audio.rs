use std::collections::VecDeque;
use std::io::Read;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::oneshot;

mod duplex;
#[cfg(test)]
mod virtual_room;
pub use duplex::Mode;
use duplex::{EchoPair, EchoReference};
pub enum Capture {
    Onset {
        overlap: bool,
        clip: Option<Arc<PausedClip>>,
    },
    Discard,
    Preview(Vec<u8>),
    Final(Vec<u8>),
}

#[derive(Default)]
struct Playback {
    active: Option<(Child, PathBuf)>,
    pending: Option<oneshot::Sender<()>>,
    paused: Option<Instant>,
    sink: Option<String>,
}

impl Playback {
    fn stop(&mut self) {
        self.pending.take();
        self.paused = None;
        if let Some((mut child, path)) = self.active.take() {
            let _ = child.kill();
            let _ = child.wait();
            let _ = std::fs::remove_file(path);
        }
    }

    fn signal(&mut self, signal: &str) -> bool {
        self.active.as_mut().is_some_and(|(child, _)| {
            matches!(child.try_wait(), Ok(None))
                && Command::new("kill")
                    .args([signal, &child.id().to_string()])
                    .status()
                    .is_ok_and(|status| status.success())
        })
    }
}

/// Only an affirmative backchannel may resume the same paused player. Dropping
/// a transcript (timeout, mute, full queue, new turn) must discard that clip.
pub struct PausedClip {
    owner: NativeAudio,
    since: Instant,
}

impl PausedClip {
    pub fn acknowledge(&self) {
        let mut player = self.owner.player.lock().unwrap();
        if player.paused == Some(self.since) && player.signal("-CONT") {
            player.paused = None;
            if let Some(env) = self.owner.envelope.lock().unwrap().as_mut() {
                env.started_at += self.since.elapsed();
            }
        }
    }
}

impl Drop for PausedClip {
    fn drop(&mut self) {
        let mut player = self.owner.player.lock().unwrap();
        if player.paused == Some(self.since) {
            player.stop();
            *self.owner.envelope.lock().unwrap() = None;
        }
    }
}

struct EnvelopePlayback {
    started_at: Instant,
    fps: f32,
    samples: Vec<f32>,
    reference: Option<Arc<EchoReference>>,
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
    preroll: VecDeque<u8>,
    captured: Vec<u8>,
    speaking: bool,
    loud_ms: f32,
    quiet_ms: f32,
    spoken_ms: f32,
    mic_hot: bool,
    min_voiced_ms: f32,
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
            preroll: VecDeque::with_capacity(VAD_PREROLL_FRAMES * VAD_FRAME_BYTES),
            captured: Vec::new(),
            speaking: false,
            loud_ms: 0.0,
            quiet_ms: 0.0,
            spoken_ms: 0.0,
            mic_hot: false,
            min_voiced_ms: VAD_MIN_VOICED_MS,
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
        let n = self.levels.len();
        if n == 0 {
            return 0.0;
        }
        // Only the tenth percentile is needed. Keep the sliding window in time order.
        let mut scratch = [0.0; VAD_FLOOR_WINDOW];
        let (a, b) = self.levels.as_slices();
        scratch[..a.len()].copy_from_slice(a);
        scratch[a.len()..n].copy_from_slice(b);
        *scratch[..n]
            .select_nth_unstable_by(n / 10, f32::total_cmp)
            .1
    }

    fn push_preroll(&mut self, frame: &[u8]) {
        debug_assert_eq!(frame.len(), VAD_FRAME_BYTES);
        if self.preroll.len() == VAD_PREROLL_FRAMES * VAD_FRAME_BYTES {
            self.preroll.drain(..VAD_FRAME_BYTES);
        }
        self.preroll.extend(frame);
    }

    /// A confirmed playback frame isn't room silence. Don't learn it as the
    /// noise floor or let filter ringing bridge unrelated bursts of residual echo.
    fn suppress_echo(&mut self) {
        debug_assert!(!self.speaking);
        self.loud_ms = 0.0;
        self.mic_hot = false;
        self.high_pass.z.fill(0.0);
        self.low_pass.z.fill(0.0);
        self.band.fill(0.0);
        self.clipped *= 0.97;
        if self.settle > 0 {
            self.settle -= 1;
        } else {
            self.push_preroll(&[0; VAD_FRAME_BYTES]);
        }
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
            self.push_preroll(frame);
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
                self.captured.extend(self.preroll.drain(..));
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
        let valid = self.spoken_ms - self.quiet_ms >= self.min_voiced_ms;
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
    player: Arc<Mutex<Playback>>,
    envelope: Arc<Mutex<Option<EnvelopePlayback>>>,
    /// Bumped by every start/stop; a listener thread lives only while its number is current.
    auto_generation: Arc<AtomicU64>,
    vad_speaking: Arc<AtomicBool>,
    mic_hot: Arc<AtomicBool>,
}

impl NativeAudio {
    /// Dropping the sender aborts a pending HTTP render. The second check and
    /// player installation share the stop lock, including the process spawn.
    pub fn reserve_speech(&self) -> oneshot::Receiver<()> {
        let mut player = self.player.lock().unwrap();
        player.stop();
        *self.envelope.lock().unwrap() = None;
        let (tx, rx) = oneshot::channel();
        player.pending = Some(tx);
        rx
    }

    pub fn play_bytes(&self, bytes: &[u8], pending: &mut oneshot::Receiver<()>) {
        if bytes.is_empty() {
            return;
        }
        let ext = if bytes.starts_with(b"RIFF") {
            "wav"
        } else {
            "mp3"
        };
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let path = private_audio_dir().join(format!("tts-{}-{stamp}.{ext}", std::process::id()));
        if std::fs::write(&path, bytes).is_err() {
            return;
        }

        let (env_samples, reference) = extract_wav_envelope(bytes, 30, self.aec_ready());
        let mut player = self.player.lock().unwrap();
        if !matches!(pending.try_recv(), Err(oneshot::error::TryRecvError::Empty)) {
            let _ = std::fs::remove_file(path);
            return;
        }
        player.pending.take();
        let mut cmd = if Mode::configured() == Mode::Off {
            Command::new("pw-play")
        } else {
            let mut cmd = Command::new("setpriv");
            cmd.args(["--pdeathsig", "KILL", "--", "pw-play", "--latency=20ms"]);
            cmd
        };
        if let Some(sink) = &player.sink {
            cmd.args(["--target", sink, "-P", "{ node.dont-fallback = true }"]);
        }
        if let Ok(child) = cmd
            .arg(&path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            player.active = Some((child, path));
            if !env_samples.is_empty() {
                *self.envelope.lock().unwrap() = Some(EnvelopePlayback {
                    started_at: Instant::now(),
                    fps: 30.0,
                    samples: env_samples,
                    reference: reference.map(Arc::new),
                });
            }
        } else {
            let _ = std::fs::remove_file(&path);
        }
    }

    pub fn is_playing(&self) -> bool {
        let mut guard = self.player.lock().unwrap();
        if guard.paused.is_some() {
            return false;
        }
        let Some((child, path)) = guard.active.as_mut() else {
            return false;
        };
        match child.try_wait() {
            Ok(Some(_)) | Err(_) => {
                let cleanup = path.clone();
                guard.active = None;
                *self.envelope.lock().unwrap() = None;
                let _ = std::fs::remove_file(cleanup);
                false
            }
            Ok(None) => true,
        }
    }

    fn residual_echo(&self, frame: &[u8], candidate: bool) -> bool {
        let reference = self.envelope.lock().unwrap().as_ref().and_then(|env| {
            Some((
                env.started_at.elapsed(),
                Arc::clone(env.reference.as_ref()?),
            ))
        });
        reference.is_some_and(|(elapsed, wave)| wave.matches(elapsed, frame, candidate))
    }

    pub fn current_mouth_level(&self) -> f32 {
        if self.player.lock().unwrap().paused.is_some() {
            return 0.0;
        }
        let guard = self.envelope.lock().unwrap();
        let Some(pb) = guard.as_ref() else {
            return 0.0;
        };
        let idx = (pb.started_at.elapsed().as_secs_f32() * pb.fps) as usize;
        // The output device may still be draining its buffer after the last
        // animation frame. Only the playback owner releases the echo reference.
        pb.samples.get(idx).copied().unwrap_or(0.0)
    }

    pub fn stop_playback(&self) {
        let mut player = self.player.lock().unwrap();
        player.stop();
        *self.envelope.lock().unwrap() = None;
    }

    fn interrupt(&self) -> Option<Arc<PausedClip>> {
        let mut player = self.player.lock().unwrap();
        player.pending.take();
        if player.paused.is_none() && player.signal("-STOP") {
            let since = Instant::now();
            player.paused = Some(since);
            return Some(Arc::new(PausedClip {
                owner: self.clone(),
                since,
            }));
        }
        player.stop();
        *self.envelope.lock().unwrap() = None;
        None
    }

    pub fn aec_ready(&self) -> bool {
        self.player.lock().unwrap().sink.is_some()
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
    /// `None` means capture is forbidden; `Some(true)` means a turn is running.
    /// Notify at speech onset before waiting for the utterance endpoint.
    pub fn start_auto_vad<F, B>(&self, mode: Mode, permitted: B, mut notify: F)
    where
        F: FnMut(Capture) + Send + 'static,
        B: Fn() -> Option<bool> + Send + 'static,
    {
        use std::os::fd::OwnedFd;
        use std::os::unix::net::UnixStream;
        let mine = self.auto_generation.fetch_add(1, Ordering::SeqCst) + 1;
        let generation = Arc::clone(&self.auto_generation);
        let vad_speaking_flag = Arc::clone(&self.vad_speaking);
        let mic_hot_flag = Arc::clone(&self.mic_hot);
        let audio = self.clone();

        std::thread::spawn(move || {
            let current = || generation.load(Ordering::SeqCst) == mine;
            while current() {
                if permitted().is_none() {
                    std::thread::sleep(Duration::from_millis(100));
                    continue;
                }
                let target = prepare_mic_target();
                let mut pair = if mode == Mode::Aec {
                    target.as_deref().and_then(|mic| EchoPair::open(mic, mine))
                } else {
                    None
                };
                if !current() || permitted().is_none() {
                    continue;
                }
                // pw-record buffers raw stdout in 4096-byte blocks (128 ms at
                // 16 kHz mono S16), independently of the PipeWire graph quantum.
                let mut cmd =
                    if mode != Mode::Off && std::path::Path::new("/usr/bin/stdbuf").is_file() {
                        let mut cmd = Command::new("/usr/bin/stdbuf");
                        cmd.args(["-o0", "pw-record"]);
                        cmd
                    } else {
                        Command::new("pw-record")
                    };
                if let Some(echo) = &pair {
                    cmd.args([
                        "--target",
                        &echo.source,
                        "-P",
                        "{ node.dont-fallback = true }",
                    ]);
                } else if let Some(target) = target {
                    cmd.arg("--target").arg(target);
                }
                if mode != Mode::Off {
                    cmd.arg("--latency=20ms");
                }
                // A disappeared target may stop delivering frames without closing the pipe.
                let Ok((mut stdout, output)) = UnixStream::pair() else {
                    break;
                };
                if stdout
                    .set_read_timeout(Some(Duration::from_secs(1)))
                    .is_err()
                {
                    break;
                }
                let mut child = match cmd
                    .args(["--raw", "--format=s16", "--rate=16000", "--channels=1", "-"])
                    .stdin(Stdio::null())
                    .stdout(Stdio::from(OwnedFd::from(output)))
                    .stderr(Stdio::null())
                    .spawn()
                {
                    Ok(c) => c,
                    Err(_) => {
                        std::thread::sleep(Duration::from_secs(1));
                        continue;
                    }
                };

                drop(cmd);
                let mut frame = vec![0u8; VAD_FRAME_BYTES];
                let mut detector = UtteranceDetector::new();
                let mut hold_until = Instant::now();
                let mut gain_repaired_at = Instant::now();
                let mut linked = false;
                let mut previewed = false;

                while current() {
                    if stdout.read_exact(&mut frame).is_err() {
                        break;
                    }
                    let Some(thinking) = permitted() else { break };
                    if let Some(echo) = &mut pair {
                        if !echo.alive() {
                            break;
                        }
                        if !linked {
                            let mut player = audio.player.lock().unwrap();
                            if !current() {
                                break;
                            }
                            // A clip started on the default output has no echo reference.
                            if player.active.is_none() {
                                player.sink = Some(echo.sink.clone());
                                linked = true;
                            }
                        }
                    }
                    let playing = audio.is_playing();
                    let busy = audio.is_recording() || !mode.listen(thinking, playing, linked);
                    if busy {
                        hold_until = Instant::now() + Duration::from_millis(VAD_TAIL_HOLD_MS);
                    }
                    let was_speaking = detector.speaking;
                    let finished = if busy || Instant::now() < hold_until {
                        detector.reset();
                        None
                    } else if linked
                        && playing
                        && !was_speaking
                        && audio.residual_echo(&frame, detector.loud_ms >= 2.0 * VAD_FRAME_MS)
                    {
                        detector.suppress_echo();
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
                    if !was_speaking && detector.speaking {
                        // A single syllable such as 停 can be shorter than the idle threshold.
                        detector.min_voiced_ms = if mode != Mode::Off && (playing || thinking) {
                            VAD_START_MS
                        } else {
                            VAD_MIN_VOICED_MS
                        };
                        previewed = false;
                        let clip = if mode != Mode::Off {
                            audio.interrupt()
                        } else {
                            None
                        };
                        notify(Capture::Onset {
                            overlap: playing || thinking,
                            clip,
                        });
                    }
                    if mode != Mode::Off
                        && detector.speaking
                        && !previewed
                        && detector.spoken_ms >= 2400.0
                        && detector.quiet_ms == 0.0
                    {
                        previewed = true;
                        notify(Capture::Preview(wrap_pcm_as_wav(
                            &normalize_pcm_s16le(&detector.captured),
                            VAD_RATE,
                            1,
                        )));
                    }
                    if let Some(pcm) = finished {
                        notify(Capture::Final(wrap_pcm_as_wav(
                            &normalize_pcm_s16le(&pcm),
                            VAD_RATE,
                            1,
                        )));
                    } else if was_speaking && !detector.speaking {
                        notify(Capture::Discard);
                    }
                }

                notify(Capture::Discard);
                let _ = child.kill();
                let _ = child.wait();
                if linked {
                    let mut player = audio.player.lock().unwrap();
                    if player.sink.as_ref() == pair.as_ref().map(|e| &e.sink) {
                        player.sink = None;
                    }
                }
                drop(pair);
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
        self.player.lock().unwrap().sink = None;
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

fn extract_wav_envelope(bytes: &[u8], fps: usize, aec: bool) -> (Vec<f32>, Option<EchoReference>) {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return (Vec::new(), None);
    }
    let mut pos = 12usize;
    let mut channels: u16 = 1;
    let mut sample_rate: u32 = 24000;
    let mut bits_per_sample: u16 = 16;
    let mut linear_pcm = false;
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
            linear_pcm = bytes[data_start..data_start + 2] == [1, 0];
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
        return (Vec::new(), None);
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
    let reference = if aec && linear_pcm {
        EchoReference::from_pcm(pcm_data, sample_rate as usize, channels as usize)
    } else {
        None
    };
    (out, reference)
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

    fn run(
        d: &mut UtteranceDetector,
        range: std::ops::Range<usize>,
        n: f32,
        v: f32,
        dc: f32,
    ) -> usize {
        range
            .filter(|&i| d.push(&frame(i, n, v, dc)).is_some())
            .count()
    }

    #[test]
    fn only_current_ack_can_resume_the_owned_player() {
        // Stand-in waiting on stdin, no sound device and no file.
        let audio = NativeAudio::default();
        let install = || {
            let child = Command::new("cat")
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .spawn()
                .unwrap();
            audio.player.lock().unwrap().active = Some((child, PathBuf::new()));
        };
        install();
        let first = audio.interrupt().unwrap();
        assert!(!audio.is_playing());
        first.acknowledge();
        assert!(audio.is_playing());
        let second = audio.interrupt().unwrap();
        audio.stop_playback();
        install();
        let current = audio.interrupt().unwrap();
        second.acknowledge();
        drop(second);
        assert!(!audio.is_playing());
        drop(current);
        assert!(audio.player.lock().unwrap().active.is_none());
    }

    #[test]
    fn interrupted_synthesis_cannot_replace_the_next_clip() {
        let audio = NativeAudio::default();
        for _ in 0..100 {
            let mut first = audio.reserve_speech();
            let mut second = audio.reserve_speech();
            assert!(matches!(
                first.try_recv(),
                Err(oneshot::error::TryRecvError::Closed)
            ));
            assert!(matches!(
                second.try_recv(),
                Err(oneshot::error::TryRecvError::Empty)
            ));
            audio.stop_playback();
            assert!(matches!(
                second.try_recv(),
                Err(oneshot::error::TryRecvError::Closed)
            ));
            assert!(!audio.is_playing());
            assert_eq!(audio.current_mouth_level(), 0.0);
        }
    }

    #[test]
    fn confirmed_echo_breaks_false_onset_without_masking_a_quiet_interruption() {
        let mut d = UtteranceDetector::new();
        run(&mut d, 0..100, 0.0004, 0.0, 0.0);
        let room = d.levels.clone();
        for _ in 0..50 {
            d.suppress_echo();
        }
        assert_eq!(d.levels, room);

        // Two 90 ms bursts straddling a confirmed playback frame cannot
        // combine into a 150 ms onset, even if the filter was still ringing.
        for i in [100, 104] {
            run(&mut d, i..i + 3, 0.0004, 0.04, 0.0);
            assert!(d.mic_hot && !d.speaking);
            d.suppress_echo();
            assert!(!d.mic_hot);
            assert_eq!(d.loud_ms, 0.0);
        }
        run(&mut d, 108..113, 0.0004, 0.002, 0.0);
        assert!(d.speaking);
        let onset = d.captured.len() - 5 * VAD_FRAME_BYTES;
        assert_eq!(
            &d.captured[onset - VAD_FRAME_BYTES..onset],
            &[0; VAD_FRAME_BYTES]
        );
        assert_eq!(
            &d.captured[onset..onset + VAD_FRAME_BYTES],
            frame(108, 0.0004, 0.002, 0.0)
        );
    }

    #[test]
    fn floor_and_pre_roll_match_sorted_history_after_wrap() {
        let mut detector = UtteranceDetector::new();
        assert_eq!(detector.floor(), 0.0);
        for i in 0..(VAD_FLOOR_WINDOW * 3) {
            detector.push(&frame(i, 0.004, 0.0, 0.0));
            let mut levels: Vec<_> = detector.levels.iter().copied().collect();
            levels.sort_by(f32::total_cmp);
            assert_eq!(
                detector.floor(),
                levels.get(levels.len() / 10).copied().unwrap_or(0.0)
            );
        }
        let mut i = VAD_FLOOR_WINDOW * 3;
        let start = i;
        while !detector.speaking {
            assert!(i < start + 10);
            detector.push(&frame(i, 0.004, 0.025, 0.0));
            i += 1;
        }
        let expected: Vec<_> = (i - VAD_PREROLL_FRAMES..i)
            .flat_map(|j| frame(j, 0.004, if j < start { 0.0 } else { 0.025 }, 0.0))
            .collect();
        assert_eq!(detector.captured, expected);
    }

    #[test]
    #[ignore = "release-mode microbenchmark; synthetic idle PCM, no audio devices"]
    fn synthetic_idle_vad_cost() {
        let frames: Vec<_> = (0..257).map(|i| frame(i, 0.004, 0.0, 0.0)).collect();
        let mut detector = UtteranceDetector::new();
        let mut timings = Vec::new();
        for run in 0..8 {
            let start = Instant::now();
            for input in frames.iter().cycle().take(20_000) {
                assert!(detector.push(std::hint::black_box(input)).is_none());
            }
            let elapsed = start.elapsed().as_nanos() / 20_000;
            assert!(!detector.speaking);
            if run != 0 {
                timings.push(elapsed);
            }
        }
        timings.sort_unstable();
        eprintln!("idle VAD ns/frame: {timings:?}, median={}", timings[3]);
    }

    #[test]
    fn short_interruption_preserves_onset_and_pre_roll() {
        let mut d = UtteranceDetector::new();
        run(&mut d, 0..100, 0.004, 0.0, 0.0);
        run(&mut d, 100..106, 0.004, 0.025, 0.0);
        assert!(d.speaking);
        let onset = frame(100, 0.004, 0.025, 0.0);
        assert!(d.captured.chunks_exact(VAD_FRAME_BYTES).any(|w| w == onset));
        d.min_voiced_ms = VAD_START_MS;
        assert_eq!(run(&mut d, 106..150, 0.004, 0.0, 0.0), 1);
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
        let node = |id: u64, class: &str, name: &str| serde_json::json!({"id": id, "info": {"props": {"media.class": class, "node.name": name}}});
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
                println!(
                    "{:.2}s speaking={} pcm={:?}",
                    i as f32 * 0.03,
                    d.speaking,
                    done.map(|p| p.len() / 32)
                );
            }
        }
    }
}
