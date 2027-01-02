//! ToolForge catalog & manual runner (Blood / Python / PowerShell / Node, no raw `Net`).

use egui::{Color32, CornerRadius, Frame, Margin, RichText, ScrollArea, Stroke};

use crate::state::ParadoxAppState;
use crate::theme::ThemePalette;
use crate::views::pill;
use crate::worker::UiCommand;

pub fn render_forge_tab(
    ui: &mut egui::Ui,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> Option<UiCommand> {
    let mut cmd = None;
    ui.horizontal(|ui| {
        ui.heading(RichText::new("ToolForge").color(p.text));
        if ui.button("Refresh").clicked() {
            cmd = Some(UiCommand::ForgeListTools);
        }
    });
    if let Some(tc) = &state.forge_blood {
        pill(
            ui,
            p.ok_soft,
            p.ok,
            &format!("Blood CLI · {} ({})", tc.mode, tc.version),
        );
    } else {
        pill(
            ui,
            p.elevated,
            p.muted,
            "Autonomous Script Sandbox (Python / PowerShell / Node) · No Net",
        );
    }
    if let Some(status) = &state.forge_status {
        ui.add_space(6.0);
        Frame::new()
            .fill(p.surface)
            .stroke(Stroke::new(1.0_f32, p.border))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::same(10))
            .show(ui, |ui| {
                ui.label(RichText::new(status).monospace().small().color(p.text));
            });
    }
    ui.add_space(8.0);
    ScrollArea::vertical().show(ui, |ui| {
        if state.forge_tools.is_empty() {
            Frame::new()
                .fill(p.surface)
                .stroke(Stroke::new(1.0_f32, p.border))
                .corner_radius(CornerRadius::same(12))
                .inner_margin(Margin::same(14))
                .show(ui, |ui| {
                    ui.label(
                        RichText::new("No self-built tools saved yet. When a task benefits from a reusable helper, Paradox writes, smoke-tests, runs, and saves it here automatically.")
                            .color(p.muted),
                    );
                });
            return;
        }
        for tool in &state.forge_tools {
            let input_buf = state
                .forge_run_inputs
                .entry(tool.name.clone())
                .or_insert_with(|| "{}".to_string());
            Frame::new()
                .fill(p.surface)
                .stroke(Stroke::new(1.0_f32, p.border))
                .corner_radius(CornerRadius::same(10))
                .inner_margin(Margin::same(12))
                .show(ui, |ui| {
                    ui.horizontal(|ui| {
                        ui.label(RichText::new(&tool.name).strong().size(14.0).color(p.text));
                        pill(ui, p.accent_soft, p.accent, tool.runtime.label());
                        ui.label(
                            RichText::new(format!("{} ms max", tool.timeout_ms))
                                .small()
                                .monospace()
                                .color(p.muted),
                        );
                    });
                    if !tool.description.is_empty() {
                        ui.label(RichText::new(&tool.description).small().color(p.muted));
                    }
                    if !tool.capabilities.is_empty() {
                        ui.horizontal_wrapped(|ui| {
                            for cap in &tool.capabilities {
                                pill(ui, p.warn_soft, p.warn, cap.badge());
                            }
                        });
                    }
                    ui.add_space(4.0);
                    ui.horizontal(|ui| {
                        ui.add(
                            egui::TextEdit::singleline(input_buf)
                                .desired_width(240.0)
                                .hint_text("{}"),
                        );
                        if ui.button("Run").clicked() {
                            cmd = Some(UiCommand::ForgeRunTool {
                                name: tool.name.clone(),
                                input_json: input_buf.clone(),
                            });
                        }
                        if ui
                            .add(egui::Button::new(RichText::new("Delete").color(Color32::WHITE)).fill(p.danger))
                            .clicked()
                        {
                            cmd = Some(UiCommand::ForgeDeleteTool {
                                name: tool.name.clone(),
                            });
                        }
                    });
                });
            ui.add_space(6.0);
        }
    });
    cmd
}
