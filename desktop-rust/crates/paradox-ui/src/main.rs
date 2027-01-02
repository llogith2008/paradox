//! Entrypoint for the full-Rust `paradox-ui` desktop companion.

mod app;
mod control_api;
mod overlay;
mod theme;
mod worker;

use app::{ParadoxApp, ParadoxAppState};

fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    if std::env::args().any(|arg| arg == "--self-test") {
        let _state = ParadoxAppState::new_default();
        let report = paradox_node::run_self_test();
        if report.ok {
            println!(
                "paradox-ui {} ({}/{}) self-test OK ({} checks passed)",
                env!("CARGO_PKG_VERSION"),
                std::env::consts::OS,
                std::env::consts::ARCH,
                report.checks.len()
            );
            std::process::exit(0);
        } else {
            eprintln!("paradox-ui self-test FAILED");
            for check in &report.checks {
                if !check.ok {
                    eprintln!("  [FAIL] {}: {}", check.name, check.detail);
                }
            }
            std::process::exit(1);
        }
    }

    overlay::ensure_dpi_aware();

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("PARADOX — Encrypted Desktop Companion")
            .with_inner_size([980.0, 680.0])
            .with_min_inner_size([720.0, 520.0])
            .with_transparent(true),
        ..Default::default()
    };

    if let Err(err) = eframe::run_native(
        "PARADOX",
        options,
        Box::new(|cc| Ok(Box::new(ParadoxApp::new(cc)))),
    ) {
        eprintln!("paradox-ui error: {err}");
        std::process::exit(1);
    }
}
