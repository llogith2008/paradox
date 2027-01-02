//! Zero-passphrase OS-bound Model Configuration & Offline Voice status tab.

use std::path::PathBuf;

use egui::{Color32, CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke};
use paradox_node::agent::{
    validate_model_url, ModelEndpointConfig, ProviderKind, TinyAsrPack,
};

use crate::state::ParadoxAppState;
use crate::theme::ThemePalette;
use crate::views::{banner, pill};
use crate::worker::UiCommand;

pub fn render_models_tab(
    ui: &mut egui::Ui,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> Option<UiCommand> {
    let mut cmd: Option<UiCommand> = None;

    ScrollArea::vertical().show(ui, |ui| {
        ui.horizontal(|ui| {
            ui.heading(RichText::new("Models").color(p.text));
            if state.models_ready {
                pill(ui, p.ok_soft, p.ok, "Auto-loaded (OS protected)");
            } else {
                pill(ui, p.warn_soft, p.warn, "Not configured");
            }
        });
        ui.label(
            RichText::new("Keys are encrypted automatically with your OS login (Windows DPAPI / Linux 0600 key) — no vault passphrase required.")
                .small()
                .color(p.muted),
        );
        ui.add_space(6.0);

        ui.horizontal(|ui| {
            let save_btn = egui::Button::new(RichText::new("Save Models").strong().color(Color32::WHITE))
                .fill(p.accent)
                .corner_radius(CornerRadius::same(8));
            if ui.add(save_btn).clicked() {
                match state.validate_models_before_save() {
                    Ok(()) => {
                        cmd = Some(UiCommand::SaveOsModels {
                            path: state.os_models_path.clone(),
                            config: state.model_cfg.clone(),
                        });
                    }
                    Err(err) => {
                        state.models_status = Some((true, err));
                    }
                }
            }
            if ui
                .button(if state.show_import_panel {
                    "Hide Import"
                } else {
                    "Import .env / legacy vault"
                })
                .clicked()
            {
                state.show_import_panel = !state.show_import_panel;
            }
        });

        if let Some((is_err, msg)) = &state.models_status {
            ui.add_space(6.0);
            banner(
                ui,
                if *is_err { p.danger_soft } else { p.ok_soft },
                if *is_err { p.danger } else { p.ok },
                msg,
            );
        }

        if state.show_import_panel {
            ui.add_space(8.0);
            Frame::new()
                .fill(p.surface)
                .stroke(Stroke::new(1.0_f32, p.border_strong))
                .corner_radius(CornerRadius::same(12))
                .inner_margin(Margin::same(12))
                .show(ui, |ui| {
                    ui.label(RichText::new("One-time Import Helpers").strong().color(p.text));
                    ui.add_space(4.0);
                    ui.horizontal(|ui| {
                        ui.label(RichText::new(".env path").small().color(p.muted));
                        ui.add(
                            egui::TextEdit::singleline(&mut state.env_import_path)
                                .desired_width(300.0)
                                .hint_text("C:\\path\\to\\.env"),
                        );
                        if ui.button("Import .env").clicked() && !state.env_import_path.trim().is_empty() {
                            cmd = Some(UiCommand::ImportEnvModels {
                                env_path: PathBuf::from(state.env_import_path.trim()),
                                out_path: state.os_models_path.clone(),
                            });
                        }
                    });
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        ui.label(RichText::new("Legacy vault passphrase").small().color(p.muted));
                        ui.add(
                            egui::TextEdit::singleline(&mut state.legacy_vault_passphrase)
                                .password(true)
                                .desired_width(180.0)
                                .hint_text("One-time migrate"),
                        );
                        let can_mig = !state.legacy_vault_passphrase.is_empty()
                            && state.legacy_vault_path.exists();
                        if ui.add_enabled(can_mig, egui::Button::new("Migrate")).clicked() {
                            cmd = Some(UiCommand::ImportLegacyVault {
                                vault_path: state.legacy_vault_path.clone(),
                                passphrase: state.legacy_vault_passphrase.clone(),
                                out_path: state.os_models_path.clone(),
                            });
                        }
                    });
                });
        }

        ui.add_space(10.0);

        // Offline voice status card (TinyASR STT + Piper EN + Piper-TA Tamil sidecar)
        Frame::new()
            .fill(p.surface)
            .stroke(Stroke::new(1.0_f32, p.border))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                let stt_ok = state.tinyasr_status.as_ref().map(|s| s.installed).unwrap_or(false);
                let en_ok = state.tts_status.as_ref().map(|s| s.en_voice_ready).unwrap_or(false);
                let ta_ok = state.tts_status.as_ref().map(|s| s.ta_sidecar_ready).unwrap_or(false);
                ui.horizontal_wrapped(|ui| {
                    ui.label(RichText::new("Offline Voice (100% local)").strong().color(p.text));
                    pill(
                        ui,
                        if stt_ok { p.ok_soft } else { p.warn_soft },
                        if stt_ok { p.ok } else { p.warn },
                        if stt_ok { "TinyASR STT Ready" } else { "TinyASR Missing" },
                    );
                    pill(
                        ui,
                        if en_ok { p.ok_soft } else { p.warn_soft },
                        if en_ok { p.ok } else { p.warn },
                        if en_ok { "Piper EN Ready" } else { "EN Fallback" },
                    );
                    pill(
                        ui,
                        if ta_ok { p.ok_soft } else { p.warn_soft },
                        if ta_ok { p.ok } else { p.warn },
                        if ta_ok { "Piper-TA Ready" } else { "TA Fallback" },
                    );
                });
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    let prev_pack = state.tinyasr_pack;
                    egui::ComboBox::from_id_salt("v1_tinyasr_pack")
                        .selected_text(state.tinyasr_pack.label())
                        .show_ui(ui, |ui| {
                            for pk in [TinyAsrPack::Auto, TinyAsrPack::En, TinyAsrPack::Ta] {
                                ui.selectable_value(&mut state.tinyasr_pack, pk, pk.label());
                            }
                        });
                    if state.tinyasr_pack != prev_pack {
                        cmd = Some(UiCommand::SetTinyAsrPack(state.tinyasr_pack));
                    }
                    if !stt_ok {
                        if ui
                            .add_enabled(
                                !state.tinyasr_installing,
                                egui::Button::new(if state.tinyasr_installing {
                                    "Installing..."
                                } else {
                                    "Install TinyASR"
                                }),
                            )
                            .clicked()
                        {
                            state.tinyasr_installing = true;
                            cmd = Some(UiCommand::InstallTinyAsr {
                                pack: state.tinyasr_pack,
                            });
                        }
                    }
                    if ui.button("Recheck").clicked() {
                        cmd = Some(UiCommand::CheckTinyAsr);
                    }
                });
            });

        ui.add_space(10.0);

        // Model Endpoint Cards
        if let Some(req) = render_endpoint_card(
            ui,
            "System-1 Fast (Cursor & Quick Routing)",
            &mut state.model_cfg.fast,
            state.model_test_status.get("fast"),
            p,
        ) {
            state.model_test_status.insert(req.0.clone(), "Testing...".into());
            cmd = Some(UiCommand::TestModelEndpoint { id: req.0, config: req.1 });
        }
        ui.add_space(8.0);

        if state.model_cfg.expert.is_none() {
            state.model_cfg.expert = Some(ModelEndpointConfig::default_expert());
        }
        if let Some(exp) = state.model_cfg.expert.as_mut() {
            if let Some(req) = render_endpoint_card(
                ui,
                "System-2 Expert (Planner & ToolForge)",
                exp,
                state.model_test_status.get("expert"),
                p,
            ) {
                state.model_test_status.insert(req.0.clone(), "Testing...".into());
                cmd = Some(UiCommand::TestModelEndpoint { id: req.0, config: req.1 });
            }
        }
        ui.add_space(8.0);

        if state.model_cfg.fallback.is_none() {
            state.model_cfg.fallback = Some(ModelEndpointConfig::default_fallback());
        }
        if let Some(fb) = state.model_cfg.fallback.as_mut() {
            if let Some(req) = render_endpoint_card(
                ui,
                "Fallback Model",
                fb,
                state.model_test_status.get("fallback"),
                p,
            ) {
                state.model_test_status.insert(req.0.clone(), "Testing...".into());
                cmd = Some(UiCommand::TestModelEndpoint { id: req.0, config: req.1 });
            }
        }
    });

    cmd
}

fn render_endpoint_card(
    ui: &mut egui::Ui,
    title: &str,
    cfg: &mut ModelEndpointConfig,
    status: Option<&String>,
    p: &ThemePalette,
) -> Option<(String, ModelEndpointConfig)> {
    let mut trigger = None;
    Frame::new()
        .fill(p.surface)
        .stroke(Stroke::new(1.0_f32, p.border))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::same(12))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new(title).strong().size(13.5).color(p.text));
                if let Some(st) = status {
                    let is_err = st.starts_with("ERR");
                    pill(
                        ui,
                        if is_err { p.danger_soft } else { p.ok_soft },
                        if is_err { p.danger } else { p.ok },
                        st,
                    );
                }
            });
            ui.add_space(6.0);
            egui::Grid::new(format!("v1_model_grid_{}", cfg.id))
                .num_columns(2)
                .spacing([12.0, 6.0])
                .show(ui, |ui| {
                    ui.label(RichText::new("Provider").small().color(p.muted));
                    egui::ComboBox::from_id_salt(format!("v1_prov_{}", cfg.id))
                        .selected_text(cfg.kind.label())
                        .show_ui(ui, |ui| {
                            for kind in [
                                ProviderKind::ModalQwen,
                                ProviderKind::Gemini,
                                ProviderKind::OpenAiCompat,
                            ] {
                                if ui.selectable_value(&mut cfg.kind, kind, kind.label()).changed()
                                    && cfg.base_url.trim().is_empty()
                                {
                                    cfg.base_url = kind.default_base_url().to_string();
                                }
                            }
                        });
                    ui.end_row();

                    ui.label(RichText::new("Base URL").small().color(p.muted));
                    ui.add(egui::TextEdit::singleline(&mut cfg.base_url).desired_width(340.0));
                    ui.end_row();

                    ui.label(RichText::new("Model ID").small().color(p.muted));
                    ui.add(
                        egui::TextEdit::singleline(&mut cfg.model)
                            .desired_width(340.0)
                            .hint_text("e.g. Qwen/Qwen4-35B-A3B"),
                    );
                    ui.end_row();

                    ui.label(RichText::new("API Key").small().color(p.muted));
                    ui.add(
                        egui::TextEdit::singleline(&mut cfg.api_key)
                            .password(true)
                            .desired_width(340.0)
                            .hint_text("Stored with OS encryption"),
                    );
                    ui.end_row();

                    if cfg.kind == ProviderKind::ModalQwen {
                        ui.label(RichText::new("Modal Key").small().color(p.muted));
                        ui.add(
                            egui::TextEdit::singleline(&mut cfg.proxy_token_id)
                                .password(true)
                                .desired_width(340.0),
                        );
                        ui.end_row();

                        ui.label(RichText::new("Modal Secret").small().color(p.muted));
                        ui.add(
                            egui::TextEdit::singleline(&mut cfg.proxy_token_secret)
                                .password(true)
                                .desired_width(340.0),
                        );
                        ui.end_row();
                    }
                });
            if !cfg.base_url.trim().is_empty() {
                if let Err(err) = validate_model_url(&cfg.base_url) {
                    ui.add_space(4.0);
                    banner(ui, p.danger_soft, p.danger, &err.to_string());
                }
            }
            ui.add_space(6.0);
            if ui.button("Test Connection").clicked() {
                trigger = Some((cfg.id.clone(), cfg.clone()));
            }
        });
    trigger
}
