//! Dark Skydive-inspired HUD palette and egui theme configuration.

use egui::{Color32, CornerRadius, Stroke, Style, Visuals};

pub const BG_OBSIDIAN: Color32 = Color32::from_rgb(0x0B, 0x11, 0x20);
pub const BG_SURFACE: Color32 = Color32::from_rgb(0x11, 0x18, 0x27);
pub const BG_ELEVATED: Color32 = Color32::from_rgb(0x1E, 0x29, 0x3B);
pub const BORDER_SLATE: Color32 = Color32::from_rgb(0x33, 0x41, 0x55);

pub const TEXT_PRIMARY: Color32 = Color32::from_rgb(0xF1, 0xF5, 0xF9);
pub const TEXT_MUTED: Color32 = Color32::from_rgb(0x94, 0xA3, 0xB8);

pub const ACCENT_CYAN: Color32 = Color32::from_rgb(0x22, 0xD3, 0xEE);
pub const ACCENT_EMERALD: Color32 = Color32::from_rgb(0x10, 0xB9, 0x81);
pub const ACCENT_AMBER: Color32 = Color32::from_rgb(0xF5, 0x9E, 0x0B);
pub const ACCENT_RED: Color32 = Color32::from_rgb(0xEF, 0x44, 0x44);

pub const BG_EMERALD_TINT: Color32 = Color32::from_rgb(0x06, 0x2A, 0x20);
pub const BG_AMBER_TINT: Color32 = Color32::from_rgb(0x2B, 0x1D, 0x08);
pub const BG_RED_TINT: Color32 = Color32::from_rgb(0x31, 0x11, 0x14);
pub const BG_CYAN_TINT: Color32 = Color32::from_rgb(0x09, 0x29, 0x33);

pub fn apply_theme(ctx: &egui::Context) {
    let mut style = Style::default();
    let mut visuals = Visuals::dark();

    visuals.window_fill = BG_OBSIDIAN;
    visuals.panel_fill = BG_OBSIDIAN;
    visuals.faint_bg_color = BG_SURFACE;
    visuals.extreme_bg_color = Color32::from_rgb(0x07, 0x0C, 0x16);
    visuals.code_bg_color = Color32::from_rgb(0x09, 0x0F, 0x1C);
    visuals.override_text_color = Some(TEXT_PRIMARY);
    visuals.selection.bg_fill = BG_CYAN_TINT;
    visuals.selection.stroke = Stroke::new(1.0_f32, ACCENT_CYAN);

    visuals.widgets.noninteractive.bg_fill = BG_SURFACE;
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, BORDER_SLATE);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(6);

    visuals.widgets.inactive.bg_fill = BG_ELEVATED;
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, BORDER_SLATE);
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.inactive.corner_radius = CornerRadius::same(6);

    visuals.widgets.hovered.bg_fill = Color32::from_rgb(0x27, 0x35, 0x4A);
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, ACCENT_CYAN);
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.hovered.corner_radius = CornerRadius::same(6);

    visuals.widgets.active.bg_fill = BG_CYAN_TINT;
    visuals.widgets.active.bg_stroke = Stroke::new(1.5_f32, ACCENT_CYAN);
    visuals.widgets.active.fg_stroke = Stroke::new(1.0_f32, ACCENT_CYAN);
    visuals.widgets.active.corner_radius = CornerRadius::same(6);

    visuals.window_stroke = Stroke::new(1.0_f32, BORDER_SLATE);
    visuals.window_corner_radius = CornerRadius::same(10);

    style.visuals = visuals;
    style.spacing.item_spacing = egui::vec2(8.0, 8.0);
    style.spacing.button_padding = egui::vec2(12.0, 6.0);
    ctx.set_style(style);
}
