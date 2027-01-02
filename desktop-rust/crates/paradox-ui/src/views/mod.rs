//! Modular V1 *Fluid Graphite* UI views for `paradox-ui`.

pub mod deck;
pub mod forge;
pub mod memory;
pub mod modals;
pub mod models;
pub mod orb;
pub mod settings;

use egui::{Color32, CornerRadius, Frame, Margin, RichText, Stroke};

use crate::theme::ThemePalette;
use crate::worker_voice::VoiceUiState;

pub fn pill(ui: &mut egui::Ui, bg: Color32, fg: Color32, text: &str) {
    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, fg.gamma_multiply(0.35)))
        .corner_radius(CornerRadius::same(99))
        .inner_margin(Margin::symmetric(9, 3))
        .show(ui, |ui| {
            ui.label(RichText::new(text).small().strong().color(fg));
        });
}

pub fn banner(ui: &mut egui::Ui, bg: Color32, fg: Color32, msg: &str) {
    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, fg.gamma_multiply(0.75)))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::symmetric(10, 6))
        .show(ui, |ui| {
            ui.label(RichText::new(msg).small().color(fg));
        });
}

pub fn short_fp(fp: &str) -> &str {
    &fp[..fp.len().min(16)]
}

pub fn voice_pill_style(
    voice: VoiceUiState,
    always_on: bool,
    p: &ThemePalette,
) -> (&'static str, Color32, Color32) {
    if !always_on && matches!(voice, VoiceUiState::Idle | VoiceUiState::Error) {
        return ("Muted", p.elevated, p.muted);
    }
    match voice {
        VoiceUiState::Recording => ("Listening", p.ok_soft, p.ok),
        VoiceUiState::Transcribing => ("Thinking", p.warn_soft, p.warn),
        VoiceUiState::Speaking => ("Speaking", p.accent_soft, p.accent),
        VoiceUiState::Error => ("Mic off", p.danger_soft, p.danger),
        VoiceUiState::Idle => ("Hands-free", p.ok_soft, p.ok),
    }
}

/// Animated aurora core orb used in the V1 activity strip and floating bottom-right companion.
#[allow(clippy::too_many_arguments)]
pub fn draw_core_orb(
    painter: &egui::Painter,
    center: egui::Pos2,
    radius: f32,
    time_s: f64,
    busy: bool,
    voice: VoiceUiState,
    ready: bool,
    hovered: bool,
) {
    let t = time_s as f32;
    let active = busy
        || matches!(
            voice,
            VoiceUiState::Recording | VoiceUiState::Transcribing | VoiceUiState::Speaking
        );
    let speed = if active { 2.8 } else { 1.0 };
    let pulse = 1.0 + (t * speed * 1.3).sin() * if active { 0.07 } else { 0.03 };
    let r = radius * if hovered { 1.05 } else { 1.0 } * pulse;

    let (c1, c2, c3) = if !ready {
        (
            Color32::from_rgb(0xF5, 0x9E, 0x0B),
            Color32::from_rgb(0x3B, 0x82, 0xF6),
            Color32::from_rgb(0x63, 0x66, 0xF1),
        )
    } else if voice == VoiceUiState::Recording {
        (
            Color32::from_rgb(0x30, 0xD1, 0x58),
            Color32::from_rgb(0x06, 0xB6, 0xD4),
            Color32::from_rgb(0x34, 0xD3, 0x99),
        )
    } else if busy || voice == VoiceUiState::Transcribing {
        (
            Color32::from_rgb(0x3B, 0x82, 0xF6),
            Color32::from_rgb(0x9D, 0x8C, 0xFF),
            Color32::from_rgb(0xEC, 0x48, 0x99),
        )
    } else {
        (
            Color32::from_rgb(0x3B, 0x82, 0xF6),
            Color32::from_rgb(0x5A, 0xC8, 0xFA),
            Color32::from_rgb(0x9D, 0x8C, 0xFF),
        )
    };

    painter.circle_filled(center, r * 1.30, c1.gamma_multiply(0.10));
    painter.circle_filled(center, r * 1.12, c2.gamma_multiply(0.18));
    painter.circle_filled(center, r, Color32::from_rgba_unmultiplied(0x0C, 0x0F, 0x14, 245));

    let blobs = [
        (0.0_f32, 0.34_f32, 0.60_f32, c1),
        (2.094_f32, 0.35_f32, 0.56_f32, c2),
        (4.188_f32, 0.31_f32, 0.52_f32, c3),
    ];
    for (phase, orbit_frac, blob_frac, col) in blobs {
        let ang = t * speed + phase;
        let pos = egui::pos2(
            center.x + ang.cos() * r * orbit_frac,
            center.y + (ang * 1.25).sin() * r * orbit_frac,
        );
        painter.circle_filled(pos, r * blob_frac, col.gamma_multiply(0.48));
    }

    painter.circle_filled(
        center,
        r * 0.40,
        Color32::from_rgba_unmultiplied(255, 255, 255, if active { 112 } else { 78 }),
    );
    painter.circle_filled(
        egui::pos2(center.x - r * 0.26, center.y - r * 0.28),
        r * 0.20,
        Color32::from_rgba_unmultiplied(255, 255, 255, 92),
    );
    painter.circle_stroke(
        center,
        r * 0.98,
        Stroke::new(if active { 2.0 } else { 1.4 }, c2.gamma_multiply(0.75)),
    );
}
