//! Opt-in Linux integration test. No desktop sockets, sound devices, home or network.
use super::*;
use std::sync::mpsc;
use std::thread;

#[test]
#[ignore = "requires bwrap, PipeWire with WebRTC, WirePlumber and dbus-run-session"]
fn synthetic_barge_in() {
    isolated("synthetic_barge_in", Scenario::Single);
}

#[test]
#[ignore = "isolated PipeWire: soft voice and staggered volume envelopes"]
fn synthetic_mixed_levels() {
    isolated("synthetic_mixed_levels", Scenario::Mixed);
}

#[test]
#[ignore = "isolated PipeWire: 5 minute warmup plus 100 interruptions in one capture session"]
fn synthetic_duplex_soak() {
    isolated("synthetic_duplex_soak", Scenario::Soak);
}

enum Scenario {
    Single,
    Mixed,
    Soak,
}

fn isolated(test: &str, scenario: Scenario) {
    if std::env::current_exe().unwrap() == std::path::Path::new("/siro-audio-test") {
        assert!(!std::path::Path::new("/dev/snd").exists());
        assert_eq!(std::env::var("PIPEWIRE_RUNTIME_DIR").unwrap(), "/tmp");
        room(scenario);
        return;
    }
    let status = Command::new("bwrap")
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", "/tmp")
        .env("XDG_RUNTIME_DIR", "/tmp")
        .env("PIPEWIRE_RUNTIME_DIR", "/tmp")
        .env("SIRO_VOICE_DUPLEX", "aec")
        .env("SIRO_MIC_SOURCE", "room.mic")
        .args(["--unshare-pid", "--unshare-net", "--die-with-parent"])
        .args(["--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"])
        .args([
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
        ])
        .args(["--symlink", "usr/lib64", "/lib64"])
        .args(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])
        .arg("--ro-bind")
        .arg(std::env::current_exe().unwrap())
        .args(["/siro-audio-test", "--chdir", "/tmp", "--"])
        .args([
            "timeout",
            match scenario {
                Scenario::Single => "25",
                Scenario::Mixed => "75",
                Scenario::Soak => "1200",
            },
            "dbus-run-session",
            "--",
            "/siro-audio-test",
        ])
        .args(["--ignored", test, "--nocapture"])
        .status()
        .unwrap();
    assert!(status.success(), "isolated audio test failed: {status}");
}

struct Daemon(Child);

impl Drop for Daemon {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn wait_for(name: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(4);
    while !ready() {
        assert!(Instant::now() < deadline, "missing {name}");
        thread::sleep(Duration::from_millis(25));
    }
}

// Keep changing the pitch and amplitude so a stationary tone is not the echo test.
fn signal(hz: f32, seconds: f32, gain: f32, shift: f32) -> Vec<u8> {
    let pcm: Vec<u8> = (0..(VAD_RATE as f32 * seconds) as usize)
        .flat_map(|i| {
            let t = i as f32 / VAD_RATE as f32;
            let phase = std::f32::consts::TAU * hz * t + 4.0 * (14.0 * t).sin();
            let x =
                (phase.sin() + 0.4 * (phase * 2.0).sin()) * (0.6 + 0.4 * (21.0 * t + shift).sin());
            ((x * gain) as i16).to_le_bytes()
        })
        .collect();
    wrap_pcm_as_wav(&pcm, VAD_RATE, 1)
}

// Read both markers from the same raw microphone stream, independently of
// the Rust player's state. Each 20 ms block has 320 mono samples.
fn tone(block: &[u8], hz: f32) -> f32 {
    let mut re = 0.0;
    let mut im = 0.0;
    for (i, pair) in block.chunks_exact(2).enumerate() {
        let sample = i16::from_le_bytes([pair[0], pair[1]]) as f32 / 32768.0;
        let (s, c) = (i as f32 * std::f32::consts::TAU * hz / VAD_RATE as f32).sin_cos();
        re += sample * c;
        im += sample * s;
    }
    re.hypot(im) / 320.0
}

fn room(scenario: Scenario) {
    let _server = Daemon(Command::new("pipewire").spawn().unwrap());
    wait_for("private PipeWire", || {
        std::path::Path::new("/tmp/pipewire-0").exists()
    });
    let _policy = Daemon(
        Command::new("wireplumber")
            .args(["-p", "policy"])
            .spawn()
            .unwrap(),
    );
    for (name, class, priority) in [
        ("room.speaker", "Sink", 2000),
        ("room.voice", "Sink", 1000),
        ("room.mic", "Source/Virtual", 1000),
    ] {
        let properties = format!(
            "{{ factory.name = support.null-audio-sink node.name = {name} \
             media.class = Audio/{class} audio.position = [ MONO ] \
             object.linger = true priority.session = {priority} }}"
        );
        assert!(
            Command::new("pw-cli")
                .args(["create-node", "adapter", &properties])
                .status()
                .unwrap()
                .success()
        );
    }
    wait_for("room ports", || {
        let ports = Command::new("pw-link").arg("-io").output().unwrap();
        let names = String::from_utf8_lossy(&ports.stdout);
        [
            "room.speaker:monitor_MONO",
            "room.voice:monitor_MONO",
            "room.mic:input_MONO",
        ]
        .iter()
        .all(|port| names.contains(port))
    });
    for port in ["room.speaker:monitor_MONO", "room.voice:monitor_MONO"] {
        assert!(
            Command::new("pw-link")
                .args([port, "room.mic:input_MONO"])
                .status()
                .unwrap()
                .success()
        );
    }

    let audio = NativeAudio::default();
    let (tx, rx) = mpsc::channel();
    audio.start_auto_vad(
        Mode::Aec,
        || Some(false),
        move |event| {
            let _ = tx.send(event);
        },
    );
    wait_for("paired WebRTC capture", || audio.aec_ready());
    thread::sleep(Duration::from_millis(1250)); // detector startup + initial noise history
    let standard = || trial(&audio, &rx, 4200.0, 0.0);
    match scenario {
        Scenario::Single => {
            standard();
        }
        Scenario::Mixed => {
            for _ in 0..5 {
                trial(&audio, &rx, 2200.0, 0.0);
                trial(&audio, &rx, 4200.0, -1.5);
            }
        }
        Scenario::Soak => {
            let started = Instant::now();
            let mut warmups = 0;
            while started.elapsed() < Duration::from_secs(300) {
                standard();
                warmups += 1;
                eprintln!("warmup {warmups}: {:?}", started.elapsed());
            }
            let (fds, threads, rss) = resources();
            let mut peak = rss;
            let mut latency = Vec::with_capacity(100);
            for i in 1..=100 {
                latency.push(standard());
                let (open, running, current) = resources();
                peak = peak.max(current);
                eprintln!("trial {i}: fds={open} threads={running} rss_kib={current}");
                assert_eq!((open, running), (fds, threads), "capture resources changed");
            }
            latency.sort_unstable();
            eprintln!(
                "100 trials: median={} p95={} p99={} ms; RSS KiB start={rss} peak={peak} end={}",
                (latency[49] + latency[50]) / 2,
                latency[94],
                latency[98],
                resources().2,
            );
        }
    }
    audio.stop_auto_vad();
}

// Only the Rust test process, sampled after dropping the temporary player and observers.
fn resources() -> (usize, usize, u64) {
    let status = std::fs::read_to_string("/proc/self/status").unwrap();
    let rss = status
        .lines()
        .find_map(|line| line.strip_prefix("VmRSS:"))
        .unwrap();
    (
        std::fs::read_dir("/proc/self/fd").unwrap().count(),
        std::fs::read_dir("/proc/self/task").unwrap().count(),
        rss.split_whitespace().next().unwrap().parse().unwrap(),
    )
}

fn trial(audio: &NativeAudio, rx: &mpsc::Receiver<Capture>, gain: f32, shift: f32) -> i32 {
    assert!(audio.aec_ready(), "capture lost the paired sink");
    let mut pending = audio.reserve_speech();
    audio.play_bytes(&signal(245.0, 8.0, 4200.0, 0.0), &mut pending);
    // Positive control: the raw mic must actually hear the speaker during this test.
    let mut raw = Daemon(
        Command::new("pw-record")
            .args([
                "--target",
                "room.mic",
                "--raw",
                "--format=s16",
                "--rate=16000",
                "--channels=1",
                "--sample-count=64000",
                "-",
            ])
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let mut samples = vec![0; 128000];
    let mut mic = raw.0.stdout.take().unwrap();
    mic.read_exact(&mut samples[..64000]).unwrap();
    let rms = pcm_rms(&samples[..64000]);
    eprintln!("raw speaker echo rms={rms:.4}");
    assert!(rms > 0.01, "missing echo stimulus");
    match rx.try_recv() {
        Ok(Capture::Onset { .. }) => panic!("echo interrupted playback"),
        Ok(_) => panic!("unexpected capture event before near-end speech"),
        Err(_) => assert!(audio.is_playing(), "player exited before near-end speech"),
    }

    std::fs::write("/tmp/near.wav", signal(413.0, 0.65, gain, shift)).unwrap();
    let start = Instant::now();
    let mut voice = Daemon(
        Command::new("pw-play")
            .args(["--target", "room.voice", "--latency=20ms", "/tmp/near.wav"])
            .spawn()
            .unwrap(),
    );
    let Ok(Capture::Onset {
        overlap: true,
        clip: Some(clip),
    }) = rx.recv_timeout(Duration::from_secs(2))
    else {
        panic!("near-end voice did not interrupt the paired speaker");
    };
    eprintln!("near-end launch to pause: {:?}", start.elapsed());
    assert!(!audio.is_playing());
    assert_eq!(audio.current_mouth_level(), 0.0);
    // PipeWire 1.6.2 returns 1 at --sample-count. Require the exact PCM length instead.
    mic.read_exact(&mut samples[64000..]).unwrap();
    let mut extra = [0];
    assert_eq!(mic.read(&mut extra).unwrap(), 0);
    let mut blocks = samples.chunks_exact(640);
    let near = blocks
        .clone()
        .position(|b| tone(b, 413.0) > 0.018)
        .expect("missing near tone");
    let far = blocks
        .rposition(|b| tone(b, 245.0) > 0.018)
        .expect("missing far tone");
    eprintln!(
        "raw mic near onset to last speaker block: {} ms",
        (far as i32 - near as i32) * 20
    );
    assert!(
        near >= 100 && far >= near && far < 190,
        "expected overlap then silence"
    );
    assert!(
        pcm_rms(&samples[190 * 640..]) < 0.001,
        "speaker still audible"
    );
    assert!(voice.0.wait().unwrap().success());
    let Ok(Capture::Final(wav)) = rx.recv_timeout(Duration::from_secs(3)) else {
        panic!("missing final near-end utterance");
    };
    assert!(wav.starts_with(b"RIFF") && pcm_rms(&wav[44..]) > 0.01);
    let near_blocks = wav[44..]
        .chunks_exact(640)
        .filter(|block| tone(block, 413.0) > 0.018)
        .count();
    assert!(
        near_blocks >= 8,
        "less than 160 ms of the near signal survived"
    );
    drop(clip);
    assert!(audio.player.lock().unwrap().active.is_none());
    assert!(
        std::fs::read_dir(private_audio_dir())
            .unwrap()
            .next()
            .is_none()
    );
    (far as i32 - near as i32) * 20
}
