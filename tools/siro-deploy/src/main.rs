//! `siro-deploy`: lightweight Rust CLI for deploying tagged SIRO releases,
//! managing systemd user units, and rolling back on the 24/7 Ubuntu laptop host.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use siro_deploy::{
    Layout, http_health_ready, latest_backup, make_release_readonly, make_writable_recursive,
    perform_rollback, preserve_model_assets, run_cmd, smoke_test_release,
    switch_with_auto_rollback, validate_tag, verify_tag_in_repo, wait_health_ready,
    write_auto_update_units,
};

fn default_base() -> PathBuf {
    if let Ok(configured) = env::var("SIRO_LAPTOP_ROOT")
        && !configured.trim().is_empty()
    {
        return PathBuf::from(configured);
    }
    let home = env::var("HOME").unwrap_or_else(|_| "/home/siro".to_string());
    PathBuf::from(home).join("siro")
}

fn default_unit_dir() -> PathBuf {
    if let Ok(xdg) = env::var("XDG_CONFIG_HOME")
        && !xdg.trim().is_empty()
    {
        return PathBuf::from(xdg).join("systemd").join("user");
    }
    let home = env::var("HOME").unwrap_or_else(|_| "/home/siro".to_string());
    PathBuf::from(home)
        .join(".config")
        .join("systemd")
        .join("user")
}

fn parse_u16_arg(value: &str, name: &str) -> Result<u16, String> {
    value
        .parse::<u16>()
        .map_err(|_| format!("invalid port for {name}: '{value}'"))
}

fn epoch_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn checkout_tag(repo: &str, tag: &str, dest: &Path) -> Result<(), String> {
    if dest.exists() {
        make_writable_recursive(dest)
            .map_err(|e| format!("failed to unlock existing release {}: {e}", dest.display()))?;
        run_cmd("git", &["fetch", "--tags", "--force", "origin"], Some(dest))?;
        run_cmd("git", &["checkout", "--detach", tag], Some(dest))?;
    } else {
        let dest_str = dest.to_string_lossy();
        run_cmd(
            "git",
            &[
                "clone",
                "--branch",
                tag,
                "--depth",
                "1",
                repo,
                dest_str.as_ref(),
            ],
            None,
        )?;
    }
    Ok(())
}

fn backup_before_deploy(layout: &Layout) -> Result<(), String> {
    let db = layout.data_dir().join("siro.db");
    if !db.is_file() {
        return Ok(());
    }
    let stamp = epoch_secs();
    let prev_name = layout
        .current_target()
        .and_then(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
        .unwrap_or_else(|| "predeploy".to_string());
    let dest = layout
        .backups_dir()
        .join(format!("{stamp}-{prev_name}.zip"));

    if let Some(current) = layout.current_target() {
        let config_json = layout.config_dir().join("config.json");
        let venv_siro = current.join(".venv").join("bin").join("siro");
        let backup_script = current.join("scripts").join("backup");
        let data_s = layout.data_dir().to_string_lossy().into_owned();
        let dest_s = dest.to_string_lossy().into_owned();
        if venv_siro.is_file() && config_json.is_file() {
            let cfg_s = config_json.to_string_lossy().into_owned();
            let bin_s = venv_siro.to_string_lossy().into_owned();
            run_cmd(
                &bin_s,
                &["backup", "--data", &data_s, "--config", &cfg_s, &dest_s],
                Some(&current),
            )?;
            println!("Backed up DB via .venv/bin/siro -> {}", dest.display());
            return Ok(());
        }
        if backup_script.is_file() && config_json.is_file() {
            let cfg_s = config_json.to_string_lossy().into_owned();
            let script_s = backup_script.to_string_lossy().into_owned();
            run_cmd(&script_s, &[&data_s, &dest_s, &cfg_s], Some(&current))?;
            println!("Backed up DB via scripts/backup -> {}", dest.display());
            return Ok(());
        }
    }

    let raw_backup = layout.backups_dir().join(format!("{stamp}-{prev_name}.db"));
    fs::copy(&db, &raw_backup).map_err(|e| format!("failed to copy DB backup: {e}"))?;
    println!("Backed up raw DB -> {}", raw_backup.display());
    Ok(())
}

/// Rust sources that `target/debug/siro-runtime` is built from.
const RUNTIME_SOURCES: &[&str] = &["runtime", "Cargo.toml", "Cargo.lock", "rust-toolchain.toml"];

fn git_head(dir: &Path) -> Option<String> {
    let out = Command::new("git")
        .args(["rev-parse", "HEAD"])
        .current_dir(dir)
        .output()
        .ok()?;
    out.status
        .success()
        .then(|| String::from_utf8_lossy(&out.stdout).trim().to_string())
}

/// Without cargo (the `siro` account has none), reuse the current release's runtime binary,
/// but only when git proves the runtime sources did not change between the two releases.
fn reuse_runtime(release_dir: &Path, current: Option<&Path>) -> Result<(), String> {
    let current = current.ok_or("cargo not found and there is no current release to reuse")?;
    let binary = current.join("target").join("debug").join("siro-runtime");
    if !binary.is_file() {
        return Err(format!(
            "cargo not found and {} is missing",
            binary.display()
        ));
    }
    let old = git_head(current).ok_or("cannot read the current release's git HEAD")?;
    let mut args = vec!["diff", "--quiet", old.as_str(), "HEAD", "--"];
    args.extend_from_slice(RUNTIME_SOURCES);
    let unchanged = Command::new("git")
        .args(&args)
        .current_dir(release_dir)
        .status()
        .map(|s| s.success())
        .unwrap_or(false);
    if !unchanged {
        return Err(
            "cargo not found and the runtime sources changed; install cargo for this account"
                .to_string(),
        );
    }
    let dest_dir = release_dir.join("target").join("debug");
    fs::create_dir_all(&dest_dir)
        .map_err(|e| format!("failed to create {}: {e}", dest_dir.display()))?;
    fs::copy(&binary, dest_dir.join("siro-runtime"))
        .map_err(|e| format!("failed to copy runtime binary: {e}"))?;
    println!(
        "cargo not found; runtime sources unchanged, reused {}",
        binary.display()
    );
    Ok(())
}

fn install_cached_wheels(layout: &Layout, release_dir: &Path) -> Result<(), String> {
    let wheels_dir = layout.wheels_dir();
    let Ok(entries) = fs::read_dir(&wheels_dir) else {
        return Ok(());
    };
    let mut wheels: Vec<PathBuf> = entries
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| p.is_file() && p.extension().is_some_and(|ext| ext == "whl"))
        .collect();
    wheels.sort();
    if wheels.is_empty() {
        return Ok(());
    }
    let py = release_dir.join(".venv").join("bin").join("python");
    if !py.is_file() {
        return Ok(());
    }
    let py_s = py.to_string_lossy().into_owned();
    for whl in wheels {
        let whl_s = whl.to_string_lossy().into_owned();
        run_cmd(
            "uv",
            &["pip", "install", "--python", &py_s, &whl_s],
            Some(release_dir),
        )?;
        println!("Installed cached wheel {}", whl.display());
    }
    Ok(())
}

fn build_release(
    layout: &Layout,
    release_dir: &Path,
    current: Option<&Path>,
) -> Result<(), String> {
    run_cmd("uv", &["sync", "--locked", "--no-dev"], Some(release_dir))?;
    install_cached_wheels(layout, release_dir)?;
    if release_dir.join("Cargo.toml").is_file() {
        if Command::new("cargo").arg("--version").output().is_ok() {
            run_cmd(
                "cargo",
                &["build", "--locked", "-p", "siro-runtime"],
                Some(release_dir),
            )?;
        } else {
            reuse_runtime(release_dir, current)?;
        }
    }
    let vrm_index = release_dir
        .join("models")
        .join("vrm-renderer")
        .join("index.html");
    let vrm_script = release_dir.join("scripts").join("prepare_vrm_renderer.py");
    if !vrm_index.is_file()
        && vrm_script.is_file()
        && Command::new("npm").arg("--version").output().is_ok()
    {
        let _ = run_cmd(
            "uv",
            &[
                "run",
                "--no-sync",
                "python",
                "scripts/prepare_vrm_renderer.py",
            ],
            Some(release_dir),
        );
    }
    Ok(())
}

fn restart_service_and_wait(port: u16) -> Result<(), String> {
    run_cmd("systemctl", &["--user", "daemon-reload"], None)?;
    run_cmd(
        "systemctl",
        &["--user", "restart", "siro-gateway.service"],
        None,
    )?;
    if wait_health_ready(port, Duration::from_secs(30), Duration::from_millis(500)) {
        Ok(())
    } else {
        Err(format!(
            "siro-gateway.service did not report /health/ready healthy on port {port} within 30s"
        ))
    }
}

fn cmd_deploy(args: &[String]) -> Result<(), String> {
    if args.is_empty() {
        return Err("usage: siro-deploy deploy <tag> [--base DIR] [--repo URL] [--port 8000] [--smoke-port 18765] [--no-systemd] [--skip-build] [--skip-smoke]".to_string());
    }
    let tag = &args[0];
    validate_tag(tag)?;

    let mut base = default_base();
    let mut repo = env::var("SIRO_DEPLOY_REPO").unwrap_or_else(|_| {
        if Path::new("/srv/siro.git").exists() {
            "/srv/siro.git".to_string()
        } else {
            "https://github.com/pigon2233/SiroV2.git".to_string()
        }
    });
    let mut port: u16 = 8000;
    let mut smoke_port: u16 = 18765;
    let mut use_systemd = true;
    let mut skip_build = false;
    let mut skip_smoke = false;
    let mut lock_readonly = true;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--base" if i + 1 < args.len() => {
                base = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--repo" if i + 1 < args.len() => {
                repo = args[i + 1].clone();
                i += 2;
            }
            "--port" if i + 1 < args.len() => {
                port = parse_u16_arg(&args[i + 1], "--port")?;
                i += 2;
            }
            "--smoke-port" if i + 1 < args.len() => {
                smoke_port = parse_u16_arg(&args[i + 1], "--smoke-port")?;
                i += 2;
            }
            "--no-systemd" => {
                use_systemd = false;
                i += 1;
            }
            "--skip-build" => {
                skip_build = true;
                i += 1;
            }
            "--skip-smoke" => {
                skip_smoke = true;
                i += 1;
            }
            "--writable" => {
                lock_readonly = false;
                i += 1;
            }
            other => return Err(format!("unknown argument for deploy: '{other}'")),
        }
    }

    let layout = Layout::new(base);
    layout
        .ensure_dirs()
        .map_err(|e| format!("failed to prepare layout dirs: {e}"))?;

    let target_release = layout.release_dir(tag);
    verify_tag_in_repo(&repo, tag)?;
    println!("Deploying tag '{tag}' -> {}", target_release.display());
    checkout_tag(&repo, tag, &target_release)?;
    match preserve_model_assets(&layout, &target_release) {
        Ok(copied) if !copied.is_empty() => {
            println!(
                "Carried over model assets from current: {}",
                copied.join(", ")
            );
        }
        Ok(_) => {}
        Err(err) => eprintln!("warning: could not carry over model assets: {err}"),
    }
    // The backup needs the data directory to itself, and a running gateway holds it
    // (`data_in_use`). Stop it first; until the switch, any failure starts the old one again.
    let stopped = use_systemd && layout.current_target().is_some();
    if stopped {
        run_cmd(
            "systemctl",
            &["--user", "stop", "siro-gateway.service"],
            None,
        )?;
    }
    let prepared = (|| -> Result<(), String> {
        backup_before_deploy(&layout)?;
        if !skip_build {
            build_release(&layout, &target_release, layout.current_target().as_deref())?;
        }
        if lock_readonly {
            make_release_readonly(&target_release).map_err(|e| {
                format!(
                    "failed to lock release {} read-only: {e}",
                    target_release.display()
                )
            })?;
            println!("Locked release read-only: {}", target_release.display());
        }
        if !skip_smoke {
            println!("Running smoke check on temporary port {smoke_port}...");
            smoke_test_release(&target_release, smoke_port)?;
            println!("Smoke check passed.");
        }
        Ok(())
    })();
    if let Err(reason) = prepared {
        if stopped {
            let restart = run_cmd(
                "systemctl",
                &["--user", "start", "siro-gateway.service"],
                None,
            );
            return Err(match restart {
                Ok(()) => format!("{reason} (old release restarted)"),
                Err(e) => format!("{reason} (restarting the old release also failed: {e})"),
            });
        }
        return Err(reason);
    }

    switch_with_auto_rollback(
        &layout,
        &target_release,
        || {
            if use_systemd {
                restart_service_and_wait(port)
            } else {
                Ok(())
            }
        },
        |_prev| {
            if use_systemd {
                restart_service_and_wait(port)
            } else {
                Ok(())
            }
        },
    )?;

    println!("Deploy complete: current -> {}", target_release.display());
    Ok(())
}

fn cmd_rollback(args: &[String]) -> Result<(), String> {
    let mut base = default_base();
    let mut port: u16 = 8000;
    let mut use_systemd = true;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--base" if i + 1 < args.len() => {
                base = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--port" if i + 1 < args.len() => {
                port = parse_u16_arg(&args[i + 1], "--port")?;
                i += 2;
            }
            "--no-systemd" => {
                use_systemd = false;
                i += 1;
            }
            other => return Err(format!("unknown argument for rollback: '{other}'")),
        }
    }

    let layout = Layout::new(base);
    let outcome = perform_rollback(&layout, || {
        if use_systemd {
            restart_service_and_wait(port)
        } else {
            Ok(())
        }
    })?;

    if let Some(warn) = outcome.migration_warning {
        eprintln!("{warn}");
    }
    println!(
        "Rolled back: {} -> {}",
        outcome.from.display(),
        outcome.to.display()
    );
    Ok(())
}

fn cmd_install_service(args: &[String]) -> Result<(), String> {
    let mut base = default_base();
    let mut unit_dir = default_unit_dir();
    let mut port: u16 = 8000;
    let mut claude_bin: Option<PathBuf> = None;
    let mut enable = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--base" if i + 1 < args.len() => {
                base = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--unit-dir" if i + 1 < args.len() => {
                unit_dir = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--port" if i + 1 < args.len() => {
                port = parse_u16_arg(&args[i + 1], "--port")?;
                i += 2;
            }
            "--claude-bin" if i + 1 < args.len() => {
                claude_bin = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--enable" => {
                enable = true;
                i += 1;
            }
            other => return Err(format!("unknown argument for install-service: '{other}'")),
        }
    }

    let layout = Layout::new(base);
    layout
        .ensure_dirs()
        .map_err(|e| format!("failed to prepare layout dirs: {e}"))?;
    let current = layout.current_link();
    let py = current.join(".venv").join("bin").join("python");
    if !py.is_file() {
        return Err(format!(
            "current release venv missing at {} (deploy a tag first)",
            py.display()
        ));
    }

    let claude_arg = claude_bin
        .map(|p| format!("Path({:?})", p.to_string_lossy()))
        .unwrap_or_else(|| "None".to_string());
    let script = format!(
        "from pathlib import Path; from siro.operations import install_user_service, enable_user_service; \
         res = install_user_service(Path({current:?}), unit_dir=Path({unit:?}), config_dir=Path({cfg:?}), \
         data_dir=Path({data:?}), log_dir=Path({log:?}), port={port}, resolve_root=False, \
         host_profile='laptop', claude_bin={claude}, env_file=Path({env_file:?})); \
         print(res.unit); \
         enable_user_service() if {enable} else None",
        current = current.to_string_lossy(),
        unit = unit_dir.to_string_lossy(),
        cfg = layout.config_dir().to_string_lossy(),
        data = layout.data_dir().to_string_lossy(),
        log = layout.logs_dir().to_string_lossy(),
        port = port,
        claude = claude_arg,
        env_file = layout.env_local_file().to_string_lossy(),
        enable = if enable { "True" } else { "False" },
    );
    let py_s = py.to_string_lossy().into_owned();
    run_cmd(&py_s, &["-c", &script], Some(&current))
}

fn cmd_install_auto_update(args: &[String]) -> Result<(), String> {
    let mut base = default_base();
    let mut unit_dir = default_unit_dir();
    let mut repo = env::var("SIRO_DEPLOY_REPO")
        .unwrap_or_else(|_| "https://github.com/pigon2233/SiroV2.git".to_string());
    let mut on_calendar = "*-*-* 03:00:00".to_string();

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--base" if i + 1 < args.len() => {
                base = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--unit-dir" if i + 1 < args.len() => {
                unit_dir = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--repo" if i + 1 < args.len() => {
                repo = args[i + 1].clone();
                i += 2;
            }
            "--on-calendar" if i + 1 < args.len() => {
                on_calendar = args[i + 1].clone();
                i += 2;
            }
            other => {
                return Err(format!(
                    "unknown argument for install-auto-update: '{other}'"
                ));
            }
        }
    }

    let exe = env::current_exe().map_err(|e| format!("cannot locate current executable: {e}"))?;
    let (svc, timer) = write_auto_update_units(&unit_dir, &exe, &base, &repo, &on_calendar)
        .map_err(|e| format!("failed to write auto-update units: {e}"))?;
    println!(
        "Wrote {} and {} (disabled by default).",
        svc.display(),
        timer.display()
    );
    println!("To enable quiet-hours tag updates later:");
    println!(
        "  systemctl --user daemon-reload && systemctl --user enable --now siro-auto-update.timer"
    );
    Ok(())
}

fn cmd_status(args: &[String]) -> Result<(), String> {
    let mut base = default_base();
    let mut port: u16 = 8000;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--base" if i + 1 < args.len() => {
                base = PathBuf::from(&args[i + 1]);
                i += 2;
            }
            "--port" if i + 1 < args.len() => {
                port = parse_u16_arg(&args[i + 1], "--port")?;
                i += 2;
            }
            other => return Err(format!("unknown argument for status: '{other}'")),
        }
    }
    let layout = Layout::new(base);
    println!("base:          {}", layout.base.display());
    println!(
        "current:       {}",
        layout
            .current_target()
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| "<unset>".to_string())
    );
    println!(
        "previous:      {}",
        layout
            .previous_target()
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| "<unset>".to_string())
    );
    println!("data_dir:      {}", layout.data_dir().display());
    println!(
        "latest_backup: {}",
        latest_backup(&layout.backups_dir())
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| "<none>".to_string())
    );
    let healthy = http_health_ready(port, Duration::from_secs(2));
    println!(
        "health_ready:  {} (port {port})",
        if healthy { "healthy" } else { "unreachable" }
    );
    Ok(())
}

fn print_usage() {
    eprintln!(
        "siro-deploy - SIRO laptop release deployer & rollback manager (Rust)\n\n\
         Commands:\n  \
           deploy <tag> [--base DIR] [--repo URL] [--port 8000] [--smoke-port 18765] [--no-systemd] [--skip-build] [--skip-smoke]\n  \
           rollback [--base DIR] [--port 8000] [--no-systemd]\n  \
           install-service [--base DIR] [--unit-dir DIR] [--port 8000] [--claude-bin PATH] [--enable]\n  \
           install-auto-update [--base DIR] [--unit-dir DIR] [--repo URL] [--on-calendar EXPR]\n  \
           status [--base DIR] [--port 8000]"
    );
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help" | "help") {
        print_usage();
        return ExitCode::SUCCESS;
    }
    let res = match args[0].as_str() {
        "deploy" => cmd_deploy(&args[1..]),
        "rollback" => cmd_rollback(&args[1..]),
        "install-service" => cmd_install_service(&args[1..]),
        "install-auto-update" => cmd_install_auto_update(&args[1..]),
        "status" => cmd_status(&args[1..]),
        other => Err(format!("unknown subcommand '{other}'")),
    };
    match res {
        Ok(()) => ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("error: {msg}");
            ExitCode::FAILURE
        }
    }
}
