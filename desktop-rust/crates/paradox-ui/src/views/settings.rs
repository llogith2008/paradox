//! Settings: Command Policy, isolated Diagnostics drawer, optional Remote Cloud VM & Devices.

use egui::{Align, Color32, CornerRadius, Frame, Layout, Margin, RichText, ScrollArea, Stroke};
use paradox_node::agent::CommandPolicyMode;

use crate::state::{ConnState, LogLevel, ParadoxAppState};
use crate::theme::ThemePalette;
use crate::views::{banner, pill, short_fp};
use crate::worker::UiCommand;

pub fn render_settings_tab(
    ui: &mut egui::Ui,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> Option<UiCommand> {
    let mut cmd = None;
    ScrollArea::vertical().show(ui, |ui| {
        ui.heading(RichText::new("Settings & Diagnostics").color(p.text));
        ui.add_space(6.0);

        // 1. Command Policy
        Frame::new()
            .fill(p.surface)
            .stroke(Stroke::new(1.0_f32, p.border))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                ui.label(RichText::new("Command Policy").strong().color(p.text));
                ui.label(
                    RichText::new("Destructive disk/boot/pipe-to-shell commands stay hard-blocked in every mode.")
                        .small()
                        .color(p.muted),
                );
                ui.add_space(6.0);
                ui.horizontal_wrapped(|ui| {
                    for mode in [
                        CommandPolicyMode::AutonomousSafe,
                        CommandPolicyMode::ConfirmMutating,
                        CommandPolicyMode::TrustedSession,
                    ] {
                        let active = state.policy_mode == mode;
                        let btn = egui::Button::new(
                            RichText::new(mode.label())
                                .small()
                                .strong()
                                .color(if active { Color32::WHITE } else { p.muted }),
                        )
                        .fill(if active { p.accent } else { p.elevated })
                        .corner_radius(CornerRadius::same(8));
                        if ui.add(btn).clicked() {
                            state.policy_mode = mode;
                            cmd = Some(UiCommand::SetCommandPolicyMode(mode));
                        }
                    }
                });
            });

        ui.add_space(10.0);

        // 2. Isolated Diagnostics Log (never shown inside Chat or Floating Orb)
        Frame::new()
            .fill(p.surface)
            .stroke(Stroke::new(1.0_f32, p.border))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(RichText::new("Diagnostics Log (isolated from Chat)").strong().color(p.text));
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui.small_button("Open Logs Folder").clicked() {
                            cmd = Some(UiCommand::OpenLogsFolder);
                        }
                        if ui.small_button("Clear").clicked() {
                            state.diag_events.clear();
                        }
                    });
                });
                ui.add_space(4.0);
                Frame::new()
                    .fill(p.bg)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(8))
                    .inner_margin(Margin::same(8))
                    .show(ui, |ui| {
                        ScrollArea::vertical()
                            .id_salt("diag_scroll")
                            .max_height(180.0)
                            .stick_to_bottom(true)
                            .show(ui, |ui| {
                                ui.set_width(ui.available_width());
                                if state.diag_events.is_empty() {
                                    ui.label(RichText::new("No diagnostic events yet.").small().color(p.muted));
                                }
                                for ev in &state.diag_events {
                                    let c = match ev.level {
                                        LogLevel::Info => p.accent,
                                        LogLevel::Success => p.ok,
                                        LogLevel::Warn => p.warn,
                                        LogLevel::Error => p.danger,
                                    };
                                    ui.horizontal_wrapped(|ui| {
                                        ui.label(RichText::new(&ev.ts).small().monospace().color(p.muted));
                                        ui.label(RichText::new(ev.tag).small().strong().color(c));
                                        ui.label(RichText::new(&ev.text).small().monospace().color(p.text));
                                    });
                                }
                            });
                    });
            });

        ui.add_space(10.0);

        // 3. Optional Remote Cloud VM plugin (OFF by default)
        Frame::new()
            .fill(p.surface)
            .stroke(Stroke::new(1.0_f32, p.border))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                let mut enabled = state.remote_plugin_enabled;
                if ui
                    .checkbox(
                        &mut enabled,
                        RichText::new("Enable Remote Cloud VM Plugin (optional sleep/mobile relay)")
                            .strong(),
                    )
                    .changed()
                {
                    state.remote_plugin_enabled = enabled;
                    cmd = Some(UiCommand::SetRemotePluginEnabled(enabled));
                }
                if !state.remote_plugin_enabled {
                    ui.label(
                        RichText::new("Running 100% locally — no cloud VM required.")
                            .small()
                            .color(p.muted),
                    );
                } else if let Some(prof) = &state.profile {
                    ui.add_space(6.0);
                    ui.label(RichText::new(format!("Connected device: {} ({})", prof.device_name, short_fp(&prof.server_fingerprint))).small().monospace().color(p.text));
                    ui.horizontal(|ui| {
                        if state.conn_state != ConnState::Disconnected && ui.button("Disconnect").clicked() {
                            cmd = Some(UiCommand::DisconnectNode);
                        }
                        if ui.add(egui::Button::new(RichText::new("Logout").color(Color32::WHITE)).fill(p.danger)).clicked() {
                            cmd = Some(UiCommand::Logout);
                        }
                    });
                } else {
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        ui.add(egui::TextEdit::singleline(&mut state.username).desired_width(130.0).hint_text("Username"));
                        ui.add(egui::TextEdit::singleline(&mut state.password).password(true).desired_width(150.0).hint_text("Password"));
                        let ok = !state.auth_busy && !state.username.trim().is_empty() && !state.password.is_empty();
                        if ui.add_enabled(ok, egui::Button::new("Connect VM")).clicked() {
                            state.auth_busy = true;
                            cmd = Some(UiCommand::Authenticate {
                                url: state.server_url.trim().to_string(),
                                username: state.username.trim().to_string(),
                                password: state.password.clone(),
                                totp_code: String::new(),
                                vault_passphrase: state.password.clone(),
                                vault_path: state.vault_path.clone(),
                                bootstrap: false,
                                pinned_pub_b64: String::new(),
                                expected_fingerprint: String::new(),
                                device_name: state.device_name.trim().to_string(),
                            });
                        }
                    });
                    if let Some(err) = &state.auth_error {
                        ui.add_space(4.0);
                        banner(ui, p.danger_soft, p.danger, err);
                    }
                }
            });

        if state.remote_plugin_enabled && !state.devices.is_empty() {
            ui.add_space(10.0);
            ui.label(RichText::new("PAIRED DEVICES").small().strong().color(p.muted));
            for dev in &state.devices {
                Frame::new()
                    .fill(p.surface)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(8))
                    .inner_margin(Margin::same(8))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new(&dev.device_name).strong().color(p.text));
                            ui.label(RichText::new(short_fp(&dev.fingerprint)).small().monospace().color(p.muted));
                            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                if dev.revoked {
                                    pill(ui, p.danger_soft, p.danger, "REVOKED");
                                } else if ui.small_button("Revoke").clicked() {
                                    cmd = Some(UiCommand::RevokeDevice {
                                        device_id: dev.device_id.clone(),
                                    });
                                }
                            });
                        });
                    });
            }
        }
    });
    cmd
}
