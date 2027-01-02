//! Cross-session Memory, distilled preferences, and editable self-improvement hints.

use egui::{Align, Color32, CornerRadius, Frame, Layout, Margin, RichText, ScrollArea, Stroke};

use crate::state::ParadoxAppState;
use crate::theme::ThemePalette;
use crate::views::pill;
use crate::worker::UiCommand;

pub fn render_memory_tab(
    ui: &mut egui::Ui,
    state: &mut ParadoxAppState,
    p: &ThemePalette,
) -> Option<UiCommand> {
    let mut cmd = None;
    ui.horizontal(|ui| {
        ui.heading(RichText::new("Memory & Learning").color(p.text));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            if ui.button("Clear Hints").clicked() {
                cmd = Some(UiCommand::ClearLearnedHints);
            }
            if ui.button("Distill Now").clicked() {
                cmd = Some(UiCommand::DistillNow);
            }
            if ui.button("Refresh").clicked() {
                cmd = Some(UiCommand::RefreshMemory);
            }
        });
    });

    ui.horizontal_wrapped(|ui| {
        pill(
            ui,
            p.elevated,
            p.text,
            &format!("{} archived turns", state.profile_snapshot.archive_count),
        );
        if let Some(lang) = state.profile_snapshot.preferred_language {
            pill(ui, p.accent_soft, p.accent, &format!("Language: {}", lang.label()));
        }
        if let Some(tone) = state.profile_snapshot.preferred_tone {
            pill(ui, p.ok_soft, p.ok, &format!("Tone: {}", tone.label()));
        }
    });

    if let Some(status) = &state.memory_status {
        ui.add_space(4.0);
        ui.label(RichText::new(status).small().color(p.muted));
    }

    ui.add_space(8.0);
    ScrollArea::vertical().show(ui, |ui| {
        ui.label(RichText::new("LEARNED HINTS").small().strong().color(p.muted));
        ui.add_space(4.0);
        if state.profile_snapshot.learned_hints.is_empty() {
            Frame::new()
                .fill(p.surface)
                .stroke(Stroke::new(1.0_f32, p.border))
                .corner_radius(CornerRadius::same(10))
                .inner_margin(Margin::same(12))
                .show(ui, |ui| {
                    ui.label(
                        RichText::new("No learned hints yet. Paradox automatically analyzes failures, corrections, and repeated workflows to improve over time.")
                            .small()
                            .color(p.muted),
                    );
                });
        } else {
            for hint in &state.profile_snapshot.learned_hints {
                Frame::new()
                    .fill(p.surface)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(10))
                    .inner_margin(Margin::same(10))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.vertical(|ui| {
                                ui.label(RichText::new(&hint.text).color(p.text));
                                ui.label(
                                    RichText::new(format!("{} · seen {}×", hint.domain, hint.hits))
                                        .small()
                                        .color(p.muted),
                                );
                            });
                            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                if ui
                                    .add(
                                        egui::Button::new(RichText::new("Delete").small().color(Color32::WHITE))
                                            .fill(p.danger),
                                    )
                                    .clicked()
                                {
                                    cmd = Some(UiCommand::DeleteLearnedHint { id: hint.id.clone() });
                                }
                            });
                        });
                    });
                ui.add_space(4.0);
            }
        }

        ui.add_space(12.0);
        ui.label(RichText::new("SAVED FACTS").small().strong().color(p.muted));
        ui.add_space(4.0);
        if state.memory_facts.is_empty() {
            ui.label(
                RichText::new("Say 'remember that my music app is Apple Music' in chat to pin facts here.")
                    .small()
                    .color(p.muted),
            );
        } else {
            for (k, v) in &state.memory_facts {
                Frame::new()
                    .fill(p.surface)
                    .stroke(Stroke::new(1.0_f32, p.border))
                    .corner_radius(CornerRadius::same(8))
                    .inner_margin(Margin::symmetric(10, 6))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new(k).small().strong().color(p.accent));
                            ui.label(RichText::new(v).small().color(p.text));
                        });
                    });
                ui.add_space(3.0);
            }
        }
    });
    cmd
}
