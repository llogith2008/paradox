//! V1 *Fluid Graphite* Control Deck shell, collapsible sidebar, activity strip, and chat-only feed.

use egui::{Align, Color32, CornerRadius, Frame, Key, Layout, Margin, RichText, ScrollArea, Stroke};
use paradox_node::agent::{ReplyLang, ToneMode};

use crate::state::{ChatRole, DeckTab, ParadoxAppState};
use crate::theme::{ThemeId, ThemePalette};
use crate::views::{draw_core_orb, pill, voice_pill_style};
use crate::worker::UiCommand;
use crate::worker_voice::VoiceUiState;

pub enum DeckAction {
    None,
    EnterOrb,
    ApplyTheme(ThemeId),
    ToggleAlwaysOnMic,
    ToggleAutoSpeak,
    StopAll,
    SendPrompt(String),
    ToggleFocusTimer,
    ResetFocusTimer,
    SavePrefs,
}

pub fn render_topbar(
    ctx: &egui::Context,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> DeckAction {
    let mut act = DeckAction::None;
    egui::TopBottomPanel::top("v1_topbar")
        .exact_height(48.0)
        .frame(
            Frame::new()
                .fill(p.surface)
                .stroke(Stroke::new(1.0_f32, p.border))
                .inner_margin(Margin::symmetric(16, 8)),
        )
        .show(ctx, |ui| {
            ui.horizontal(|ui| {
                // Brand mark + subtle dot
                let (dot_rect, _) = ui.allocate_exact_size(egui::vec2(10.0, 10.0), egui::Sense::hover());
                ui.painter().circle_filled(dot_rect.center(), 4.5, p.accent);
                ui.label(RichText::new("Paradox").strong().size(15.0).color(p.text));
                ui.label(RichText::new("Local workspace").small().color(p.muted));

                let (badge_bg, badge_fg, badge_txt) = if state.models_ready {
                    (p.ok_soft, p.ok, "Ready")
                } else {
                    (p.warn_soft, p.warn, "Setup in Models")
                };
                pill(ui, badge_bg, badge_fg, badge_txt);

                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    let stop_btn = egui::Button::new(RichText::new("Stop").small().strong().color(p.danger))
                        .fill(p.danger_soft)
                        .stroke(Stroke::new(1.0_f32, p.danger.gamma_multiply(0.45)))
                        .corner_radius(CornerRadius::same(8));
                    if ui.add(stop_btn).on_hover_text("Stop immediately (Esc×2)").clicked() {
                        act = DeckAction::StopAll;
                    }
                    if ui.add(egui::Button::new(RichText::new("Float").small()).corner_radius(CornerRadius::same(8))).clicked() {
                        act = DeckAction::EnterOrb;
                    }
                    if ui.add(egui::Button::new(RichText::new(if state.diag_open { "Hide Logs" } else { "Logs" }).small()).corner_radius(CornerRadius::same(8))).clicked() {
                        state.diag_open = !state.diag_open;
                        if state.diag_open {
                            state.deck_tab = DeckTab::Settings;
                        }
                    }
                    if ui.add(egui::Button::new(RichText::new(if state.prefs.sidebar_open { "Sidebar" } else { "Show Rail" }).small()).corner_radius(CornerRadius::same(8))).clicked() {
                        state.prefs.sidebar_open = !state.prefs.sidebar_open;
                        act = DeckAction::SavePrefs;
                    }
                });
            });
        });
    act
}

pub fn render_sidebar(
    ctx: &egui::Context,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> DeckAction {
    if !state.prefs.sidebar_open {
        return DeckAction::None;
    }
    let mut act = DeckAction::None;
    egui::SidePanel::left("v1_sidebar")
        .resizable(false)
        .exact_width(256.0)
        .frame(
            Frame::new()
                .fill(p.surface)
                .stroke(Stroke::new(1.0_f32, p.border))
                .inner_margin(Margin::symmetric(12, 12)),
        )
        .show(ctx, |ui| {
            ScrollArea::vertical().show(ui, |ui| {
                // 1. System LEDs & metrics
                ui.label(RichText::new("SYSTEM").small().strong().color(p.muted));
                ui.add_space(4.0);
                egui::Grid::new("sys_led_grid")
                    .num_columns(2)
                    .spacing([6.0, 6.0])
                    .show(ui, |ui| {
                        let w = 110.0;
                        led_chip(ui, w, "Listening", state.voice_state == VoiceUiState::Recording, p);
                        led_chip(ui, w, "Thinking", state.chat_busy || state.voice_state == VoiceUiState::Transcribing, p);
                        ui.end_row();
                        led_chip(ui, w, "Speaking", state.voice_state == VoiceUiState::Speaking, p);
                        led_chip(ui, w, "Screen", state.streaming, p);
                        ui.end_row();
                    });
                ui.add_space(6.0);
                metric_bar(ui, "CPU", state.stats.cpu_pct.map(|v| format!("{v:.0}%")).as_deref().unwrap_or("--%"), state.stats.cpu_pct.unwrap_or(0.0) / 100.0, p);
                let ram_lbl = match (state.stats.mem_used_gb, state.stats.mem_total_gb) {
                    (Some(u), Some(t)) => format!("{u:.1}/{t:.0} GB"),
                    _ => "-- GB".into(),
                };
                let ram_frac = match (state.stats.mem_used_gb, state.stats.mem_total_gb) {
                    (Some(u), Some(t)) if t > 0.1 => u / t,
                    _ => 0.0,
                };
                metric_bar(ui, "Memory", &ram_lbl, ram_frac, p);
                if let Some(batt) = state.stats.battery_pct {
                    metric_bar(ui, "Battery", &format!("{batt}%"), batt as f32 / 100.0, p);
                }

                ui.add_space(12.0);
                // 2. Model summary + Tone + 7 Theme swatches
                ui.label(RichText::new("MODEL & LOOK").small().strong().color(p.muted));
                ui.add_space(4.0);
                Frame::new()
                    .fill(p.elevated)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(10))
                    .inner_margin(Margin::same(10))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new("Fast").small().color(p.muted));
                            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                let short = short_model_name(&state.model_cfg.fast.model);
                                ui.label(RichText::new(short).small().monospace().color(p.text));
                            });
                        });
                        ui.add_space(4.0);
                        ui.horizontal(|ui| {
                            ui.label(RichText::new("Tone").small().color(p.muted));
                            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                let prev = state.prefs.tone;
                                egui::ComboBox::from_id_salt("v1_tone_combo")
                                    .width(120.0)
                                    .selected_text(state.prefs.tone.label())
                                    .show_ui(ui, |ui| {
                                        for t in ToneMode::all() {
                                            ui.selectable_value(&mut state.prefs.tone, t, t.label());
                                        }
                                    });
                                if state.prefs.tone != prev {
                                    act = DeckAction::SavePrefs;
                                }
                            });
                        });
                        ui.add_space(6.0);
                        ui.horizontal(|ui| {
                            ui.label(RichText::new("Theme").small().color(p.muted));
                            ui.add_space(4.0);
                            for tid in ThemeId::all() {
                                let (rect, resp) = ui.allocate_exact_size(egui::vec2(17.0, 17.0), egui::Sense::click());
                                let active = state.prefs.theme == tid;
                                ui.painter().circle_filled(rect.center(), 7.5, tid.swatch());
                                if active {
                                    ui.painter().circle_stroke(rect.center(), 8.8, Stroke::new(1.8, p.text));
                                }
                                if resp.on_hover_text(tid.label()).clicked() {
                                    act = DeckAction::ApplyTheme(tid);
                                }
                            }
                        });
                    });

                ui.add_space(12.0);
                // 3. Stream efficiency
                ui.label(RichText::new("STREAM").small().strong().color(p.muted));
                ui.add_space(4.0);
                Frame::new()
                    .fill(p.elevated)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(10))
                    .inner_margin(Margin::same(10))
                    .show(ui, |ui| {
                        kv_compact(ui, "Frames", &state.frames_sent.to_string(), p);
                        kv_compact(ui, "Skipped", &state.frames_skipped.to_string(), p);
                        kv_compact(ui, "Saved", &format!("{:.1}%", state.byte_savings_pct), p);
                    });

                ui.add_space(12.0);
                // 4. Voice toggles (always-on hands-free ON by default)
                ui.label(RichText::new("VOICE").small().strong().color(p.muted));
                ui.add_space(4.0);
                let mut hands_free = state.prefs.always_on_mic;
                if ui.checkbox(&mut hands_free, "Hands-free voice").changed() {
                    act = DeckAction::ToggleAlwaysOnMic;
                }
                let mut spoken = state.prefs.auto_speak;
                if ui.checkbox(&mut spoken, "Spoken replies").changed() {
                    act = DeckAction::ToggleAutoSpeak;
                }
                ui.horizontal(|ui| {
                    ui.label(RichText::new("Language").small().color(p.muted));
                    let prev_l = state.prefs.lang_pref.clone();
                    egui::ComboBox::from_id_salt("v1_lang_combo")
                        .width(120.0)
                        .selected_text(lang_label(&state.prefs.lang_pref))
                        .show_ui(ui, |ui| {
                            ui.selectable_value(&mut state.prefs.lang_pref, "auto".into(), "Auto / Tanglish");
                            ui.selectable_value(&mut state.prefs.lang_pref, "en".into(), "English");
                            ui.selectable_value(&mut state.prefs.lang_pref, "ta".into(), "Tamil (தமிழ்)");
                        });
                    if state.prefs.lang_pref != prev_l {
                        act = DeckAction::SavePrefs;
                    }
                });

                ui.add_space(12.0);
                // 5. Focus timer
                let mins = state.focus_remaining_secs / 60;
                let secs = state.focus_remaining_secs % 60;
                ui.horizontal(|ui| {
                    ui.label(RichText::new("FOCUS TIMER").small().strong().color(p.muted));
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        pill(ui, p.elevated, p.text, &format!("{mins:02}:{secs:02}"));
                    });
                });
                ui.horizontal(|ui| {
                    if ui.small_button(if state.focus_running { "Pause" } else { "Start" }).clicked() {
                        act = DeckAction::ToggleFocusTimer;
                    }
                    if ui.small_button("Reset").clicked() {
                        act = DeckAction::ResetFocusTimer;
                    }
                });
            });
        });
    act
}

pub fn render_activity_and_tabs(
    ui: &mut egui::Ui,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
    time_s: f64,
    on_tab_change: &mut Option<UiCommand>,
) {
    // V1 activity strip
    Frame::new()
        .fill(p.surface)
        .stroke(Stroke::new(1.0_f32, p.border))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::symmetric(12, 8))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                let (orb_rect, _) = ui.allocate_exact_size(egui::vec2(34.0, 34.0), egui::Sense::hover());
                draw_core_orb(
                    ui.painter(),
                    orb_rect.center(),
                    14.5,
                    time_s,
                    state.chat_busy,
                    state.voice_state,
                    state.models_ready,
                    false,
                );
                ui.vertical(|ui| {
                    ui.label(RichText::new(&state.activity_title).strong().size(13.5).color(p.text));
                    ui.label(RichText::new(&state.activity_caption).small().color(p.muted));
                });
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    if state.deck_tab == DeckTab::Chat {
                        ui.add(
                            egui::TextEdit::singleline(&mut state.chat_search)
                                .desired_width(156.0)
                                .hint_text("Filter chat..."),
                        );
                    }
                    let (v_lbl, v_bg, v_fg) =
                        voice_pill_style(state.voice_state, state.prefs.always_on_mic, p);
                    pill(ui, v_bg, v_fg, v_lbl);
                });
            });
        });

    ui.add_space(8.0);

    // Segmented control tabs with sliding spring indicator
    let tabs = [
        (DeckTab::Chat, "Chat"),
        (DeckTab::Models, "Models"),
        (DeckTab::Forge, "Forge"),
        (DeckTab::Memory, "Memory"),
        (DeckTab::Settings, "Settings"),
    ];
    Frame::new()
        .fill(p.elevated)
        .stroke(Stroke::new(1.0_f32, p.border))
        .corner_radius(CornerRadius::same(10))
        .inner_margin(Margin::same(3))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                let tab_w = 88.0_f32;
                let tab_h = 28.0_f32;
                let base_rect = ui.cursor();
                let ind_x = base_rect.left() + state.nav_indicator_idx.value() * (tab_w + 4.0);
                let ind_rect = egui::Rect::from_min_size(
                    egui::pos2(ind_x, base_rect.top()),
                    egui::vec2(tab_w, tab_h),
                );
                ui.painter().rect_filled(ind_rect, CornerRadius::same(7), p.surface);
                ui.painter().rect_stroke(
                    ind_rect,
                    CornerRadius::same(7),
                    Stroke::new(1.0_f32, p.border_strong),
                    egui::StrokeKind::Inside,
                );
                ui.spacing_mut().item_spacing.x = 4.0;
                for (tab, label) in tabs {
                    let selected = state.deck_tab == tab;
                    let (rect, resp) = ui.allocate_exact_size(egui::vec2(tab_w, tab_h), egui::Sense::click());
                    let color = if selected || resp.hovered() { p.text } else { p.muted };
                    ui.painter().text(
                        rect.center(),
                        egui::Align2::CENTER_CENTER,
                        label,
                        egui::FontId::proportional(13.0),
                        color,
                    );
                    if resp.clicked() {
                        state.deck_tab = tab;
                        match tab {
                            DeckTab::Forge => *on_tab_change = Some(UiCommand::ForgeListTools),
                            DeckTab::Memory => *on_tab_change = Some(UiCommand::RefreshMemory),
                            DeckTab::Settings => *on_tab_change = Some(UiCommand::RefreshDevices),
                            _ => {}
                        }
                    }
                }
            });
        });
}

pub fn render_chat_tab(
    ui: &mut egui::Ui,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> DeckAction {
    let mut act = DeckAction::None;
    let search_low = state.chat_search.trim().to_ascii_lowercase();
    let composer_h = 60.0_f32;
    let feed_h = (ui.available_height() - composer_h - 12.0).max(160.0);

    // Strictly conversational chat feed (zero STEP/RPC/DELTA/WIN traces).
    ScrollArea::vertical()
        .id_salt("v1_chat_feed")
        .stick_to_bottom(true)
        .max_height(feed_h)
        .auto_shrink([false, false])
        .show(ui, |ui| {
            let max_bubble_w = (ui.available_width() * 0.78).max(200.0);
            let matching: Vec<_> = state
                .chat_messages
                .iter()
                .filter(|m| search_low.is_empty() || m.text.to_ascii_lowercase().contains(&search_low))
                .collect();

            if matching.is_empty() {
                ui.add_space(40.0);
                ui.vertical_centered(|ui| {
                    ui.label(
                        RichText::new("How can I help right now?")
                            .size(21.0)
                            .strong()
                            .color(p.text),
                    );
                    ui.add_space(6.0);
                    ui.label(
                        RichText::new("Speak or type in English, Tamil, or Tanglish. Hands-free listening is active.")
                            .color(p.muted),
                    );
                    ui.add_space(16.0);
                    ui.horizontal_wrapped(|ui| {
                        for (label, prompt) in [
                            ("Check in (Tanglish)", "Hey Paradox, epdi irukka?"),
                            ("Open Calculator", "Open Calculator"),
                            ("Check battery", "What is my battery percentage?"),
                            ("What did you learn?", "What did you learn?"),
                        ] {
                            let chip = egui::Button::new(RichText::new(label).small().color(p.text))
                                .fill(p.surface)
                                .stroke(Stroke::new(1.0_f32, p.border_strong))
                                .corner_radius(CornerRadius::same(99));
                            if ui.add(chip).clicked() {
                                act = DeckAction::SendPrompt(prompt.to_string());
                            }
                        }
                    });
                });
                return;
            }

            for msg in matching {
                let is_user = msg.role == ChatRole::User;
                ui.horizontal(|ui| {
                    if is_user {
                        ui.with_layout(Layout::right_to_left(Align::TOP), |ui| {
                            chat_bubble(ui, max_bubble_w, &msg.text, true, p);
                        });
                    } else {
                        chat_bubble(ui, max_bubble_w, &msg.text, false, p);
                    }
                });
                ui.add_space(6.0);
            }

            if state.chat_busy {
                ui.label(RichText::new("Thinking...").small().italics().color(p.muted));
            }
        });

    ui.add_space(8.0);

    // Clean V1 composer
    Frame::new()
        .fill(p.surface)
        .stroke(Stroke::new(1.0_f32, p.border_strong))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::symmetric(10, 8))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    let (v_lbl, v_bg, v_fg) =
                        voice_pill_style(state.voice_state, state.prefs.always_on_mic, p);
                    let mic_btn = egui::Button::new(RichText::new(v_lbl).small().strong().color(v_fg))
                        .fill(v_bg)
                        .stroke(Stroke::new(1.0_f32, v_fg.gamma_multiply(0.35)))
                        .corner_radius(CornerRadius::same(8))
                        .min_size(egui::vec2(84.0, 30.0));
                    if ui.add(mic_btn).on_hover_text("Toggle hands-free voice").clicked() {
                        act = DeckAction::ToggleAlwaysOnMic;
                    }

                    let send_btn = egui::Button::new(
                        RichText::new(if state.chat_busy { "..." } else { "Send" })
                            .small()
                            .strong()
                            .color(Color32::WHITE),
                    )
                    .fill(p.accent)
                    .corner_radius(CornerRadius::same(8))
                    .min_size(egui::vec2(64.0, 30.0));
                    let send_clicked = ui.add_enabled(!state.chat_busy, send_btn).clicked();

                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut state.prompt_input)
                            .desired_width(ui.available_width().max(120.0))
                            .hint_text("Message Paradox..."),
                    );
                    state.prompt_focused = resp.has_focus();
                    let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    if (enter || send_clicked)
                        && !state.chat_busy
                        && !state.prompt_input.trim().is_empty()
                    {
                        let txt = std::mem::take(&mut state.prompt_input);
                        act = DeckAction::SendPrompt(txt);
                    }
                });
            });
        });
    act
}

fn chat_bubble(ui: &mut egui::Ui, max_w: f32, text: &str, is_user: bool, p: &ThemePalette) {
    let bg = if is_user { p.accent_soft } else { p.surface };
    let border = if is_user {
        p.accent.gamma_multiply(0.45)
    } else {
        p.border
    };
    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, border))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::symmetric(12, 8))
        .show(ui, |ui| {
            ui.set_max_width(max_w);
            ui.add(egui::Label::new(RichText::new(text).size(13.5).color(p.text)).wrap());
        });
}

fn led_chip(ui: &mut egui::Ui, width: f32, label: &str, active: bool, p: &ThemePalette) {
    let bg = if active { p.accent_soft } else { p.elevated };
    let stroke_c = if active { p.accent.gamma_multiply(0.5) } else { p.border };
    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, stroke_c))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::symmetric(8, 5))
        .show(ui, |ui| {
            ui.set_min_width((width - 16.0).max(60.0));
            ui.horizontal(|ui| {
                let (dr, _) = ui.allocate_exact_size(egui::vec2(7.0, 7.0), egui::Sense::hover());
                ui.painter().circle_filled(
                    dr.center(),
                    3.0,
                    if active { p.accent } else { p.muted.gamma_multiply(0.45) },
                );
                ui.label(
                    RichText::new(label)
                        .small()
                        .color(if active { p.text } else { p.muted }),
                );
            });
        });
}

fn metric_bar(ui: &mut egui::Ui, label: &str, val: &str, frac: f32, p: &ThemePalette) {
    ui.horizontal(|ui| {
        ui.label(RichText::new(label).small().color(p.muted));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            ui.label(RichText::new(val).small().monospace().color(p.text));
        });
    });
    let (rect, _) = ui.allocate_exact_size(egui::vec2(ui.available_width(), 5.0), egui::Sense::hover());
    ui.painter().rect_filled(rect, CornerRadius::same(99), p.elevated);
    let fill_w = rect.width() * frac.clamp(0.0, 1.0);
    if fill_w > 1.0 {
        let fill_rect = egui::Rect::from_min_size(rect.min, egui::vec2(fill_w, rect.height()));
        ui.painter().rect_filled(fill_rect, CornerRadius::same(99), p.accent);
    }
    ui.add_space(4.0);
}

fn kv_compact(ui: &mut egui::Ui, k: &str, v: &str, p: &ThemePalette) {
    ui.horizontal(|ui| {
        ui.label(RichText::new(k).small().color(p.muted));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            ui.label(RichText::new(v).small().monospace().color(p.text));
        });
    });
}

fn short_model_name(full: &str) -> &str {
    let tail = full.rsplit('/').next().unwrap_or(full);
    if tail.is_empty() { "Unset" } else { tail }
}

fn lang_label(code: &str) -> &'static str {
    match code {
        "en" => "English",
        "ta" => "Tamil (தமிழ்)",
        _ => "Auto / Tanglish",
    }
}

#[allow(dead_code)]
fn _unused_lang_ref(_: ReplyLang) {}
