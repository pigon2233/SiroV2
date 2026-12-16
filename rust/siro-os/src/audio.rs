use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};

/// Native PipeWire audio controller (zero Chrome AudioContext, zero ALSA device locks).
#[derive(Clone, Default)]
pub struct NativeAudio {
    recorder: Arc<Mutex<Option<(Child, PathBuf)>>>,
    player: Arc<Mutex<Option<Child>>>,
}

impl NativeAudio {
    /// Plays WAV/MP3 audio bytes via native `pw-play` (canceling any previous line first).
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
        if let Ok(child) = Command::new("pw-play")
            .arg(&path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            *self.player.lock().unwrap() = Some(child);
        }
    }

    pub fn stop_playback(&self) {
        if let Some(mut child) = self.player.lock().unwrap().take() {
            let _ = child.kill();
            let _ = child.wait();
        }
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
        // Send SIGINT so pw-record flushes the WAV header cleanly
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
