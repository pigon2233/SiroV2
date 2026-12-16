use std::collections::VecDeque;
use std::io::Read;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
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
const VAD_MAX_FLOOR: f32 = 0.05;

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

/// Prefer laptop built-in PCI mic (`alsa_input.pci-*`) over USB webcam mics unless overridden
/// by `SIRO_MIC_SOURCE`. Excludes `.monitor` loopback sinks.
pub fn resolve_preferred_mic_target() -> Option<String> {
    if let Ok(explicit) = std::env::var("SIRO_MIC_SOURCE") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }
    let out = Command::new("pactl")
        .args(["list", "short", "sources"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let stdout = String::from_utf8_lossy(&out.stdout);
    let mut pci_mic: Option<String> = None;
    let mut fallback_mic: Option<String> = None;
    for line in stdout.lines() {
        let mut cols = line.split_whitespace();
        let _id = cols.next();
        let Some(name) = cols.next() else {
            continue;
        };
        if name.contains(".monitor") {
            continue;
        }
        if name.starts_with("alsa_input.pci-") {
            pci_mic = Some(name.to_string());
            break;
        }
        if fallback_mic.is_none() && name.starts_with("alsa_input.") && !name.contains("usb-") {
            fallback_mic = Some(name.to_string());
        }
    }
    pci_mic.or(fallback_mic)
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
    auto_stop: Arc<AtomicBool>,
    auto_running: Arc<AtomicBool>,
    vad_speaking: Arc<AtomicBool>,
    mic_rms_x10000: Arc<AtomicU32>,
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
        if let Some(target) = resolve_preferred_mic_target() {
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
        if self.auto_running.swap(true, Ordering::SeqCst) {
            return;
        }
        self.auto_stop.store(false, Ordering::SeqCst);
        let stop_flag = Arc::clone(&self.auto_stop);
        let running_flag = Arc::clone(&self.auto_running);
        let vad_speaking_flag = Arc::clone(&self.vad_speaking);
        let mic_rms_atom = Arc::clone(&self.mic_rms_x10000);
        let audio = self.clone();

        std::thread::spawn(move || {
            while !stop_flag.load(Ordering::Relaxed) {
                let mut cmd = Command::new("pw-record");
                if let Some(target) = resolve_preferred_mic_target() {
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
                let mut preroll: VecDeque<Vec<u8>> = VecDeque::with_capacity(VAD_PREROLL_FRAMES + 1);
                let mut captured: Vec<u8> = Vec::new();
                let mut speaking = false;
                let mut loud_ms: f32 = 0.0;
                let mut quiet_ms: f32 = 0.0;
                let mut spoken_ms: f32 = 0.0;
                let mut floor: f32 = 0.0008;
                let mut hold_until = Instant::now();

                while !stop_flag.load(Ordering::Relaxed) {
                    if stdout.read_exact(&mut frame).is_err() {
                        break;
                    }
                    if audio.is_playing() || audio.is_recording() || is_busy() {
                        hold_until = Instant::now() + Duration::from_millis(VAD_TAIL_HOLD_MS);
                        if speaking {
                            speaking = false;
                            vad_speaking_flag.store(false, Ordering::Relaxed);
                            captured.clear();
                            loud_ms = 0.0;
                            quiet_ms = 0.0;
                            spoken_ms = 0.0;
                        }
                        mic_rms_atom.store(0, Ordering::Relaxed);
                        preroll.clear();
                        continue;
                    }
                    if !speaking && Instant::now() < hold_until {
                        preroll.clear();
                        loud_ms = 0.0;
                        mic_rms_atom.store(0, Ordering::Relaxed);
                        continue;
                    }

                    let level = pcm_rms(&frame);
                    mic_rms_atom.store((level * 10_000.0).min(10_000.0) as u32, Ordering::Relaxed);
                    // Adaptive threshold supporting both normal laptop mics and quiet USB webcams
                    let threshold = (floor * 3.2).max(0.0025);

                    if !speaking {
                        preroll.push_back(frame.clone());
                        while preroll.len() > VAD_PREROLL_FRAMES {
                            preroll.pop_front();
                        }
                        if level > threshold {
                            loud_ms += VAD_FRAME_MS;
                            floor = (floor * 0.995 + level * 0.005).min(VAD_MAX_FLOOR);
                            if loud_ms >= VAD_START_MS {
                                speaking = true;
                                vad_speaking_flag.store(true, Ordering::Relaxed);
                                quiet_ms = 0.0;
                                spoken_ms = loud_ms;
                                captured.clear();
                                for f in preroll.drain(..) {
                                    captured.extend_from_slice(&f);
                                }
                            }
                        } else {
                            loud_ms = 0.0;
                            floor = (floor * 0.96 + level * 0.04).clamp(0.0002, VAD_MAX_FLOOR);
                        }
                    } else {
                        captured.extend_from_slice(&frame);
                        spoken_ms += VAD_FRAME_MS;
                        if level > threshold * 0.65 {
                            quiet_ms = 0.0;
                        } else {
                            quiet_ms += VAD_FRAME_MS;
                        }
                        if quiet_ms >= VAD_END_SILENCE_MS || spoken_ms >= VAD_MAX_MS {
                            let valid = spoken_ms - quiet_ms >= VAD_MIN_VOICED_MS;
                            speaking = false;
                            vad_speaking_flag.store(false, Ordering::Relaxed);
                            loud_ms = 0.0;
                            quiet_ms = 0.0;
                            spoken_ms = 0.0;
                            if valid && !captured.is_empty() {
                                let boosted = normalize_pcm_s16le(&captured);
                                let wav = wrap_pcm_as_wav(&boosted, VAD_RATE, 1);
                                on_utterance(wav);
                            }
                            captured.clear();
                        }
                    }
                }

                vad_speaking_flag.store(false, Ordering::Relaxed);
                let _ = child.kill();
                let _ = child.wait();
                if !stop_flag.load(Ordering::Relaxed) {
                    std::thread::sleep(Duration::from_secs(1));
                }
            }
            vad_speaking_flag.store(false, Ordering::Relaxed);
            mic_rms_atom.store(0, Ordering::Relaxed);
            running_flag.store(false, Ordering::SeqCst);
        });
    }

    pub fn stop_auto_vad(&self) {
        self.auto_stop.store(true, Ordering::SeqCst);
    }

    pub fn is_auto_vad_running(&self) -> bool {
        self.auto_running.load(Ordering::Relaxed)
    }

    pub fn is_vad_speaking(&self) -> bool {
        self.vad_speaking.load(Ordering::Relaxed)
    }

    pub fn current_mic_level(&self) -> f32 {
        self.mic_rms_x10000.load(Ordering::Relaxed) as f32 / 10_000.0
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

pub fn pcm_rms(bytes: &[u8]) -> f32 {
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
}
