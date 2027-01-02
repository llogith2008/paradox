//! Local command & remote action confirmation modals (Esc denies immediately).

use egui::{Align, Color32, CornerRadius, Frame, Layout, Margin, RichText, ScrollArea, Stroke};

use crate::state::{LogLevel, ParadoxAppState};
use crate::theme::ThemePalette;
use crate::views::pill;
use crate::worker::UiCommand;

pub fn render_modals(
    ctx: &egui::Context,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> Option<UiCommand> {
    if let Some((cmd, reason)) = state.pending_local_cmd.clone() {
        let mut choice: Option<(bool, bool)> = None;
        egui::Window::new("Confirm local command")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, 0.0))
            .fixed_size(egui::vec2(460.0, 220.0))
            .frame(
                Frame::window(&ctx.style())
                    .fill(p.surface)
                    .stroke(Stroke::new(1.5_f32, p.warn))
                    .corner_radius(CornerRadius::same(14))
                    .inner_margin(Margin::same(16)),
            )
            .show(ctx, |ui| {
                pill(ui, p.warn_soft, p.warn, "Confirmation required");
                ui.add_space(6.0);
                ui.label(RichText::new(&reason).small().color(p.muted));
                ui.add_space(6.0);
                Frame::new()
                    .fill(p.bg)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(8))
                    .inner_margin(Margin::same(8))
                    .show(ui, |ui| {
                        ui.label(RichText::new(&cmd).monospace().size(12.0).color(p.text));
                    });
                ui.add_space(12.0);
                ui.horizontal(|ui| {
                    if ui
                        .add(egui::Button::new(RichText::new("Deny").strong().color(Color32::WHITE)).fill(p.danger))
                        .clicked()
                    {
                        choice = Some((false, false));
                    }
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui
                            .add(egui::Button::new(RichText::new("Allow Prefix").strong().color(Color32::WHITE)).fill(p.ok))
                            .clicked()
                        {
                            choice = Some((true, true));
                        }
                        if ui
                            .add(egui::Button::new(RichText::new("Allow Once").strong().color(Color32::BLACK)).fill(p.warn))
                            .clicked()
                        {
                            choice = Some((true, false));
                        }
                    });
                });
            });
        if let Some((approved, allow_prefix)) = choice {
            state.pending_local_cmd = None;
            if approved {
                return Some(UiCommand::ApprovePendingLocalCommand {
                    command: cmd,
                    allow_prefix,
                });
            }
            state.push_diag(LogLevel::Warn, "POLICY", format!("Denied command: {cmd}"));
        }
        return None;
    }

    let req = state.pending_approval.clone()?;
    let scrim_t = state.approval_anim.value().clamp(0.0, 1.0);
    let scrim_a = (p.scrim.a() as f32 * scrim_t).round() as u8;
    let scrim = Color32::from_rgba_unmultiplied(p.scrim.r(), p.scrim.g(), p.scrim.b(), scrim_a);
    let sr = ctx.screen_rect();
    egui::Area::new(egui::Id::new("approval_scrim"))
        .order(egui::Order::Middle)
        .fixed_pos(sr.min)
        .show(ctx, |ui| {
            ui.allocate_exact_size(sr.size(), egui::Sense::click());
            ui.painter().rect_filled(sr, CornerRadius::ZERO, scrim);
        });

    let pretty_args = serde_json::to_string_pretty(&req.args).unwrap_or_else(|_| req.args.to_string());
    let mut decision: Option<bool> = None;
    egui::Window::new("Confirm remote action")
        .collapsible(false)
        .resizable(false)
        .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, (1.0 - scrim_t) * 14.0))
        .fixed_size(egui::vec2(460.0, 300.0))
        .frame(
            Frame::window(&ctx.style())
                .fill(p.surface)
                .stroke(Stroke::new(1.5_f32, p.warn))
                .corner_radius(CornerRadius::same(14))
                .inner_margin(Margin::same(16)),
        )
        .show(ctx, |ui| {
            ui.horizontal(|ui| {
                pill(ui, p.warn_soft, p.warn, "Remote action");
                pill(ui, p.danger_soft, p.danger, &req.risk_tier.to_ascii_uppercase());
            });
            ui.add_space(6.0);
            ui.label(RichText::new(&req.action).strong().size(15.0));
            if !req.reason.is_empty() {
                ui.label(RichText::new(&req.reason).small().color(p.muted));
            }
            ui.add_space(6.0);
            Frame::new()
                .fill(p.bg)
                .stroke(Stroke::new(1.0_f32, p.border))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(8))
                .show(ui, |ui| {
                    ScrollArea::vertical().max_height(130.0).show(ui, |ui| {
                        ui.label(RichText::new(pretty_args).monospace().size(11.5));
                    });
                });
            ui.add_space(10.0);
            ui.horizontal(|ui| {
                let deny_btn = ui.add(
                    egui::Button::new(RichText::new("Deny (Esc)").strong().color(Color32::WHITE))
                        .fill(p.danger),
                );
                if !state.approval_focus_set {
                    deny_btn.request_focus();
                    state.approval_focus_set = true;
                }
                if deny_btn.clicked() {
                    decision = Some(false);
                }
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    if ui
                        .add(egui::Button::new(RichText::new("Allow once").strong().color(Color32::BLACK)).fill(p.warn))
                        .clicked()
                    {
                        decision = Some(true);
                    }
                });
            });
        });

    if let Some(approved) = decision {
        state.pending_approval = None;
        state.approval_focus_set = false;
        return Some(UiCommand::ApprovalDecision {
            req_id: req.req_id,
            approved,
        });
    }
    None
}
