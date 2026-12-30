//! Refined Apple HIG dark-mode graphite palette, egui theme, and damped spring helper.

use egui::{Color32, CornerRadius, Stroke, Style, Visuals};

// Quiet graphite foundation with clear tonal elevation (no neon glare).
pub const BG_OBSIDIAN: Color32 = Color32::from_rgb(0x0D, 0x10, 0x16);
pub const BG_SURFACE: Color32 = Color32::from_rgb(0x15, 0x1A, 0x22);
pub const BG_ELEVATED: Color32 = Color32::from_rgb(0x1F, 0x26, 0x32);
pub const BORDER_SLATE: Color32 = Color32::from_rgb(0x2F, 0x39, 0x49);

pub const TEXT_PRIMARY: Color32 = Color32::from_rgb(0xF3, 0xF5, 0xF8);
pub const TEXT_MUTED: Color32 = Color32::from_rgb(0x94, 0xA0, 0xB2);

// Apple dark-mode semantic system colors (calm, legible, accessible).
pub const ACCENT_CYAN: Color32 = Color32::from_rgb(0x3B, 0x93, 0xFF); // System Blue
pub const ACCENT_EMERALD: Color32 = Color32::from_rgb(0x30, 0xD1, 0x58); // System Green
pub const ACCENT_AMBER: Color32 = Color32::from_rgb(0xFF, 0x9F, 0x0A); // System Orange
pub const ACCENT_RED: Color32 = Color32::from_rgb(0xFF, 0x45, 0x3A); // System Red

pub const BG_EMERALD_TINT: Color32 = Color32::from_rgb(0x0F, 0x28, 0x18);
pub const BG_AMBER_TINT: Color32 = Color32::from_rgb(0x2B, 0x1F, 0x0C);
pub const BG_RED_TINT: Color32 = Color32::from_rgb(0x2E, 0x15, 0x16);
pub const BG_CYAN_TINT: Color32 = Color32::from_rgb(0x12, 0x23, 0x38);

pub const SCRIM_DIM: Color32 = Color32::from_rgba_premultiplied(2, 4, 6, 150);

/// Interruptible 1D spring parameterized by Apple's `(damping ratio, response seconds)`.
/// Defaults to critically damped (`damping = 1.0`, `response = 0.30`) for graceful non-bouncy UI.
#[derive(Debug, Clone, Copy)]
pub struct SpringValue {
    value: f32,
    target: f32,
    velocity: f32,
    damping: f32,
    response: f32,
}

impl SpringValue {
    pub fn new(initial: f32, damping: f32, response: f32) -> Self {
        Self {
            value: initial,
            target: initial,
            velocity: 0.0,
            damping: damping.max(0.1),
            response: response.max(0.05),
        }
    }

    pub fn ui_default(initial: f32) -> Self {
        Self::new(initial, 1.0, 0.30)
    }

    pub fn value(&self) -> f32 {
        self.value
    }

    pub fn set_target(&mut self, target: f32) {
        self.target = target;
    }

    pub fn snap(&mut self, value: f32) {
        self.value = value;
        self.target = value;
        self.velocity = 0.0;
    }

    pub fn step(&mut self, dt_sec: f32) -> f32 {
        let clamped_dt = dt_sec.clamp(0.0, 0.05);
        if clamped_dt == 0.0 {
            return self.value;
        }
        let omega = std::f32::consts::TAU / self.response;
        let stiffness = omega * omega;
        let damping_coeff = 2.0 * self.damping * omega;

        let sub_steps = 4;
        let h = clamped_dt / (sub_steps as f32);
        let mut x = self.value;
        let mut v = self.velocity;
        for _ in 0..sub_steps {
            let accel = -stiffness * (x - self.target) - damping_coeff * v;
            v += accel * h;
            x += v * h;
        }
        self.value = x;
        self.velocity = v;

        if self.is_settled(0.002) {
            self.value = self.target;
            self.velocity = 0.0;
        }
        self.value
    }

    pub fn is_settled(&self, eps: f32) -> bool {
        (self.value - self.target).abs() <= eps && self.velocity.abs() <= eps * 5.0
    }
}

pub fn apply_theme(ctx: &egui::Context) {
    let mut style = Style::default();
    let mut visuals = Visuals::dark();

    visuals.window_fill = BG_SURFACE;
    visuals.panel_fill = BG_OBSIDIAN;
    visuals.faint_bg_color = BG_SURFACE;
    visuals.extreme_bg_color = Color32::from_rgb(0x09, 0x0C, 0x11);
    visuals.code_bg_color = Color32::from_rgb(0x0B, 0x0E, 0x14);
    visuals.override_text_color = Some(TEXT_PRIMARY);
    visuals.selection.bg_fill = BG_CYAN_TINT;
    visuals.selection.stroke = Stroke::new(1.0_f32, ACCENT_CYAN);

    // Subtle hairline depth hierarchy: controls (8), cards (12), windows/sheets (14).
    visuals.widgets.noninteractive.bg_fill = BG_SURFACE;
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, BORDER_SLATE);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(8);

    visuals.widgets.inactive.bg_fill = BG_ELEVATED;
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, Color32::from_rgb(0x2B, 0x34, 0x44));
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.inactive.corner_radius = CornerRadius::same(8);

    visuals.widgets.hovered.bg_fill = Color32::from_rgb(0x27, 0x30, 0x40);
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, Color32::from_rgb(0x41, 0x4F, 0x66));
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.hovered.corner_radius = CornerRadius::same(8);

    visuals.widgets.active.bg_fill = BG_CYAN_TINT;
    visuals.widgets.active.bg_stroke = Stroke::new(1.2_f32, ACCENT_CYAN);
    visuals.widgets.active.fg_stroke = Stroke::new(1.0_f32, TEXT_PRIMARY);
    visuals.widgets.active.corner_radius = CornerRadius::same(8);
    visuals.widgets.active.expansion = -0.5; // subtle instant press-in feedback

    visuals.window_stroke = Stroke::new(1.0_f32, Color32::from_rgb(0x36, 0x42, 0x56));
    visuals.window_corner_radius = CornerRadius::same(14);

    style.visuals = visuals;
    style.spacing.item_spacing = egui::vec2(10.0, 8.0);
    style.spacing.button_padding = egui::vec2(13.0, 6.5);
    style.spacing.interact_size.y = 28.0;
    style.animation_time = 0.16;
    ctx.set_style(style);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn spring_converges_without_overshoot_when_critically_damped() {
        let mut s = SpringValue::ui_default(0.0);
        s.set_target(100.0);
        let mut max_seen = 0.0_f32;
        for _ in 0..120 {
            let v = s.step(1.0 / 60.0);
            if v > max_seen {
                max_seen = v;
            }
        }
        assert!(max_seen <= 100.5, "critically damped spring overshot to {max_seen}");
        assert!((s.value() - 100.0).abs() <= 0.05);
        assert!(s.is_settled(0.05));
    }

    #[test]
    fn spring_retarget_preserves_live_position_and_velocity() {
        let mut s = SpringValue::ui_default(0.0);
        s.set_target(100.0);
        for _ in 0..5 {
            s.step(1.0 / 60.0);
        }
        let mid = s.value();
        assert!(mid > 1.0 && mid < 99.0);
        s.set_target(0.0);
        assert_eq!(s.value(), mid, "retarget must preserve presentation value");
        let after = s.step(1.0 / 60.0);
        assert!(after < mid + 20.0 && after.is_finite());
    }

    #[test]
    fn spring_clamps_large_dt_safely() {
        let mut s = SpringValue::ui_default(0.0);
        s.set_target(1.0);
        let v = s.step(5.0);
        assert!(v.is_finite());
        assert!(v >= 0.0 && v <= 1.2);
        s.snap(42.0);
        assert_eq!(s.value(), 42.0);
        assert!(s.is_settled(0.001));
    }
}
