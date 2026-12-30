//! Core deploy, atomic symlink swap, migration check, and HTTP health-probe logic
//! for the SIRO 24/7 Ubuntu laptop host. Zero external dependencies.

use std::fs;
use std::io::{self, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Directory layout for a laptop host installation.
/// `data/`, `logs/`, `config/`, and `backups/` live outside `releases/` and are never
/// modified or removed by deploy or rollback.
#[derive(Debug, Clone)]
pub struct Layout {
    pub base: PathBuf,
}

impl Layout {
    pub fn new(base: impl Into<PathBuf>) -> Self {
        Self { base: base.into() }
    }

    pub fn releases_dir(&self) -> PathBuf {
        self.base.join("releases")
    }

    pub fn release_dir(&self, tag: &str) -> PathBuf {
        self.releases_dir().join(tag)
    }

    pub fn current_link(&self) -> PathBuf {
        self.base.join("current")
    }

    pub fn previous_link(&self) -> PathBuf {
        self.base.join("previous")
    }

    pub fn data_dir(&self) -> PathBuf {
        self.base.join("data")
    }

    pub fn logs_dir(&self) -> PathBuf {
        self.base.join("logs")
    }

    pub fn config_dir(&self) -> PathBuf {
        self.base.join("config")
    }

    pub fn backups_dir(&self) -> PathBuf {
        self.base.join("backups")
    }

    pub fn wheels_dir(&self) -> PathBuf {
        self.base.join("wheels")
    }

    pub fn env_local_file(&self) -> PathBuf {
        self.config_dir().join(".env.local")
    }

    pub fn ensure_dirs(&self) -> io::Result<()> {
        for dir in [
            self.releases_dir(),
            self.data_dir(),
            self.logs_dir(),
            self.config_dir(),
            self.backups_dir(),
        ] {
            fs::create_dir_all(dir)?;
        }
        Ok(())
    }

    pub fn current_target(&self) -> Option<PathBuf> {
        fs::read_link(self.current_link()).ok()
    }

    pub fn previous_target(&self) -> Option<PathBuf> {
        fs::read_link(self.previous_link()).ok()
    }
}

/// Validate that a deploy target is an explicit release tag (never `main`, `HEAD`, or a path).
pub fn validate_tag(tag: &str) -> Result<(), String> {
    let trimmed = tag.trim();
    if trimmed.is_empty() || trimmed != tag {
        return Err("tag must be non-empty without surrounding whitespace".to_string());
    }
    if matches!(
        trimmed.to_ascii_lowercase().as_str(),
        "main" | "master" | "head" | "." | ".."
    ) {
        return Err(format!(
            "refusing to deploy branch/ref '{tag}'; deploy an explicit release tag instead"
        ));
    }
    if tag.starts_with('-') || tag.contains("..") || tag.contains('/') || tag.contains('\\') {
        return Err(format!("invalid release tag '{tag}'"));
    }
    if !tag
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_'))
    {
        return Err(format!(
            "release tag '{tag}' contains unsupported characters"
        ));
    }
    Ok(())
}

/// Verify that `tag` actually exists in `repo` (e.g. `/srv/siro.git`) before deploying,
/// so no untracked or unrecorded release tag can ever go live.
pub fn verify_tag_in_repo(repo: &str, tag: &str) -> Result<(), String> {
    validate_tag(tag)?;
    let out = Command::new("git")
        .args([
            "ls-remote",
            "--tags",
            "--refs",
            repo,
            &format!("refs/tags/{tag}"),
        ])
        .output()
        .map_err(|e| format!("failed to run git ls-remote against '{repo}': {e}"))?;
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
        return Err(format!("git ls-remote failed for '{repo}': {stderr}"));
    }
    let stdout = String::from_utf8_lossy(&out.stdout);
    if stdout.trim().is_empty() {
        return Err(format!(
            "refusing to deploy tag '{tag}': tag does not exist in '{repo}'"
        ));
    }
    Ok(())
}

/// Atomically point `link` at `target` by creating a sibling temp symlink and renaming it.
pub fn atomic_switch_symlink(link: &Path, target: &Path) -> io::Result<()> {
    let parent = link
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "symlink has no parent dir"))?;
    fs::create_dir_all(parent)?;
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = parent.join(format!(".tmp-{}-{nanos}", std::process::id()));
    let _ = fs::remove_file(&tmp);
    symlink(target, &tmp)?;
    if let Err(err) = fs::rename(&tmp, link) {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }
    Ok(())
}

/// Count SQL migration files in `src/siro/persistence/migrations/`.
pub fn migration_count(release_dir: &Path) -> usize {
    let dir = release_dir
        .join("src")
        .join("siro")
        .join("persistence")
        .join("migrations");
    let Ok(entries) = fs::read_dir(dir) else {
        return 0;
    };
    entries
        .filter_map(Result::ok)
        .filter(|e| e.path().extension().is_some_and(|ext| ext == "sql"))
        .count()
}

/// Return the most recently modified `.zip` backup in `backups_dir`, if any.
pub fn latest_backup(backups_dir: &Path) -> Option<PathBuf> {
    let entries = fs::read_dir(backups_dir).ok()?;
    entries
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| p.is_file() && p.extension().is_some_and(|ext| ext == "zip"))
        .max_by_key(|p| {
            fs::metadata(p)
                .and_then(|m| m.modified())
                .unwrap_or(UNIX_EPOCH)
        })
}

/// Probe `http://127.0.0.1:<port>/health/ready` using stdlib TCP (no curl/HTTP crate required).
pub fn http_health_ready(port: u16, timeout: Duration) -> bool {
    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, timeout) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let req = format!(
        "GET /health/ready HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return false;
    }
    let mut buf = String::new();
    if stream.read_to_string(&mut buf).is_err() {
        return false;
    }
    let first_line = buf.lines().next().unwrap_or("");
    first_line.contains(" 200 ") && buf.contains("\"healthy\"")
}

/// Poll `/health/ready` until healthy or `max_wait` expires.
pub fn wait_health_ready(port: u16, max_wait: Duration, poll: Duration) -> bool {
    let deadline = Instant::now() + max_wait;
    while Instant::now() < deadline {
        if http_health_ready(port, Duration::from_secs(2)) {
            return true;
        }
        thread::sleep(poll);
    }
    false
}

/// Switch `current` to `new_release` (recording previous) and run `verify`.
/// If `verify` returns `Err`, automatically restores `current` to the previous target and
/// invokes `on_rollback`.
pub fn switch_with_auto_rollback<F, R>(
    layout: &Layout,
    new_release: &Path,
    verify: F,
    on_rollback: R,
) -> Result<(), String>
where
    F: FnOnce() -> Result<(), String>,
    R: FnOnce(&Path) -> Result<(), String>,
{
    let old_current = layout.current_target();
    if let Some(ref prev) = old_current
        && prev != new_release
    {
        atomic_switch_symlink(&layout.previous_link(), prev)
            .map_err(|e| format!("failed to update previous symlink: {e}"))?;
    }
    atomic_switch_symlink(&layout.current_link(), new_release)
        .map_err(|e| format!("failed to switch current symlink: {e}"))?;

    match verify() {
        Ok(()) => Ok(()),
        Err(reason) => {
            if let Some(prev) = old_current {
                let _ = atomic_switch_symlink(&layout.current_link(), &prev);
                let rb_note = match on_rollback(&prev) {
                    Ok(()) => format!("auto-rolled back to {}", prev.display()),
                    Err(rb_err) => {
                        format!(
                            "auto-rolled back symlink to {} (post-rollback warning: {rb_err})",
                            prev.display()
                        )
                    }
                };
                Err(format!("deploy verification failed ({reason}); {rb_note}"))
            } else {
                Err(format!(
                    "deploy verification failed ({reason}); no previous release to roll back to"
                ))
            }
        }
    }
}

/// Outcome of a manual rollback operation.
#[derive(Debug, Clone)]
pub struct RollbackOutcome {
    pub from: PathBuf,
    pub to: PathBuf,
    pub migration_warning: Option<String>,
}

/// Atomically swap `current` back to `previous`, checking whether newer DB migrations exist.
pub fn perform_rollback<F>(layout: &Layout, after_swap: F) -> Result<RollbackOutcome, String>
where
    F: FnOnce() -> Result<(), String>,
{
    let current = layout
        .current_target()
        .ok_or_else(|| "current symlink does not exist".to_string())?;
    let previous = layout
        .previous_target()
        .ok_or_else(|| "previous symlink does not exist; nothing to roll back to".to_string())?;
    if !previous.is_dir() {
        return Err(format!(
            "previous release directory is missing: {}",
            previous.display()
        ));
    }

    let cur_migrations = migration_count(&current);
    let prev_migrations = migration_count(&previous);
    let migration_warning = if cur_migrations > prev_migrations {
        let backup_hint = match latest_backup(&layout.backups_dir()) {
            Some(path) => format!(
                "Latest backup: {}. To restore if needed: scripts/restore {} {}",
                path.display(),
                layout.data_dir().display(),
                path.display()
            ),
            None => format!(
                "No backup zip found in {}; inspect DB compatibility manually.",
                layout.backups_dir().display()
            ),
        };
        Some(format!(
            "WARNING: {} has {cur_migrations} DB migrations vs {} in {}. {backup_hint}",
            current.display(),
            prev_migrations,
            previous.display()
        ))
    } else {
        None
    };

    atomic_switch_symlink(&layout.current_link(), &previous)
        .map_err(|e| format!("failed to restore current symlink: {e}"))?;
    atomic_switch_symlink(&layout.previous_link(), &current)
        .map_err(|e| format!("failed to record previous symlink: {e}"))?;
    after_swap()?;

    Ok(RollbackOutcome {
        from: current,
        to: previous,
        migration_warning,
    })
}

/// Run a child command, returning a descriptive error on non-zero exit.
pub fn run_cmd(program: &str, args: &[&str], cwd: Option<&Path>) -> Result<(), String> {
    let mut cmd = Command::new(program);
    cmd.args(args);
    if let Some(dir) = cwd {
        cmd.current_dir(dir);
    }
    let status = cmd
        .status()
        .map_err(|e| format!("failed to spawn `{program}`: {e}"))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!(
            "`{program} {}` exited with {status}",
            args.join(" ")
        ))
    }
}

/// Run a smoke test against a candidate release on a temporary port using an isolated temp data dir.
pub fn smoke_test_release(release_dir: &Path, smoke_port: u16) -> Result<(), String> {
    let python = release_dir.join(".venv").join("bin").join("python");
    if !python.is_file() {
        return Err(format!("missing venv python at {}", python.display()));
    }
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let temp_data = std::env::temp_dir().join(format!("siro-smoke-{}-{nanos}", std::process::id()));
    fs::create_dir_all(&temp_data).map_err(|e| format!("failed to create smoke temp dir: {e}"))?;

    let mut child = Command::new(&python)
        .args([
            "-c",
            "from siro.services.presentation.gateway import main; main()",
        ])
        .current_dir(release_dir)
        .env("SIRO_HOST", "laptop")
        .env("SIRO_HANDS", "0")
        .env("SIRO_WINDOWS_CONTEXT", "0")
        .env("SIRO_DATA_DIR", &temp_data)
        .env("SIRO_GATEWAY_PORT", smoke_port.to_string())
        .env("SIRO_RUNTIME_PROFILE", "candidate")
        .env("SIRO_OLLAMA_MODEL", "synthetic-smoke")
        .env("SIRO_CONTEXT_TOKEN_BUDGET_ENABLED", "0")
        .env("SIRO_WORKSPACE_ENABLED", "0")
        .env("SIRO_CONTEXT_SUMMARY_ENABLED", "0")
        .env("SIRO_MEMORY_ORGANIZATION_ENABLED", "0")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("failed to spawn smoke gateway: {e}"))?;

    let ok = wait_health_ready(
        smoke_port,
        Duration::from_secs(20),
        Duration::from_millis(250),
    );
    let _ = child.kill();
    let _ = child.wait();
    let _ = fs::remove_dir_all(&temp_data);

    if ok {
        Ok(())
    } else {
        Err(format!(
            "candidate release failed /health/ready smoke check on port {smoke_port}"
        ))
    }
}

/// Recursively copy a directory tree (used to carry over built/LFS model assets across releases).
/// Ensures destination directories and files remain owner-writable during staging even when
/// `src` comes from a read-only previous release.
fn copy_dir_recursive(src: &Path, dst: &Path) -> io::Result<()> {
    fs::create_dir_all(dst)?;
    if let Ok(meta) = fs::metadata(dst) {
        let mode = meta.permissions().mode();
        if mode & 0o200 == 0 {
            let _ = fs::set_permissions(dst, fs::Permissions::from_mode(mode | 0o200));
        }
    }
    for entry in fs::read_dir(src)? {
        let entry = entry?;
        let file_type = entry.file_type()?;
        let from = entry.path();
        let to = dst.join(entry.file_name());
        if file_type.is_dir() {
            copy_dir_recursive(&from, &to)?;
        } else if file_type.is_file() {
            if to.exists()
                && let Ok(meta) = fs::metadata(&to)
            {
                let mode = meta.permissions().mode();
                if mode & 0o200 == 0 {
                    let _ = fs::set_permissions(&to, fs::Permissions::from_mode(mode | 0o200));
                }
            }
            fs::copy(&from, &to)?;
            if let Ok(meta) = fs::metadata(&to) {
                let mode = meta.permissions().mode();
                if mode & 0o200 == 0 {
                    let _ = fs::set_permissions(&to, fs::Permissions::from_mode(mode | 0o200));
                }
            }
        }
    }
    Ok(())
}

/// Recursively strip all write bits (`a-w`) from a deployed release directory (bottom-up so
/// directories are locked after their children). Skips symlinks so external targets are untouched.
pub fn make_release_readonly(root: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(root)?;
    if meta.file_type().is_symlink() {
        return Ok(());
    }
    if meta.is_dir() {
        for entry in fs::read_dir(root)? {
            let entry = entry?;
            make_release_readonly(&entry.path())?;
        }
    }
    let mode = meta.permissions().mode();
    let ro_mode = mode & !0o222;
    if ro_mode != mode {
        fs::set_permissions(root, fs::Permissions::from_mode(ro_mode))?;
    }
    Ok(())
}

/// Recursively restore owner-write bits (`u+w`) top-down so an existing read-only release
/// directory can be refreshed or cleaned up safely. Skips symlinks.
pub fn make_writable_recursive(root: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(root)?;
    if meta.file_type().is_symlink() {
        return Ok(());
    }
    let mode = meta.permissions().mode();
    let rw_mode = mode | 0o200;
    if rw_mode != mode {
        fs::set_permissions(root, fs::Permissions::from_mode(rw_mode))?;
    }
    if meta.is_dir() {
        for entry in fs::read_dir(root)? {
            let entry = entry?;
            make_writable_recursive(&entry.path())?;
        }
    }
    Ok(())
}

/// Carry over `models/vrm-renderer`, `config/body-assets`, and Git-LFS `models/siro-gsv-v3`
/// weights from the previous `current` release when the new release checkout lacks them
/// (or only has LFS pointer stubs).
pub fn preserve_model_assets(layout: &Layout, target_release: &Path) -> io::Result<Vec<String>> {
    let Some(prev) = layout.current_target() else {
        return Ok(Vec::new());
    };
    if prev == target_release || !prev.is_dir() {
        return Ok(Vec::new());
    }
    let mut copied = Vec::new();

    let prev_vrm = prev.join("models").join("vrm-renderer");
    let dst_vrm = target_release.join("models").join("vrm-renderer");
    if prev_vrm.join("index.html").is_file() && !dst_vrm.join("index.html").is_file() {
        copy_dir_recursive(&prev_vrm, &dst_vrm)?;
        copied.push("models/vrm-renderer".to_string());
    }

    let prev_body = prev.join("config").join("body-assets");
    let dst_body = target_release.join("config").join("body-assets");
    if prev_body.is_dir() && !dst_body.join("siro-vrm").join("model.vrm").is_file() {
        copy_dir_recursive(&prev_body, &dst_body)?;
        copied.push("config/body-assets".to_string());
    }

    let prev_gsv = prev.join("models").join("siro-gsv-v3");
    let dst_gsv = target_release.join("models").join("siro-gsv-v3");
    let prev_ckpt_len = fs::metadata(prev_gsv.join("siro_v3-e12.ckpt"))
        .map(|m| m.len())
        .unwrap_or(0);
    let dst_ckpt_len = fs::metadata(dst_gsv.join("siro_v3-e12.ckpt"))
        .map(|m| m.len())
        .unwrap_or(0);
    if prev_ckpt_len >= 1024 && dst_ckpt_len < 1024 {
        copy_dir_recursive(&prev_gsv, &dst_gsv)?;
        copied.push("models/siro-gsv-v3".to_string());
    }

    let prev_shell = prev.join("rust/siro-os/target/release/siro-os-shell");
    let dst_shell = target_release.join("rust/siro-os/target/release/siro-os-shell");
    if prev_shell.is_file() && !dst_shell.is_file() {
        if let Some(parent) = dst_shell.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::copy(&prev_shell, &dst_shell)?;
        if let Ok(meta) = fs::metadata(&dst_shell) {
            let mode = meta.permissions().mode() | 0o755;
            let _ = fs::set_permissions(&dst_shell, fs::Permissions::from_mode(mode));
        }
        copied.push("rust/siro-os/target/release/siro-os-shell".to_string());
    }

    Ok(copied)
}

/// Write optional quiet-hours auto-update systemd user units (disabled by default; tags only).
pub fn write_auto_update_units(
    unit_dir: &Path,
    deploy_bin: &Path,
    base_dir: &Path,
    repo: &str,
    on_calendar: &str,
) -> io::Result<(PathBuf, PathBuf)> {
    fs::create_dir_all(unit_dir)?;
    let service = unit_dir.join("siro-auto-update.service");
    let timer = unit_dir.join("siro-auto-update.timer");
    let service_body = format!(
        "[Unit]\n\
         Description=Check for latest SIRO release tag and deploy (never tracks main)\n\
         After=network-online.target\n\n\
         [Service]\n\
         Type=oneshot\n\
         ExecStart=\"{}\" auto-update --base \"{}\" --repo \"{}\"\n\
         NoNewPrivileges=true\n",
        deploy_bin.display(),
        base_dir.display(),
        repo
    );
    let timer_body = format!(
        "[Unit]\n\
         Description=Quiet-hours SIRO release tag check (23:00-08:00 window)\n\n\
         [Timer]\n\
         OnCalendar={on_calendar}\n\
         RandomizedDelaySec=15m\n\
         Persistent=false\n\
         Unit=siro-auto-update.service\n\n\
         [Install]\n\
         WantedBy=timers.target\n"
    );
    fs::write(&service, service_body)?;
    fs::write(&timer, timer_body)?;
    Ok((service, timer))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    fn temp_layout(name: &str) -> Layout {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "siro-deploy-test-{name}-{}-{nanos}",
            std::process::id()
        ));
        let layout = Layout::new(dir);
        layout.ensure_dirs().unwrap();
        layout
    }

    #[test]
    fn validate_tag_rejects_branches_and_paths() {
        assert!(validate_tag("v0.1.0").is_ok());
        assert!(validate_tag("laptop-2026.12.08").is_ok());
        assert!(validate_tag("main").is_err());
        assert!(validate_tag("HEAD").is_err());
        assert!(validate_tag("../evil").is_err());
        assert!(validate_tag("a/b").is_err());
        assert!(validate_tag("-flag").is_err());
        assert!(validate_tag("").is_err());
    }

    #[test]
    fn auto_rollback_restores_previous_and_leaves_data_untouched() {
        let layout = temp_layout("auto-rb");
        let r1 = layout.release_dir("v0.1.0");
        let r2 = layout.release_dir("v0.2.0-bad");
        fs::create_dir_all(&r1).unwrap();
        fs::create_dir_all(&r2).unwrap();
        let sentinel = layout.data_dir().join("siro.db");
        fs::write(&sentinel, b"owner-memory-intact").unwrap();

        atomic_switch_symlink(&layout.current_link(), &r1).unwrap();

        let mut rolled_back_to = None;
        let result = switch_with_auto_rollback(
            &layout,
            &r2,
            || Err("health check failed".to_string()),
            |prev| {
                rolled_back_to = Some(prev.to_path_buf());
                Ok(())
            },
        );
        assert!(result.is_err());
        assert_eq!(rolled_back_to.as_deref(), Some(r1.as_path()));
        assert_eq!(layout.current_target().as_deref(), Some(r1.as_path()));
        assert_eq!(fs::read(&sentinel).unwrap(), b"owner-memory-intact");

        let _ = fs::remove_dir_all(&layout.base);
    }

    #[test]
    fn manual_rollback_swaps_and_warns_on_newer_migrations() {
        let layout = temp_layout("manual-rb");
        let r1 = layout.release_dir("v0.1.0");
        let r2 = layout.release_dir("v0.2.0");
        let m1 = r1.join("src/siro/persistence/migrations");
        let m2 = r2.join("src/siro/persistence/migrations");
        fs::create_dir_all(&m1).unwrap();
        fs::create_dir_all(&m2).unwrap();
        fs::write(m1.join("001_init.sql"), "-- 1").unwrap();
        fs::write(m2.join("001_init.sql"), "-- 1").unwrap();
        fs::write(m2.join("002_new.sql"), "-- 2").unwrap();
        fs::write(layout.backups_dir().join("20261208-v0.1.0.zip"), b"zip").unwrap();

        atomic_switch_symlink(&layout.previous_link(), &r1).unwrap();
        atomic_switch_symlink(&layout.current_link(), &r2).unwrap();

        let outcome = perform_rollback(&layout, || Ok(())).unwrap();
        assert_eq!(outcome.from, r2);
        assert_eq!(outcome.to, r1);
        assert_eq!(layout.current_target().as_deref(), Some(r1.as_path()));
        let warning = outcome.migration_warning.expect("should warn on migration");
        assert!(warning.contains("2 DB migrations vs 1"));
        assert!(warning.contains("20261208-v0.1.0.zip"));

        let _ = fs::remove_dir_all(&layout.base);
    }

    #[test]
    fn http_health_ready_parses_200_healthy() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            if let Ok((mut conn, _)) = listener.accept() {
                let mut req = [0u8; 512];
                let _ = conn.read(&mut req);
                let _ = conn.write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"state\":\"healthy\"}",
                );
            }
        });
        assert!(http_health_ready(port, Duration::from_secs(2)));
        handle.join().unwrap();
    }

    #[test]
    fn preserve_model_assets_copies_vrm_and_replaces_lfs_pointers() {
        let layout = temp_layout("preserve-models");
        let r1 = layout.release_dir("v0.1.0");
        let r2 = layout.release_dir("v0.2.0");
        fs::create_dir_all(r1.join("models/vrm-renderer")).unwrap();
        fs::write(
            r1.join("models/vrm-renderer/index.html"),
            "<html>vrm</html>",
        )
        .unwrap();
        fs::create_dir_all(r1.join("models/siro-gsv-v3")).unwrap();
        fs::write(
            r1.join("models/siro-gsv-v3/siro_v3-e12.ckpt"),
            vec![1u8; 4096],
        )
        .unwrap();

        fs::create_dir_all(r2.join("models/siro-gsv-v3")).unwrap();
        fs::write(
            r2.join("models/siro-gsv-v3/siro_v3-e12.ckpt"),
            "version https://git-lfs.github.com/spec/v1\n",
        )
        .unwrap();

        atomic_switch_symlink(&layout.current_link(), &r1).unwrap();

        let copied = preserve_model_assets(&layout, &r2).unwrap();
        assert_eq!(copied, vec!["models/vrm-renderer", "models/siro-gsv-v3"]);
        assert!(r2.join("models/vrm-renderer/index.html").is_file());
        assert_eq!(
            fs::metadata(r2.join("models/siro-gsv-v3/siro_v3-e12.ckpt"))
                .unwrap()
                .len(),
            4096
        );

        let _ = fs::remove_dir_all(&layout.base);
    }

    #[test]
    fn verify_tag_in_repo_accepts_existing_tag_and_rejects_missing_tag() {
        let base = temp_layout("verify-tag").base;
        let repo = base.join("origin.git");
        let work = base.join("work");
        fs::create_dir_all(&work).unwrap();
        assert!(
            Command::new("git")
                .args(["init", "--bare", repo.to_str().unwrap()])
                .status()
                .unwrap()
                .success()
        );
        assert!(
            Command::new("git")
                .args(["init"])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );
        assert!(
            Command::new("git")
                .args(["config", "user.email", "t@t"])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );
        assert!(
            Command::new("git")
                .args(["config", "user.name", "t"])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );
        fs::write(work.join("README"), "hi").unwrap();
        assert!(
            Command::new("git")
                .args(["add", "."])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );
        assert!(
            Command::new("git")
                .args(["commit", "-m", "init"])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );
        assert!(
            Command::new("git")
                .args(["tag", "v0.1.99-laptop"])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );
        assert!(
            Command::new("git")
                .args([
                    "push",
                    repo.to_str().unwrap(),
                    "HEAD:refs/heads/main",
                    "refs/tags/v0.1.99-laptop"
                ])
                .current_dir(&work)
                .status()
                .unwrap()
                .success()
        );

        assert!(verify_tag_in_repo(repo.to_str().unwrap(), "v0.1.99-laptop").is_ok());
        assert!(verify_tag_in_repo(repo.to_str().unwrap(), "v0.1.404-laptop").is_err());

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn release_readonly_locks_tree_and_allows_carrying_assets_to_next_release() {
        let layout = temp_layout("readonly-rel");
        let r1 = layout.release_dir("v0.1.0");
        let r2 = layout.release_dir("v0.2.0");
        fs::create_dir_all(r1.join("src")).unwrap();
        fs::write(r1.join("src/app.py"), "print('v1')").unwrap();
        fs::create_dir_all(r1.join("config/body-assets/siro-vrm")).unwrap();
        fs::write(
            r1.join("config/body-assets/siro-vrm/model.vrm"),
            b"vrm-data",
        )
        .unwrap();
        fs::create_dir_all(r1.join("models/vrm-renderer")).unwrap();
        fs::write(r1.join("models/vrm-renderer/index.html"), "<html>ok</html>").unwrap();

        make_release_readonly(&r1).unwrap();
        assert_eq!(
            fs::metadata(r1.join("src/app.py"))
                .unwrap()
                .permissions()
                .mode()
                & 0o222,
            0
        );
        assert_eq!(
            fs::metadata(r1.join("src")).unwrap().permissions().mode() & 0o222,
            0
        );
        assert!(fs::write(r1.join("src/app.py"), "tampered").is_err());
        assert!(fs::write(r1.join("src/new.py"), "injected").is_err());

        // Carrying assets from a read-only previous release into a new release must still succeed.
        fs::create_dir_all(&r2).unwrap();
        atomic_switch_symlink(&layout.current_link(), &r1).unwrap();
        let copied = preserve_model_assets(&layout, &r2).unwrap();
        assert!(copied.contains(&"models/vrm-renderer".to_string()));
        assert!(copied.contains(&"config/body-assets".to_string()));
        assert!(r2.join("config/body-assets/siro-vrm/model.vrm").is_file());

        make_writable_recursive(&r1).unwrap();
        let _ = fs::remove_dir_all(&layout.base);
    }
}
