//! Session-scoped PipeWire routing. Never change the desktop's default source or sink.
use std::process::{Child, Command, Stdio};
use std::time::Duration;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Mode {
    #[default]
    Off,
    Headphones,
    Aec,
}

impl Mode {
    pub fn configured() -> Self {
        match std::env::var("SIRO_VOICE_DUPLEX").as_deref() {
            Ok("headphones") => Self::Headphones,
            Ok("aec") => Self::Aec,
            _ => Self::Off,
        }
    }

    pub fn listen(self, thinking: bool, playing: bool, paired: bool) -> bool {
        match self {
            Self::Off => !thinking && !playing,
            Self::Headphones => true,
            Self::Aec => !playing || paired,
        }
    }
}

pub struct EchoPair {
    child: Child,
    pub source: String,
    pub sink: String,
}

fn paired(graph: &serde_json::Value, source: &str, sink: &str) -> bool {
    let owner = |name: &str, class: &str| {
        graph.as_array()?.iter().find_map(|node| {
            let props = node.pointer("/info/props")?;
            (props["node.name"] == name && props["media.class"] == class)
                .then(|| props["client.id"].as_u64())?
        })
    };
    matches!((owner(source, "Audio/Source"), owner(sink, "Audio/Sink")),
             (Some(a), Some(b)) if a == b)
}

impl EchoPair {
    pub fn open(mic: &str, generation: u64) -> Option<Self> {
        // pw-cli parses module arguments a second time. Accept only PipeWire node names.
        if mic.is_empty()
            || !mic
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._:-".contains(&b))
        {
            return None;
        }
        let base = format!("siro.aec.{}.{generation}", std::process::id());
        let source = format!("{base}.source");
        let sink = format!("{base}.sink");
        let args = format!(
            "{{ library.name = aec/libspa-aec-webrtc \
             capture.props = {{ target.object = {mic} node.dont-fallback = true }} \
             source.props = {{ node.name = {source} priority.session = 1 }} \
             sink.props = {{ node.name = {sink} priority.session = 1 }} }}"
        );
        // The module is loaded into this client, not into the running PipeWire daemon.
        // Also terminate it if the owning capture thread dies without running Drop.
        let child = Command::new("setpriv")
            .args([
                "--pdeathsig",
                "KILL",
                "--",
                "pw-cli",
                "-m",
                "load-module",
                "libpipewire-module-echo-cancel",
                &args,
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let mut pair = Self {
            child,
            source,
            sink,
        };
        for _ in 0..12 {
            if !pair.alive() {
                return None;
            }
            let dump = Command::new("pw-dump").output().ok()?;
            if let Ok(graph) = serde_json::from_slice(&dump.stdout)
                && paired(&graph, &pair.source, &pair.sink)
            {
                return Some(pair);
            }
            std::thread::sleep(Duration::from_millis(40));
        }
        None
    }

    pub fn alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
}

impl Drop for EchoPair {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// WebRTC may pass some of the first syllables while its filter adapts.
/// Compare only the current player's recent waveform, never record microphone history.
pub struct EchoReference(Vec<f32>);

impl EchoReference {
    const RATE: usize = 4000;

    pub fn from_pcm(pcm: &[u8], rate: usize, channels: usize) -> Option<Self> {
        if !(8000..=96000).contains(&rate) || !(1..=2).contains(&channels) {
            return None;
        }
        let width = channels * 2;
        let count = pcm.len() / width * Self::RATE / rate;
        if count == 0 || count > 120 * Self::RATE {
            return None;
        }
        let samples = (0..count)
            .map(|i| {
                let start = i * rate / Self::RATE * width;
                let end = (i + 1) * rate / Self::RATE * width;
                mean(&pcm[start..end])
            })
            .collect();
        Some(Self(samples))
    }

    pub fn matches(&self, elapsed: Duration, frame: &[u8], candidate: bool) -> bool {
        // 30 ms at 16 kHz, averaged to 4 kHz. Allow for child startup, buffering
        // and acoustic delay. Compute outside the player lock, only while playing.
        let mut mic = [0.0; 120];
        if frame.len() != mic.len() * 8 {
            return false;
        }
        let mut energy = 0.0;
        for (sample, bytes) in mic.iter_mut().zip(frame.chunks_exact(8)) {
            *sample = mean(bytes);
            energy += *sample * *sample;
        }
        if energy < 1e-6 {
            return false;
        }
        let now = (elapsed.as_secs_f64() * Self::RATE as f64) as usize;
        let start = now.saturating_sub(Self::RATE / 2);
        let end = (now + mic.len()).min(self.0.len());
        let Some(recent) = self.0.get(start..end) else {
            return false;
        };
        // The canceller can change its gain every 10 ms. Fit one gain per
        // block at the SAME delay; require the same explained energy across
        // the whole frame as the original normalized correlation.
        let echo = recent.windows(mic.len()).any(|window| {
            let mut explained = 0.0;
            for (input, output) in mic.chunks_exact(40).zip(window.chunks_exact(40)) {
                let mut cross = 0.0;
                let mut power = 0.0;
                for (&a, &b) in input.iter().zip(output) {
                    cross += a * b;
                    power += b * b;
                }
                if power > 0.0 {
                    explained += cross * cross / power;
                }
            }
            explained > 0.82 * 0.82 * energy
        }) || narrow_residual(&mic, energy, recent);
        echo && !(candidate && independent_component(&mic, energy, recent))
    }
}

// The canceller can change the relative strength of the fundamental and
// overtone. Test two orthogonal bins on the same grid, then a half-bin shift.
fn narrow_residual(mic: &[f32; 120], energy: f32, recent: &[f32]) -> bool {
    [5, 6].into_iter().any(|start| {
        let mut first = (0.0, 0.0);
        let mut second = (0.0, 0.0);
        for k in (start..120).step_by(2) {
            let coeff = 2.0 * (std::f32::consts::PI * k as f32 / 120.0).cos();
            let power = tone_energy(mic, coeff);
            if power > first.0 {
                second = first;
                first = (power, coeff);
            } else if power > second.0 {
                second = (power, coeff);
            }
        }
        let required = 0.82 * 0.82 * energy;
        first.0 + second.0 > required
            && recent.windows(mic.len()).step_by(60).any(|window| {
                let minimum = 0.05 * window.iter().map(|x| x * x).sum::<f32>();
                let present =
                    |(power, coeff): (f32, f32)| tone_energy(window, coeff) >= power.max(minimum);
                present(first) && (first.0 > required || present(second))
            })
    })
}

// Don't erase an emerging voice just because playback got louder. Look for a
// substantial component absent from *all* recent playback windows.
fn independent_component(mic: &[f32; 120], energy: f32, recent: &[f32]) -> bool {
    (3..60).any(|k| {
        let coeff = 2.0 * (std::f32::consts::TAU * k as f32 / 120.0).cos();
        let power = tone_energy(mic, coeff);
        power >= 0.10 * energy
            && recent
                .windows(mic.len())
                .step_by(60)
                .all(|window| power > 4.0 * tone_energy(window, coeff))
    })
}

// Goertzel power normalized to the frame's sum-of-squares units.
fn tone_energy(frame: &[f32], coeff: f32) -> f32 {
    let (mut a, mut b) = (0.0, 0.0);
    for &sample in frame {
        (a, b) = (sample + coeff * a - b, a);
    }
    (a * a + b * b - coeff * a * b) * (2.0 / frame.len() as f32)
}

fn mean(bytes: &[u8]) -> f32 {
    let sum: i32 = bytes
        .chunks_exact(2)
        .map(|p| i16::from_le_bytes([p[0], p[1]]) as i32)
        .sum();
    sum as f32 / (bytes.len() / 2) as f32 / 32768.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn delayed_echo_is_not_near_end_speech() {
        let pcm = |rate: usize, far: f32, near: f32| -> Vec<u8> {
            (0..rate * 30 / 1000)
                .flat_map(|i| {
                    let t = i as f32 * std::f32::consts::TAU / rate as f32;
                    ((far * (410.0 * t).sin() + near * (760.0 * t).sin()) as i16).to_le_bytes()
                })
                .collect()
        };
        let reference = EchoReference::from_pcm(&pcm(32000, 7000.0, 0.0), 32000, 1).unwrap();
        let delay = Duration::from_millis(210);
        assert!(reference.matches(delay, &pcm(16000, 1100.0, 0.0), true));
        assert!(!reference.matches(delay, &pcm(16000, 1100.0, 1400.0), false));
        assert!(!reference.matches(delay, &pcm(16000, 0.0, 900.0), false));
        assert!(!reference.matches(Duration::from_secs(1), &pcm(16000, 1100.0, 0.0), false));
        assert!(EchoReference::from_pcm(&[0; 8], 0, 1).is_none());
    }

    #[test]
    fn both_residual_components_must_share_a_playback_window() {
        let pair = |a: f32, b: f32| -> [f32; 120] {
            std::array::from_fn(|i| {
                let t = i as f32 * std::f32::consts::TAU / 4000.0;
                a * (300.0 * t).sin() + b * (700.0 * t).sin()
            })
        };
        let input = pair(0.01, -0.01);
        let energy = input.iter().map(|x| x * x).sum();
        assert!(narrow_residual(&input, energy, &pair(0.06, 0.03)));
        let separate = [pair(0.06, 0.0), [0.0; 120], pair(0.0, 0.03)].concat();
        assert!(!narrow_residual(&input, energy, &separate));
    }

    #[test]
    fn isolated_overtone_needs_a_recent_and_stronger_playback_component() {
        let delay = Duration::from_millis(180);
        for pitch in [200.0, 325.0, 570.0] {
            let pcm = |base: f32, overtone: f32, other: f32| -> Vec<u8> {
                (0..480)
                    .flat_map(|i| {
                        let t = i as f32 * std::f32::consts::TAU / 16000.0;
                        let x = base * (pitch * t).sin()
                            + overtone * (2.0 * pitch * t).sin()
                            + other * (910.0 * t).sin();
                        (x as i16).to_le_bytes()
                    })
                    .collect()
            };
            let playback = pcm(6000.0, 2000.0, 0.0);
            let reference = EchoReference::from_pcm(&playback, 16000, 1).unwrap();
            let residual = pcm(0.0, 300.0, 0.0);
            assert!(reference.matches(delay, &residual, true));
            assert!(!reference.matches(Duration::from_secs(1), &residual, false));
            assert!(!reference.matches(delay, &pcm(0.0, 4000.0, 0.0), false));
            assert!(!reference.matches(delay, &pcm(0.0, 300.0, 280.0), false));
            let weak = EchoReference::from_pcm(&pcm(6000.0, 400.0, 0.0), 16000, 1).unwrap();
            assert!(!weak.matches(delay, &residual, false));
        }
    }

    #[test]
    fn varying_cancellation_gain_preserves_independent_speech() {
        let pcm = |gain: [f32; 3], voice: f32| -> Vec<u8> {
            (0..480)
                .flat_map(|i| {
                    let t = i as f32 * std::f32::consts::TAU / 16000.0;
                    let speaker = (300.0 * t).sin() + 0.3 * (600.0 * t).sin();
                    let near = (500.0 * t).sin() + 0.5 * (1000.0 * t).sin();
                    ((gain[i / 160] * speaker + voice * near) as i16).to_le_bytes()
                })
                .collect()
        };
        let reference = EchoReference::from_pcm(&pcm([6000.0; 3], 0.0), 16000, 1).unwrap();
        let delay = Duration::from_millis(140);
        let gain = [1600.0, 30.0, 120.0];
        assert!(reference.matches(delay, &pcm(gain, 0.0), false));
        assert!(!reference.matches(delay, &pcm(gain, 900.0), false));
        assert!(!reference.matches(delay, &pcm([0.0; 3], 100.0), false));
        let mixed = pcm([2000.0; 3], 900.0);
        assert!(reference.matches(delay, &mixed, false));
        assert!(!reference.matches(delay, &mixed, true));
        let silent = EchoReference::from_pcm(&[0; 960], 16000, 1).unwrap();
        assert!(!silent.matches(delay, &pcm(gain, 0.0), false));
    }

    #[test]
    fn speaker_capture_requires_both_halves_from_one_client() {
        let mut graph = serde_json::json!([
            {"info":{"props":{"media.class":"Audio/Source","node.name":"mic","client.id":1}}},
            {"info":{"props":{"media.class":"Audio/Sink","node.name":"out","client.id":2}}}
        ]);
        assert!(!paired(&graph, "mic", "out"));
        graph[1]["info"]["props"]["client.id"] = 1.into();
        assert!(paired(&graph, "mic", "out"));
        assert!(!paired(&graph, "out", "mic"));
        assert!(!Mode::Aec.listen(false, true, false));
        assert!(Mode::Aec.listen(true, true, true));
        assert!(Mode::Aec.listen(true, false, false));
        assert!(Mode::Headphones.listen(true, true, false));
        assert!(!Mode::Off.listen(true, false, false));
        assert!(!Mode::Off.listen(false, true, true));
    }
}
