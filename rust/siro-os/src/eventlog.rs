//! Best-effort Unix-socket client for siro-eventd. Never panics into the render loop.

use serde_json::{Value, json};
use std::env;
use std::io::Write;
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::sync::OnceLock;
use std::sync::mpsc::{self, SyncSender, TrySendError};
use std::thread;
use std::time::Duration;

const QUEUE: usize = 256;

fn enabled() -> bool {
    env::var("SIRO_EVENTLOG").ok().as_deref() != Some("0")
}

fn socket_path() -> PathBuf {
    if let Ok(explicit) = env::var("SIRO_EVENTD_SOCKET") {
        return PathBuf::from(explicit);
    }
    if let Ok(dir) = env::var("SIRO_EVENTD_DIR") {
        return PathBuf::from(dir).join("eventd.sock");
    }
    let data = env::var("SIRO_DATA_DIR").unwrap_or_else(|_| ".siro-data".to_string());
    PathBuf::from(data).join("eventd").join("eventd.sock")
}

fn sender() -> &'static SyncSender<Vec<u8>> {
    static TX: OnceLock<SyncSender<Vec<u8>>> = OnceLock::new();
    TX.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel::<Vec<u8>>(QUEUE);
        thread::Builder::new()
            .name("siro-os-eventlog".into())
            .spawn(move || {
                let mut sock: Option<UnixStream> = None;
                while let Ok(line) = rx.recv() {
                    if sock.is_none() {
                        sock = UnixStream::connect(socket_path()).ok();
                        if let Some(stream) = sock.as_mut() {
                            let _ = stream.set_write_timeout(Some(Duration::from_millis(50)));
                        }
                    }
                    if let Some(stream) = sock.as_mut()
                        && stream.write_all(&line).is_err()
                    {
                        sock = None;
                    }
                }
            })
            .ok();
        tx
    })
}

pub fn emit(event_type: &str, source: &str, payload: Value) {
    if !enabled() {
        return;
    }
    let body = json!({
        "op": "event",
        "type": event_type,
        "source": source,
        "session_id": Value::Null,
        "intent_id": Value::Null,
        "payload": payload,
    });
    let mut raw = match serde_json::to_vec(&body) {
        Ok(bytes) => bytes,
        Err(_) => return,
    };
    raw.push(b'\n');
    match sender().try_send(raw) {
        Ok(()) | Err(TrySendError::Full(_)) | Err(TrySendError::Disconnected(_)) => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn emit_never_panics_when_daemon_is_absent() {
        emit(
            "body.pose.v1",
            "siro-os.test",
            json!({"clip": "idle", "hz": 4}),
        );
    }
}
