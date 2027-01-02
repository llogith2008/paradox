//! Compact bottom-right floating companion orb (`88×88`) and voice+chat mini popover (`380×300`).
//!
//! Displays ONLY clean conversational chat bubbles — zero `Step:` traces or diagnostics.

use std::time::Duration;

use egui::{Align, Color32, CornerRadius, Frame, Key, Layout, Margin, RichText, ScrollArea, Stroke};

use crate::state::{ChatRole, ParadoxAppState};
use crate::theme::ThemePalette;
use crate::views::{draw_core_orb, voice_pill_style};

pub const ORB_CIRCLE_SIZE: egui::Vec2 = egui::vec2(88.0, 88.0);
pub const ORB_CHAT_SIZE: egui::Vec2 = egui::vec2(380.0, 300.0);
pub const ORB_CHAT_MIN_SIZE: egui::Vec2 = egui::vec2(320.0, 220.0);
pub const ORB_CHAT_MAX_SIZE: egui::Vec2 = egui::vec2(440.0, 400.0);

pub enum OrbAction {
    None,
    ExpandChat,
    CollapseOrb,
    OpenDeck,
    ToggleAlwaysOnMic,
    StopAll,
    SendPrompt(String),
}

pub fn render_orb_view(
    ctx: &egui::Context,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> OrbAction {
    let mut act = OrbAction::None;
    let time_s = ctx.input(|i| i.time);
    ctx.request_repaint_after(Duration::from_millis(16));

    // Mode A: Compact 88×88 aurora circle
    if !state.orb_chat_open {
        egui::CentralPanel::default()
            .frame(Frame::new().fill(Color32::TRANSPARENT))
            .show(ctx, |ui| {
                let rect = ui.max_rect();
                let resp = ui.allocate_rect(rect, egui::Sense::click_and_drag());
                draw_core_orb(
                    ui.painter(),
                    rect.center(),
                    32.0,
                    time_s,
                    state.chat_busy,
                    state.voice_state,
                    state.models_ready,
                    resp.hovered(),
                );
                if resp.drag_started() {
                    ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                } else if resp.clicked() {
                    act = OrbAction::ExpandChat;
                } else if resp.secondary_clicked() {
                    act = OrbAction::OpenDeck;
                }
                resp.on_hover_text("Paradox · Click for chat · Drag to move · Right-click for Deck");
            });
        return act;
    }

    // Mode B: Sleek bottom-right mini voice+chatbox (chat bubbles ONLY, zero Step traces)
    egui::CentralPanel::default()
        .frame(
            Frame::new()
                .fill(p.orb_bg)
                .stroke(Stroke::new(1.0_f32, p.accent.gamma_multiply(0.45)))
                .corner_radius(CornerRadius::same(16))
                .inner_margin(Margin::symmetric(12, 10)),
        )
        .show(ctx, |ui| {
            let hdr = ui.horizontal(|ui| {
                let (orb_rect, orb_resp) =
                    ui.allocate_exact_size(egui::vec2(22.0, 22.0), egui::Sense::click());
                draw_core_orb(
                    ui.painter(),
                    orb_rect.center(),
                    9.5,
                    time_s,
                    state.chat_busy,
                    state.voice_state,
                    state.models_ready,
                    orb_resp.hovered(),
                );
                if orb_resp.clicked() {
                    act = OrbAction::CollapseOrb;
                }
                ui.label(RichText::new("Paradox").strong().size(13.0).color(p.text));

                let (v_lbl, v_bg, v_fg) =
                    voice_pill_style(state.voice_state, state.prefs.always_on_mic, p);
                let voice_btn = egui::Button::new(RichText::new(v_lbl).small().color(v_fg))
                    .fill(v_bg)
                    .corner_radius(CornerRadius::same(99));
                if ui.add(voice_btn).on_hover_text("Toggle hands-free voice").clicked() {
                    act = OrbAction::ToggleAlwaysOnMic;
                }

                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    if ui
                        .add(
                            egui::Button::new(RichText::new("●").small().color(p.accent))
                                .fill(p.accent_soft)
                                .corner_radius(CornerRadius::same(99)),
                        )
                        .on_hover_text("Collapse orb")
                        .clicked()
                    {
                        act = OrbAction::CollapseOrb;
                    }
                    if ui.button(RichText::new("Deck").small()).clicked() {
                        act = OrbAction::OpenDeck;
                    }
                });
            });
            if hdr.response.interact(egui::Sense::drag()).drag_started() {
                ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
            }

            ui.add_space(6.0);

            Frame::new()
                .fill(p.bg)
                .stroke(Stroke::new(1.0_f32, p.border))
                .corner_radius(CornerRadius::same(12))
                .inner_margin(Margin::same(8))
                .show(ui, |ui| {
                    let h = (ui.available_height() - 48.0).clamp(90.0, 250.0);
                    ScrollArea::vertical()
                        .id_salt("orb_chat_feed")
                        .max_height(h)
                        .stick_to_bottom(true)
                        .show(ui, |ui| {
                            ui.set_width(ui.available_width());
                            if state.chat_messages.is_empty() {
                                ui.label(
                                    RichText::new("Hands-free ready — speak or type anytime.")
                                        .small()
                                        .color(p.muted),
                                );
                            } else {
                                for m in &state.chat_messages {
                                    let is_user = m.role == ChatRole::User;
                                    ui.horizontal_wrapped(|ui| {
                                        ui.label(
                                            RichText::new(if is_user { "You:" } else { "Paradox:" })
                                                .small()
                                                .strong()
                                                .color(if is_user { p.accent } else { p.ok }),
                                        );
                                        ui.add(
                                            egui::Label::new(
                                                RichText::new(&m.text).small().color(p.text),
                                            )
                                            .wrap(),
                                        );
                                    });
                                    ui.add_space(3.0);
                                }
                            }
                            if state.chat_busy {
                                ui.label(
                                    RichText::new("Thinking...")
                                        .small()
                                        .italics()
                                        .color(p.warn),
                                );
                            }
                        });
                });

            ui.add_space(6.0);

            ui.horizontal(|ui| {
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    let stop_btn = egui::Button::new(RichText::new("Stop").small().strong().color(p.danger))
                        .fill(p.danger_soft)
                        .stroke(Stroke::new(1.0_f32, p.danger.gamma_multiply(0.45)))
                        .corner_radius(CornerRadius::same(8))
                        .min_size(egui::vec2(44.0, 26.0));
                    if ui.add(stop_btn).clicked() {
                        act = OrbAction::StopAll;
                    }
                    let send_btn = egui::Button::new(
                        RichText::new(if state.chat_busy { "..." } else { "Send" })
                            .small()
                            .strong()
                            .color(Color32::WHITE),
                    )
                    .fill(p.accent)
                    .corner_radius(CornerRadius::same(8))
                    .min_size(egui::vec2(48.0, 26.0));
                    let send_clicked = ui.add_enabled(!state.chat_busy, send_btn).clicked();

                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut state.prompt_input)
                            .desired_width(ui.available_width().max(80.0))
                            .hint_text("Message Paradox..."),
                    );
                    state.prompt_focused = resp.has_focus();
                    let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    if (enter || send_clicked)
                        && !state.chat_busy
                        && !state.prompt_input.trim().is_empty()
                    {
                        let txt = std::mem::take(&mut state.prompt_input);
                        act = OrbAction::SendPrompt(txt);
                    }
                });
            });
        });

    act
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn orb_bounds_stay_compact() {
        assert_eq!(ORB_CIRCLE_SIZE, egui::vec2(88.0, 88.0));
        assert!(ORB_CHAT_MAX_SIZE.x <= 440.0);
        assert!(ORB_CHAT_MAX_SIZE.y <= 400.0);
        assert!(ORB_CHAT_SIZE.x <= ORB_CHAT_MAX_SIZE.x);
        assert!(ORB_CHAT_SIZE.y <= ORB_CHAT_MAX_SIZE.y);
    }
}
