use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::Instant;

struct EnvelopePlayback {
    started_at: Instant,
    fps: f32,
    samples: Vec<f32>,
}

/// Native PipeWire audio controller with real-time WAV loudness envelope for VRM lip-sync.
#[derive(Clone, Default)]
pub struct NativeAudio {
    recorder: Arc<Mutex<Option<(Child, PathBuf)>>>,
    player: Arc<Mutex<Option<Child>>>,
    envelope: Arc<Mutex<Option<EnvelopePlayback>>>,
}

impl NativeAudio {
    /// Plays WAV/MP3 audio bytes via native `pw-play` and computes a 30fps RMS loudness envelope.
    pub fn play_bytes(&self, bytes: &[u8]) {
        if bytes.is_empty() {
            return;
        }
        self.stop_playback();
        let ext = if bytes.starts_with(b"RIFF") { "wav" } else { "mp3" };
        let path = std::env::temp_dir().join(format!("siro-os-tts-{}.{ext}", std::process::id()));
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
            *self.player.lock().unwrap() = Some(child);
            if !env_samples.is_empty() {
                *self.envelope.lock().unwrap() = Some(EnvelopePlayback {
                    started_at: Instant::now(),
                    fps: 30.0,
                    samples: env_samples,
                });
            }
        }
    }

    /// Returns current spoken audio loudness in `[0.0, 1.0]` for real lip-sync.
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
        if let Some(mut child) = self.player.lock().unwrap().take() {
            let _ = child.kill();
            let _ = child.wait();
        }
        *self.envelope.lock().unwrap() = None;
    }

    /// Starts native 16kHz mono WAV microphone capture via `pw-record`.
    pub fn start_recording(&self) -> Result<(), String> {
        let mut guard = self.recorder.lock().unwrap();
        if guard.is_some() {
            return Ok(());
        }
        let path = std::env::temp_dir().join(format!("siro-os-mic-{}.wav", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let child = Command::new("pw-record")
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

    /// Stops recording and returns the captured WAV bytes ready for `/v1/audio/transcriptions`.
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
}

/// Parses 16-bit PCM WAV and computes normalized RMS envelope at `fps` Hz.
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
