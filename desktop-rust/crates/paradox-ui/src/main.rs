//! Entrypoint for the full-Rust `paradox-ui` desktop companion.
//!
//! Launches with zero console/terminal window on Windows (`windows_subsystem = "windows"`),
//! while attaching to the parent console (and writing `self-test.last.txt`) for `--self-test`.

#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod app;
mod control_api;
mod overlay;
mod state;
mod theme;
mod views;
mod worker;
mod worker_voice;

use std::fs;

use app::ParadoxApp;
use paradox_node::agent::default_log_dir;
use state::ParadoxAppState;

#[cfg(target_os = "windows")]
const ATTACH_PARENT_PROCESS: u32 = 0xFFFF_FFFF;

#[cfg(target_os = "windows")]
#[link(name = "kernel32")]
extern "system" {
    fn AttachConsole(dw_process_id: u32) -> i32;
}

fn write_self_test_report(line: &str) {
    let dir = default_log_dir();
    let _ = fs::create_dir_all(&dir);
    let _ = fs::write(dir.join("self-test.last.txt"), format!("{line}\n"));
}

fn main() {
    let is_self_test = std::env::args().any(|arg| arg == "--self-test");

    if is_self_test {
        #[cfg(target_os = "windows")]
        unsafe {
            let _ = AttachConsole(ATTACH_PARENT_PROCESS);
        }
        let _state = ParadoxAppState::new_default();
        let report = paradox_node::run_self_test();
        if report.ok {
            let line = format!(
                "paradox-ui {} ({}/{}) self-test OK ({} checks passed)",
                env!("CARGO_PKG_VERSION"),
                std::env::consts::OS,
                std::env::consts::ARCH,
                report.checks.len()
            );
            write_self_test_report(&line);
            println!("{line}");
            std::process::exit(0);
        } else {
            let mut details = vec!["paradox-ui self-test FAILED".to_string()];
            for check in &report.checks {
                if !check.ok {
                    details.push(format!("  [FAIL] {}: {}", check.name, check.detail));
                }
            }
            let summary = details.join("\n");
            write_self_test_report(&summary);
            eprintln!("{summary}");
            std::process::exit(1);
        }
    }

    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    overlay::ensure_dpi_aware();

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("Paradox")
            .with_inner_size([1060.0, 720.0])
            .with_min_inner_size([720.0, 520.0])
            .with_transparent(true),
        ..Default::default()
    };

    if let Err(err) = eframe::run_native(
        "PARADOX",
        options,
        Box::new(|cc| Ok(Box::new(ParadoxApp::new(cc)))),
    ) {
        let dir = default_log_dir();
        let _ = fs::create_dir_all(&dir);
        let _ = fs::write(dir.join("ui-launch-error.txt"), format!("{err}\n"));
        eprintln!("paradox-ui error: {err}");
        std::process::exit(1);
    }
}
