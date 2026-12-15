use siro_companion::config::CompanionConfig;
use siro_companion::telemetry::{TelemetryReport, load_records};
use std::env;
use std::path::PathBuf;
use std::process::ExitCode;

fn main() -> ExitCode {
    let mut path_override: Option<PathBuf> = None;
    let mut config_path = PathBuf::from("config/companion.yaml");
    let mut json_mode = false;

    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--path" => {
                if let Some(p) = args.next() {
                    path_override = Some(PathBuf::from(p));
                }
            }
            "--config" => {
                if let Some(c) = args.next() {
                    config_path = PathBuf::from(c);
                }
            }
            "--json" => json_mode = true,
            "-h" | "--help" => {
                println!(
                    "Usage: siro-telemetry-report [--path logs/telemetry.jsonl] [--config config/companion.yaml] [--json]"
                );
                return ExitCode::SUCCESS;
            }
            other => {
                eprintln!("unknown argument: {other}");
                return ExitCode::FAILURE;
            }
        }
    }

    let (log_path, min_samples, buckets) = match CompanionConfig::from_file(&config_path) {
        Ok(cfg) => (
            path_override.unwrap_or_else(|| PathBuf::from(cfg.telemetry.log_path)),
            cfg.telemetry.min_reliable_samples,
            cfg.telemetry.age_buckets_minutes,
        ),
        Err(_) => (
            path_override.unwrap_or_else(|| PathBuf::from("logs/telemetry.jsonl")),
            20,
            vec![15.0, 30.0, 45.0, 60.0],
        ),
    };

    let records = match load_records(&log_path) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::FAILURE;
        }
    };

    let report = TelemetryReport::from_records(&records, min_samples, &buckets);
    if json_mode {
        match serde_json::to_string_pretty(&report) {
            Ok(s) => println!("{s}"),
            Err(e) => {
                eprintln!("error serializing json: {e}");
                return ExitCode::FAILURE;
            }
        }
    } else {
        print!("{}", report.format_human());
    }
    ExitCode::SUCCESS
}
