//! PARADOX v1 *Fluid Graphite* design tokens, 7 switchable accent themes, and damped spring helper.

use egui::{Color32, CornerRadius, Stroke, Style, Visuals};
use serde::{Deserialize, Serialize};

/// All 7 PARADOX v1 accent/surface themes ported directly from `paradox/server/static/styles.css`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThemeId {
    #[default]
    Graphite,
    Midnight,
    Emerald,
    Amber,
    Crimson,
    Slate,
    Frost,
}

impl ThemeId {
    pub fn all() -> [Self; 7] {
        [
            Self::Graphite,
            Self::Midnight,
            Self::Emerald,
            Self::Amber,
            Self::Crimson,
            Self::Slate,
            Self::Frost,
        ]
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Graphite => "Graphite Blue",
            Self::Midnight => "Midnight Violet",
            Self::Emerald => "Forest Green",
            Self::Amber => "Warm Amber",
            Self::Crimson => "Crimson",
            Self::Slate => "Slate Cyan",
            Self::Frost => "Light (Frost)",
        }
    }

    pub fn swatch(self) -> Color32 {
        match self {
            Self::Graphite => Color32::from_rgb(0x3B, 0x82, 0xF6),
            Self::Midnight => Color32::from_rgb(0x9D, 0x8C, 0xFF),
            Self::Emerald => Color32::from_rgb(0x30, 0xD1, 0x58),
            Self::Amber => Color32::from_rgb(0xFF, 0x9F, 0x0A),
            Self::Crimson => Color32::from_rgb(0xFF, 0x45, 0x3A),
            Self::Slate => Color32::from_rgb(0x5A, 0xC8, 0xFA),
            Self::Frost => Color32::from_rgb(0xE5, 0xE7, 0xEB),
        }
    }

    pub fn is_light(self) -> bool {
        self == Self::Frost
    }

    pub fn palette(self) -> ThemePalette {
        match self {
            Self::Graphite => ThemePalette::dark(
                Color32::from_rgb(0x0C, 0x0F, 0x14),
                Color32::from_rgb(0x14, 0x18, 0x20),
                Color32::from_rgb(0x1C, 0x22, 0x2D),
                Color32::from_rgb(0x25, 0x2D, 0x3B),
                Color32::from_rgb(0x3B, 0x82, 0xF6),
                Color32::from_rgb(0x16, 0x25, 0x3D),
            ),
            Self::Midnight => ThemePalette::dark(
                Color32::from_rgb(0x0D, 0x0B, 0x15),
                Color32::from_rgb(0x15, 0x12, 0x24),
                Color32::from_rgb(0x1E, 0x1A, 0x33),
                Color32::from_rgb(0x28, 0x23, 0x42),
                Color32::from_rgb(0x9D, 0x8C, 0xFF),
                Color32::from_rgb(0x24, 0x1F, 0x3F),
            ),
            Self::Emerald => ThemePalette::dark(
                Color32::from_rgb(0x0A, 0x12, 0x10),
                Color32::from_rgb(0x10, 0x1D, 0x19),
                Color32::from_rgb(0x17, 0x29, 0x23),
                Color32::from_rgb(0x1F, 0x35, 0x2E),
                Color32::from_rgb(0x30, 0xD1, 0x58),
                Color32::from_rgb(0x12, 0x30, 0x21),
            ),
            Self::Amber => ThemePalette::dark(
                Color32::from_rgb(0x12, 0x0E, 0x09),
                Color32::from_rgb(0x1C, 0x16, 0x0E),
                Color32::from_rgb(0x27, 0x1F, 0x14),
                Color32::from_rgb(0x33, 0x28, 0x1A),
                Color32::from_rgb(0xFF, 0x9F, 0x0A),
                Color32::from_rgb(0x33, 0x24, 0x0F),
            ),
            Self::Crimson => ThemePalette::dark(
                Color32::from_rgb(0x13, 0x0B, 0x0E),
                Color32::from_rgb(0x1E, 0x12, 0x16),
                Color32::from_rgb(0x29, 0x18, 0x1E),
                Color32::from_rgb(0x36, 0x20, 0x27),
                Color32::from_rgb(0xFF, 0x45, 0x3A),
                Color32::from_rgb(0x36, 0x19, 0x1B),
            ),
            Self::Slate => ThemePalette::dark(
                Color32::from_rgb(0x0B, 0x11, 0x17),
                Color32::from_rgb(0x12, 0x1B, 0x25),
                Color32::from_rgb(0x1A, 0x25, 0x33),
                Color32::from_rgb(0x22, 0x30, 0x42),
                Color32::from_rgb(0x5A, 0xC8, 0xFA),
                Color32::from_rgb(0x15, 0x2B, 0x39),
            ),
            Self::Frost => ThemePalette {
                is_light: true,
                bg: Color32::from_rgb(0xF4, 0xF5, 0xF7),
                surface: Color32::from_rgb(0xFF, 0xFF, 0xFF),
                elevated: Color32::from_rgb(0xEC, 0xEE, 0xF2),
                hover: Color32::from_rgb(0xE2, 0xE5, 0xEB),
                border: Color32::from_rgba_unmultiplied(15, 23, 42, 22),
                border_strong: Color32::from_rgba_unmultiplied(15, 23, 42, 38),
                text: Color32::from_rgb(0x11, 0x18, 0x27),
                muted: Color32::from_rgb(0x52, 0x60, 0x72),
                accent: Color32::from_rgb(0x00, 0x7A, 0xFF),
                accent_soft: Color32::from_rgb(0xE3, 0xF0, 0xFF),
                ok: Color32::from_rgb(0x1E, 0x9E, 0x37),
                ok_soft: Color32::from_rgb(0xE6, 0xF7, 0xEA),
                warn: Color32::from_rgb(0xB4, 0x69, 0x00),
                warn_soft: Color32::from_rgb(0xFF, 0xF3, 0xDB),
                danger: Color32::from_rgb(0xC6, 0x28, 0x28),
                danger_soft: Color32::from_rgb(0xFD, 0xEC, 0xEC),
                scrim: Color32::from_rgba_premultiplied(15, 23, 42, 72),
                orb_bg: Color32::from_rgba_unmultiplied(0xFF, 0xFF, 0xFF, 244),
            },
        }
    }
}

/// Complete resolved color set for one active [`ThemeId`].
#[derive(Debug, Clone, Copy)]
pub struct ThemePalette {
    pub is_light: bool,
    pub bg: Color32,
    pub surface: Color32,
    pub elevated: Color32,
    pub hover: Color32,
    pub border: Color32,
    pub border_strong: Color32,
    pub text: Color32,
    pub muted: Color32,
    pub accent: Color32,
    pub accent_soft: Color32,
    pub ok: Color32,
    pub ok_soft: Color32,
    pub warn: Color32,
    pub warn_soft: Color32,
    pub danger: Color32,
    pub danger_soft: Color32,
    pub scrim: Color32,
    pub orb_bg: Color32,
}

impl ThemePalette {
    fn dark(
        bg: Color32,
        surface: Color32,
        elevated: Color32,
        hover: Color32,
        accent: Color32,
        accent_soft: Color32,
    ) -> Self {
        Self {
            is_light: false,
            bg,
            surface,
            elevated,
            hover,
            border: Color32::from_rgba_unmultiplied(255, 255, 255, 22),
            border_strong: Color32::from_rgba_unmultiplied(255, 255, 255, 38),
            text: Color32::from_rgb(0xF3, 0xF5, 0xF8),
            muted: Color32::from_rgb(0x93, 0xA0, 0xB2),
            accent,
            accent_soft,
            ok: Color32::from_rgb(0x30, 0xD1, 0x58),
            ok_soft: Color32::from_rgb(0x10, 0x2B, 0x1A),
            warn: Color32::from_rgb(0xFF, 0x9F, 0x0A),
            warn_soft: Color32::from_rgb(0x2D, 0x20, 0x0D),
            danger: Color32::from_rgb(0xFF, 0x45, 0x3A),
            danger_soft: Color32::from_rgb(0x2F, 0x15, 0x17),
            scrim: Color32::from_rgba_premultiplied(4, 6, 10, 145),
            orb_bg: Color32::from_rgba_unmultiplied(0x10, 0x14, 0x1B, 240),
        }
    }
}

/// Interruptible 1D critically damped spring helper (`damping = 1.0`, `response = 0.30`).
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

pub fn apply_theme(ctx: &egui::Context, theme_id: ThemeId) {
    let p = theme_id.palette();
    let mut style = Style::default();
    let mut visuals = if p.is_light {
        Visuals::light()
    } else {
        Visuals::dark()
    };

    visuals.window_fill = p.surface;
    visuals.panel_fill = p.bg;
    visuals.faint_bg_color = p.surface;
    visuals.extreme_bg_color = if p.is_light {
        Color32::from_rgb(0xFF, 0xFF, 0xFF)
    } else {
        Color32::from_rgb(0x09, 0x0C, 0x11)
    };
    visuals.code_bg_color = p.elevated;
    visuals.override_text_color = Some(p.text);
    visuals.selection.bg_fill = p.accent_soft;
    visuals.selection.stroke = Stroke::new(1.0_f32, p.accent);

    visuals.widgets.noninteractive.bg_fill = p.surface;
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, p.border);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, p.text);
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(8);

    visuals.widgets.inactive.bg_fill = p.elevated;
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, p.border_strong);
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, p.text);
    visuals.widgets.inactive.corner_radius = CornerRadius::same(8);

    visuals.widgets.hovered.bg_fill = p.hover;
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, p.accent.gamma_multiply(0.55));
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, p.text);
    visuals.widgets.hovered.corner_radius = CornerRadius::same(8);

    visuals.widgets.active.bg_fill = p.accent_soft;
    visuals.widgets.active.bg_stroke = Stroke::new(1.2_f32, p.accent);
    visuals.widgets.active.fg_stroke = Stroke::new(1.0_f32, p.text);
    visuals.widgets.active.corner_radius = CornerRadius::same(8);
    visuals.widgets.active.expansion = -0.5;

    visuals.window_stroke = Stroke::new(1.0_f32, p.border_strong);
    visuals.window_corner_radius = CornerRadius::same(14);

    style.visuals = visuals;
    style.spacing.item_spacing = egui::vec2(8.0, 8.0);
    style.spacing.button_padding = egui::vec2(12.0, 6.0);
    style.spacing.interact_size.y = 28.0;
    style.animation_time = 0.16;
    ctx.set_style(style);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_seven_v1_themes_apply_exact_accents() {
        assert_eq!(ThemeId::all().len(), 7);
        assert_eq!(ThemeId::Graphite.palette().accent, Color32::from_rgb(0x3B, 0x82, 0xF6));
        assert_eq!(ThemeId::Midnight.palette().accent, Color32::from_rgb(0x9D, 0x8C, 0xFF));
        assert_eq!(ThemeId::Emerald.palette().accent, Color32::from_rgb(0x30, 0xD1, 0x58));
        assert_eq!(ThemeId::Amber.palette().accent, Color32::from_rgb(0xFF, 0x9F, 0x0A));
        assert_eq!(ThemeId::Crimson.palette().accent, Color32::from_rgb(0xFF, 0x45, 0x3A));
        assert_eq!(ThemeId::Slate.palette().accent, Color32::from_rgb(0x5A, 0xC8, 0xFA));
        let frost = ThemeId::Frost.palette();
        assert_eq!(frost.accent, Color32::from_rgb(0x00, 0x7A, 0xFF));
        assert_eq!(frost.bg, Color32::from_rgb(0xF4, 0xF5, 0xF7));
        assert!(frost.is_light);
    }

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
        assert!(max_seen <= 100.5);
        assert!((s.value() - 100.0).abs() <= 0.05);
        assert!(s.is_settled(0.05));
    }

    #[test]
    fn spring_retarget_and_clamp() {
        let mut s = SpringValue::ui_default(0.0);
        s.set_target(100.0);
        for _ in 0..5 {
            s.step(1.0 / 60.0);
        }
        let mid = s.value();
        s.set_target(0.0);
        assert_eq!(s.value(), mid);
        let v = s.step(5.0);
        assert!(v.is_finite());
        s.snap(42.0);
        assert_eq!(s.value(), 42.0);
    }
}
