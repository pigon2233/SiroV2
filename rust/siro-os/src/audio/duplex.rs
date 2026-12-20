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

#[cfg(test)]
mod tests {
    use super::*;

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
