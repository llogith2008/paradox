//! Floating click-through PARADOX cursor overlay.
//!
//! - Windows: dedicated Win32 layered topmost click-through window
//!   (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`)
//!   with `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` (`0x11`) so GDI screen
//!   captures never see PARADOX's own cursor, ripple, trail, or action pill.
//! - Linux: lightweight non-panicking handle preserving animation state without C dev headers
//!   or requiring a display server on headless CI.

use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

#[cfg(target_os = "windows")]
use std::thread::JoinHandle;

const MOVE_DURATION: Duration = Duration::from_millis(220);
const FADE_DURATION: Duration = Duration::from_millis(320);
const RIPPLE_DURATION: Duration = Duration::from_millis(560);
const TRAIL_DURATION: Duration = Duration::from_millis(1_600);
const MIN_DURATION_MS: u64 = 150;
const MAX_DURATION_MS: u64 = 10_000;
const DEFAULT_DURATION_MS: u64 = 900;
const MAX_LABEL_CHARS: usize = 24;
const MAX_TRAIL_POINTS: usize = 500;
const MAX_CANVAS_W: i32 = 2_560;
const MAX_CANVAS_H: i32 = 1_600;
const CLICK_RIPPLE_MAX_RADIUS: f32 = 46.0;

#[cfg(target_os = "windows")]
const WDA_EXCLUDEFROMCAPTURE: u32 = 0x0000_0011;
#[cfg(target_os = "windows")]
const FRAME_INTERVAL: Duration = Duration::from_millis(16);

/// Shared animation state driving both the Win32 renderer and headless tests.
#[derive(Debug, Clone)]
pub(crate) struct OverlayState {
    pub enabled: bool,
    pub visible: bool,
    pub start_x: f32,
    pub start_y: f32,
    pub target_x: f32,
    pub target_y: f32,
    pub move_started: Instant,
    pub expires_at: Instant,
    pub label: String,
    pub ripple_started: Option<Instant>,
    pub ripple_x: f32,
    pub ripple_y: f32,
    pub trail_points: Vec<[i32; 2]>,
    pub trail_expires_at: Option<Instant>,
    pub has_position: bool,
    pub shutdown: bool,
}

impl OverlayState {
    fn new(now: Instant) -> Self {
        Self {
            enabled: true,
            visible: false,
            start_x: 0.0,
            start_y: 0.0,
            target_x: 0.0,
            target_y: 0.0,
            move_started: now,
            expires_at: now,
            label: String::new(),
            ripple_started: None,
            ripple_x: 0.0,
            ripple_y: 0.0,
            trail_points: Vec::new(),
            trail_expires_at: None,
            has_position: false,
            shutdown: false,
        }
    }

    pub(crate) fn move_to(&mut self, x: i32, y: i32, label: String, duration_ms: u64, now: Instant) {
        if !self.enabled {
            return;
        }
        let (cur_x, cur_y) = if self.has_position {
            self.interpolate_pos(now)
        } else {
            (x as f32, y as f32)
        };
        // Emit a smooth glowing comet trail whenever the PARADOX cursor travels > 24px.
        let dist_sq = (x as f32 - cur_x).powi(2) + (y as f32 - cur_y).powi(2);
        if self.has_position && dist_sq > 24.0 * 24.0 {
            self.trail_points = vec![[cur_x.round() as i32, cur_y.round() as i32], [x, y]];
            self.trail_expires_at = Some(now + Duration::from_millis(900));
        }
        self.start_x = cur_x;
        self.start_y = cur_y;
        self.target_x = x as f32;
        self.target_y = y as f32;
        self.move_started = now;
        let clamped_ms = if duration_ms == 0 {
            DEFAULT_DURATION_MS
        } else {
            duration_ms.clamp(MIN_DURATION_MS, MAX_DURATION_MS)
        };
        self.expires_at = now + Duration::from_millis(clamped_ms);
        self.label = sanitize_label(&label);
        self.has_position = true;
        self.visible = true;
    }

    pub(crate) fn pulse_click(&mut self, x: i32, y: i32, label: String, now: Instant) {
        if !self.enabled {
            return;
        }
        let effective_label = if label.trim().is_empty() {
            "CLICK".to_string()
        } else {
            label
        };
        self.move_to(x, y, effective_label, DEFAULT_DURATION_MS, now);
        self.ripple_started = Some(now);
        self.ripple_x = x as f32;
        self.ripple_y = y as f32;
    }

    pub(crate) fn show_trail(&mut self, points: Vec<[i32; 2]>, label: String, now: Instant) {
        if !self.enabled || points.len() < 2 {
            return;
        }
        let capped: Vec<[i32; 2]> = points.into_iter().take(MAX_TRAIL_POINTS).collect();
        let last = capped[capped.len() - 1];
        let effective_label = if label.trim().is_empty() {
            "PATH".to_string()
        } else {
            label
        };
        self.trail_points = capped;
        self.trail_expires_at = Some(now + TRAIL_DURATION);
        self.move_to(last[0], last[1], effective_label, 1_500, now);
    }

    pub(crate) fn set_enabled(&mut self, enabled: bool) {
        self.enabled = enabled;
        if !enabled {
            self.hide();
        }
    }

    pub(crate) fn hide(&mut self) {
        self.visible = false;
        self.ripple_started = None;
        self.trail_points.clear();
        self.trail_expires_at = None;
    }

    pub(crate) fn interpolate_pos(&self, now: Instant) -> (f32, f32) {
        let elapsed = now.saturating_duration_since(self.move_started);
        let t = (elapsed.as_secs_f32() / MOVE_DURATION.as_secs_f32()).clamp(0.0, 1.0);
        let eased = ease_out_cubic(t);
        let x = self.start_x + (self.target_x - self.start_x) * eased;
        let y = self.start_y + (self.target_y - self.start_y) * eased;
        (x, y)
    }

    pub(crate) fn cursor_opacity(&self, now: Instant) -> f32 {
        if !self.enabled || !self.visible || now >= self.expires_at {
            return 0.0;
        }
        let rem = self.expires_at.saturating_duration_since(now);
        if rem < FADE_DURATION {
            (rem.as_secs_f32() / FADE_DURATION.as_secs_f32()).clamp(0.0, 1.0)
        } else {
            1.0
        }
    }

    pub(crate) fn ripple_progress(&self, now: Instant) -> Option<f32> {
        if !self.enabled || !self.visible {
            return None;
        }
        let started = self.ripple_started?;
        let elapsed = now.saturating_duration_since(started);
        if elapsed >= RIPPLE_DURATION {
            None
        } else {
            Some((elapsed.as_secs_f32() / RIPPLE_DURATION.as_secs_f32()).clamp(0.0, 1.0))
        }
    }

    pub(crate) fn trail_opacity(&self, now: Instant) -> f32 {
        if !self.enabled || !self.visible || self.trail_points.len() < 2 {
            return 0.0;
        }
        let Some(expires) = self.trail_expires_at else {
            return 0.0;
        };
        if now >= expires {
            return 0.0;
        }
        let rem = expires.saturating_duration_since(now);
        if rem < FADE_DURATION {
            (rem.as_secs_f32() / FADE_DURATION.as_secs_f32()).clamp(0.0, 1.0)
        } else {
            1.0
        }
    }

    pub(crate) fn is_idle(&self, now: Instant) -> bool {
        !self.enabled
            || !self.visible
            || (self.cursor_opacity(now) <= 0.001
                && self.ripple_progress(now).is_none()
                && self.trail_opacity(now) <= 0.001)
    }

    #[cfg(any(target_os = "windows", test))]
    pub(crate) fn clear_expired(&mut self, now: Instant) {
        if self.ripple_progress(now).is_none() {
            self.ripple_started = None;
        }
        if self.trail_opacity(now) <= 0.001 {
            self.trail_points.clear();
            self.trail_expires_at = None;
        }
        if self.is_idle(now) {
            self.visible = false;
        }
    }
}

pub(crate) fn ease_out_cubic(t: f32) -> f32 {
    let u = 1.0 - t.clamp(0.0, 1.0);
    1.0 - u * u * u
}

pub(crate) fn sanitize_label(raw: &str) -> String {
    let trimmed = raw.trim();
    let mut out = String::with_capacity(trimmed.len().min(MAX_LABEL_CHARS));
    for ch in trimmed.chars() {
        if out.len() >= MAX_LABEL_CHARS {
            break;
        }
        if ch.is_ascii() && !ch.is_ascii_control() {
            out.push(ch.to_ascii_uppercase());
        }
    }
    out
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct OverlayBounds {
    pub left: i32,
    pub top: i32,
    pub width: i32,
    pub height: i32,
}

#[cfg_attr(target_os = "linux", allow(dead_code))]
pub(crate) fn compute_overlay_bounds(
    state: &OverlayState,
    now: Instant,
    screen_left: i32,
    screen_top: i32,
    screen_w: i32,
    screen_h: i32,
) -> Option<OverlayBounds> {
    if state.is_idle(now) {
        return None;
    }

    let mut min_x = i32::MAX;
    let mut min_y = i32::MAX;
    let mut max_x = i32::MIN;
    let mut max_y = i32::MIN;

    let mut expand = |x0: i32, y0: i32, x1: i32, y1: i32| {
        min_x = min_x.min(x0);
        min_y = min_y.min(y0);
        max_x = max_x.max(x1);
        max_y = max_y.max(y1);
    };

    if state.cursor_opacity(now) > 0.001 {
        let (cx, cy) = state.interpolate_pos(now);
        let pill_w = if state.label.is_empty() {
            42
        } else {
            (state.label.len() as i32) * 6 + 44
        };
        expand(
            cx.floor() as i32 - 28,
            cy.floor() as i32 - 28,
            cx.ceil() as i32 + pill_w,
            cy.ceil() as i32 + 54,
        );
    }

    if state.ripple_progress(now).is_some() {
        let pad = CLICK_RIPPLE_MAX_RADIUS.ceil() as i32 + 8;
        expand(
            state.ripple_x.floor() as i32 - pad,
            state.ripple_y.floor() as i32 - pad,
            state.ripple_x.ceil() as i32 + pad,
            state.ripple_y.ceil() as i32 + pad,
        );
    }

    if state.trail_opacity(now) > 0.001 {
        for &[px, py] in &state.trail_points {
            expand(px - 14, py - 14, px + 14, py + 14);
        }
    }

    if min_x >= max_x || min_y >= max_y {
        return None;
    }

    let s_right = screen_left.saturating_add(screen_w.max(1));
    let s_bottom = screen_top.saturating_add(screen_h.max(1));
    let left = min_x.clamp(screen_left, s_right.saturating_sub(1));
    let top = min_y.clamp(screen_top, s_bottom.saturating_sub(1));
    let right = max_x.clamp(left.saturating_add(1), s_right);
    let bottom = max_y.clamp(top.saturating_add(1), s_bottom);
    let width = (right - left).clamp(1, MAX_CANVAS_W);
    let height = (bottom - top).clamp(1, MAX_CANVAS_H);
    Some(OverlayBounds {
        left,
        top,
        width,
        height,
    })
}

struct SharedOverlay {
    state: Mutex<OverlayState>,
    cv: Condvar,
}

impl SharedOverlay {
    fn new() -> Self {
        Self {
            state: Mutex::new(OverlayState::new(Instant::now())),
            cv: Condvar::new(),
        }
    }

    fn update<F: FnOnce(&mut OverlayState)>(&self, f: F) {
        if let Ok(mut guard) = self.state.lock() {
            f(&mut guard);
            self.cv.notify_all();
        }
    }
}

struct OverlayInner {
    shared: Arc<SharedOverlay>,
    #[cfg(target_os = "windows")]
    thread: Mutex<Option<JoinHandle<()>>>,
}

impl Drop for OverlayInner {
    fn drop(&mut self) {
        self.shared.update(|s| {
            s.shutdown = true;
            s.visible = false;
        });
        #[cfg(target_os = "windows")]
        if let Ok(mut slot) = self.thread.lock() {
            if let Some(handle) = slot.take() {
                let _ = handle.join();
            }
        }
    }
}

/// Thread-safe handle to PARADOX's click-through floating cursor overlay.
#[derive(Clone)]
pub struct CursorOverlayHandle {
    inner: Arc<OverlayInner>,
}

impl Default for CursorOverlayHandle {
    fn default() -> Self {
        Self::new()
    }
}

impl CursorOverlayHandle {
    /// Create a new overlay handle. On Windows this spawns the layered `WDA_EXCLUDEFROMCAPTURE`
    /// overlay thread; on Linux it runs cleanly as a lightweight no-display state handle.
    pub fn new() -> Self {
        let shared = Arc::new(SharedOverlay::new());
        #[cfg(target_os = "windows")]
        let thread = {
            let worker_shared = Arc::clone(&shared);
            std::thread::Builder::new()
                .name("paradox-cursor-overlay".into())
                .spawn(move || win32::overlay_thread_main(worker_shared))
                .ok()
        };
        Self {
            inner: Arc::new(OverlayInner {
                shared,
                #[cfg(target_os = "windows")]
                thread: Mutex::new(thread),
            }),
        }
    }

    /// Smoothly glide the floating cursor to `(x, y)` with an optional short action label.
    pub fn move_to(&self, x: i32, y: i32, label: String, duration_ms: u64) {
        #[cfg(target_os = "linux")]
        tracing::trace!(x, y, label = %label, duration_ms, "cursor overlay move_to");
        let now = Instant::now();
        self.inner
            .shared
            .update(|s| s.move_to(x, y, label, duration_ms, now));
    }

    /// Glide to `(x, y)` and play an expanding cyan click ripple.
    pub fn pulse_click(&self, x: i32, y: i32, label: String) {
        #[cfg(target_os = "linux")]
        tracing::trace!(x, y, label = %label, "cursor overlay pulse_click");
        let now = Instant::now();
        self.inner
            .shared
            .update(|s| s.pulse_click(x, y, label, now));
    }

    /// Render a glowing polyline trail for drag/draw actions.
    pub fn show_trail(&self, points: Vec<[i32; 2]>, label: String) {
        #[cfg(target_os = "linux")]
        tracing::trace!(points = points.len(), label = %label, "cursor overlay show_trail");
        let now = Instant::now();
        self.inner
            .shared
            .update(|s| s.show_trail(points, label, now));
    }

    /// Enable or disable rendering of the floating cursor overlay.
    pub fn set_enabled(&self, enabled: bool) {
        self.inner.shared.update(|s| s.set_enabled(enabled));
    }

    /// Immediately hide the floating cursor, ripple, and trail.
    pub fn hide(&self) {
        self.inner.shared.update(|s| s.hide());
    }

    #[cfg(test)]
    fn snapshot(&self) -> OverlayState {
        self.inner.shared.state.lock().unwrap().clone()
    }
}

/// Enable Per-Monitor DPI Awareness v2 before creating the `eframe` window on Windows.
pub fn ensure_dpi_aware() {
    #[cfg(target_os = "windows")]
    win32::ensure_dpi_aware();
}

/// Exclude PARADOX's own top-level window(s) from GDI capture (`WDA_EXCLUDEFROMCAPTURE`)
/// so screenshots and live streams never see the floating bar covering target apps.
/// Returns `true` when at least one main window accepted capture exclusion.
pub fn apply_main_window_capture_exclusion() -> bool {
    #[cfg(target_os = "windows")]
    {
        return win32::exclude_current_process_windows();
    }
    #[cfg(not(target_os = "windows"))]
    {
        false
    }
}

/// Premultiplied-alpha BGRA32 pixel canvas suitable for Win32 `UpdateLayeredWindow`.
#[cfg(any(target_os = "windows", test))]
pub(crate) struct PixelCanvas {
    pub width: i32,
    pub height: i32,
    /// Pixels stored as `0xAARRGGBB` (little-endian BGRA bytes) with premultiplied RGB.
    pub pixels: Vec<u32>,
}

#[cfg(any(target_os = "windows", test))]
impl PixelCanvas {
    pub(crate) fn new(width: i32, height: i32) -> Self {
        let w = width.max(1);
        let h = height.max(1);
        let count = (w as usize).saturating_mul(h as usize);
        Self {
            width: w,
            height: h,
            pixels: vec![0u32; count],
        }
    }

    pub(crate) fn clear(&mut self) {
        self.pixels.fill(0);
    }

    #[inline]
    fn blend_px(&mut self, x: i32, y: i32, r: u8, g: u8, b: u8, alpha: f32) {
        if x < 0 || y < 0 || x >= self.width || y >= self.height {
            return;
        }
        let sa = alpha.clamp(0.0, 1.0);
        if sa <= 0.002 {
            return;
        }
        let idx = (y as usize) * (self.width as usize) + (x as usize);
        let dst = self.pixels[idx];
        let da = ((dst >> 24) & 0xff) as f32;
        let dr = ((dst >> 16) & 0xff) as f32;
        let dg = ((dst >> 8) & 0xff) as f32;
        let db = (dst & 0xff) as f32;

        let inv = 1.0 - sa;
        let out_a = (sa * 255.0 + da * inv).clamp(0.0, 255.0);
        let out_r = (r as f32 * sa + dr * inv).clamp(0.0, out_a);
        let out_g = (g as f32 * sa + dg * inv).clamp(0.0, out_a);
        let out_b = (b as f32 * sa + db * inv).clamp(0.0, out_a);

        self.pixels[idx] = ((out_a.round() as u32) << 24)
            | ((out_r.round() as u32) << 16)
            | ((out_g.round() as u32) << 8)
            | (out_b.round() as u32);
    }

    fn draw_ring(&mut self, cx: f32, cy: f32, radius: f32, thickness: f32, rgb: (u8, u8, u8), alpha: f32) {
        if alpha <= 0.002 || radius <= 0.0 {
            return;
        }
        let outer = radius + thickness + 1.5;
        let x0 = (cx - outer).floor() as i32;
        let x1 = (cx + outer).ceil() as i32;
        let y0 = (cy - outer).floor() as i32;
        let y1 = (cy + outer).ceil() as i32;
        let half_t = thickness * 0.5;
        for py in y0.max(0)..=y1.min(self.height - 1) {
            for px in x0.max(0)..=x1.min(self.width - 1) {
                let d = ((px as f32 - cx).powi(2) + (py as f32 - cy).powi(2)).sqrt();
                let dist = (d - radius).abs();
                if dist <= half_t + 1.0 {
                    let edge = (1.0 - ((dist - half_t).max(0.0))).clamp(0.0, 1.0);
                    self.blend_px(px, py, rgb.0, rgb.1, rgb.2, alpha * edge);
                }
            }
        }
    }

    fn draw_filled_circle(&mut self, cx: f32, cy: f32, radius: f32, rgb: (u8, u8, u8), alpha: f32, soft: bool) {
        if alpha <= 0.002 || radius <= 0.0 {
            return;
        }
        let x0 = (cx - radius - 1.0).floor() as i32;
        let x1 = (cx + radius + 1.0).ceil() as i32;
        let y0 = (cy - radius - 1.0).floor() as i32;
        let y1 = (cy + radius + 1.0).ceil() as i32;
        for py in y0.max(0)..=y1.min(self.height - 1) {
            for px in x0.max(0)..=x1.min(self.width - 1) {
                let d = ((px as f32 - cx).powi(2) + (py as f32 - cy).powi(2)).sqrt();
                if d <= radius + 0.5 {
                    let falloff = if soft {
                        let norm = (d / radius).clamp(0.0, 1.0);
                        (1.0 - norm) * (1.0 - norm)
                    } else {
                        (radius + 0.5 - d).clamp(0.0, 1.0)
                    };
                    self.blend_px(px, py, rgb.0, rgb.1, rgb.2, alpha * falloff);
                }
            }
        }
    }

    fn draw_segment(&mut self, x0: f32, y0: f32, x1: f32, y1: f32, half_width: f32, rgb: (u8, u8, u8), alpha: f32) {
        let min_x = (x0.min(x1) - half_width - 2.0).floor() as i32;
        let max_x = (x0.max(x1) + half_width + 2.0).ceil() as i32;
        let min_y = (y0.min(y1) - half_width - 2.0).floor() as i32;
        let max_y = (y0.max(y1) + half_width + 2.0).ceil() as i32;
        let dx = x1 - x0;
        let dy = y1 - y0;
        let len_sq = dx * dx + dy * dy;

        for py in min_y.max(0)..=max_y.min(self.height - 1) {
            for px in min_x.max(0)..=max_x.min(self.width - 1) {
                let t = if len_sq <= 1e-4 {
                    0.0
                } else {
                    (((px as f32 - x0) * dx + (py as f32 - y0) * dy) / len_sq).clamp(0.0, 1.0)
                };
                let proj_x = x0 + t * dx;
                let proj_y = y0 + t * dy;
                let dist = ((px as f32 - proj_x).powi(2) + (py as f32 - proj_y).powi(2)).sqrt();
                if dist <= half_width + 1.0 {
                    let edge = (1.0 - (dist - half_width).max(0.0)).clamp(0.0, 1.0);
                    self.blend_px(px, py, rgb.0, rgb.1, rgb.2, alpha * edge);
                }
            }
        }
    }

    fn draw_rounded_rect(
        &mut self,
        x: i32,
        y: i32,
        w: i32,
        h: i32,
        radius: f32,
        fill_rgb: (u8, u8, u8),
        fill_a: f32,
        border_rgb: (u8, u8, u8),
        border_a: f32,
    ) {
        let r = radius.min(w as f32 * 0.5).min(h as f32 * 0.5);
        for py in y.max(0)..(y + h).min(self.height) {
            for px in x.max(0)..(x + w).min(self.width) {
                let lx = (px - x) as f32 + 0.5;
                let ly = (py - y) as f32 + 0.5;
                let cx = lx.clamp(r, w as f32 - r);
                let cy = ly.clamp(r, h as f32 - r);
                let d = ((lx - cx).powi(2) + (ly - cy).powi(2)).sqrt();
                if d <= r {
                    if d >= r - 1.3 {
                        self.blend_px(px, py, border_rgb.0, border_rgb.1, border_rgb.2, border_a);
                    } else {
                        self.blend_px(px, py, fill_rgb.0, fill_rgb.1, fill_rgb.2, fill_a);
                    }
                }
            }
        }
    }

    fn draw_polygon(&mut self, pts: &[(f32, f32)], rgb: (u8, u8, u8), alpha: f32) {
        let mut min_y = f32::MAX;
        let mut max_y = f32::MIN;
        let mut min_x = f32::MAX;
        let mut max_x = f32::MIN;
        for &(px, py) in pts {
            min_x = min_x.min(px);
            max_x = max_x.max(px);
            min_y = min_y.min(py);
            max_y = max_y.max(py);
        }
        for py in (min_y.floor() as i32).max(0)..=(max_y.ceil() as i32).min(self.height - 1) {
            let fy = py as f32 + 0.5;
            for px in (min_x.floor() as i32).max(0)..=(max_x.ceil() as i32).min(self.width - 1) {
                let fx = px as f32 + 0.5;
                if point_in_polygon(fx, fy, pts) {
                    self.blend_px(px, py, rgb.0, rgb.1, rgb.2, alpha);
                }
            }
        }
    }

    fn draw_text_5x7(&mut self, x: i32, y: i32, text: &str, rgb: (u8, u8, u8), alpha: f32) {
        let mut pen_x = x;
        for ch in text.chars() {
            let rows = glyph_5x7(ch);
            for (ry, bits) in rows.iter().enumerate() {
                for rx in 0..5 {
                    if (bits >> (4 - rx)) & 1 == 1 {
                        self.blend_px(pen_x + rx, y + ry as i32, rgb.0, rgb.1, rgb.2, alpha);
                    }
                }
            }
            pen_x += 6;
        }
    }

    pub(crate) fn render_state(&mut self, state: &OverlayState, bounds: OverlayBounds, now: Instant) {
        self.clear();
        const CYAN: (u8, u8, u8) = (0x22, 0xD3, 0xEE);
        const WHITE: (u8, u8, u8) = (0xF1, 0xF5, 0xF9);
        const OBSIDIAN: (u8, u8, u8) = (0x0B, 0x11, 0x20);

        // 1. Glowing polyline trail for drag/draw actions.
        let trail_a = state.trail_opacity(now);
        if trail_a > 0.002 && state.trail_points.len() >= 2 {
            for win in state.trail_points.windows(2) {
                let x0 = (win[0][0] - bounds.left) as f32;
                let y0 = (win[0][1] - bounds.top) as f32;
                let x1 = (win[1][0] - bounds.left) as f32;
                let y1 = (win[1][1] - bounds.top) as f32;
                self.draw_segment(x0, y0, x1, y1, 4.5, CYAN, trail_a * 0.28);
                self.draw_segment(x0, y0, x1, y1, 1.8, CYAN, trail_a * 0.90);
            }
            if let Some(first) = state.trail_points.first() {
                self.draw_filled_circle(
                    (first[0] - bounds.left) as f32,
                    (first[1] - bounds.top) as f32,
                    4.0,
                    CYAN,
                    trail_a * 0.85,
                    false,
                );
            }
        }

        // 2. Expanding double ripple ring on click.
        if let Some(p) = state.ripple_progress(now) {
            let rx = state.ripple_x - bounds.left as f32;
            let ry = state.ripple_y - bounds.top as f32;
            let ease = ease_out_cubic(p);
            let r1 = 8.0 + ease * (CLICK_RIPPLE_MAX_RADIUS - 8.0);
            let a1 = (1.0 - p) * 0.92;
            self.draw_ring(rx, ry, r1, 2.6, CYAN, a1);
            let r2 = 4.0 + ease * (CLICK_RIPPLE_MAX_RADIUS * 0.58);
            self.draw_ring(rx, ry, r2, 1.6, WHITE, a1 * 0.65);
        }

        // 3. Glowing cyan cursor arrow + halo + dark action pill.
        let cursor_a = state.cursor_opacity(now);
        if cursor_a > 0.002 {
            let (wx, wy) = state.interpolate_pos(now);
            let cx = wx - bounds.left as f32;
            let cy = wy - bounds.top as f32;

            // Soft cyan halo centered at pointer hotspot.
            self.draw_filled_circle(cx, cy, 18.0, CYAN, cursor_a * 0.30, true);
            self.draw_ring(cx, cy, 9.5, 1.4, CYAN, cursor_a * 0.72);

            // Crisp pointer arrow polygon with dark outline and cyan/white fill.
            let arrow = [
                (cx, cy),
                (cx, cy + 20.0),
                (cx + 5.2, cy + 15.2),
                (cx + 9.2, cy + 22.8),
                (cx + 12.2, cy + 21.3),
                (cx + 8.3, cy + 13.7),
                (cx + 14.5, cy + 13.7),
            ];
            let outline = [
                (cx - 1.2, cy - 1.2),
                (cx - 1.2, cy + 22.0),
                (cx + 5.0, cy + 16.8),
                (cx + 9.2, cy + 24.4),
                (cx + 13.8, cy + 22.0),
                (cx + 9.9, cy + 15.0),
                (cx + 16.4, cy + 15.0),
            ];
            self.draw_polygon(&outline, OBSIDIAN, cursor_a * 0.90);
            self.draw_polygon(&arrow, CYAN, cursor_a * 0.98);
            self.draw_filled_circle(cx + 1.0, cy + 1.0, 2.0, WHITE, cursor_a, false);

            if !state.label.is_empty() {
                let text_w = (state.label.len() as i32) * 6;
                let pill_x = cx.round() as i32 + 18;
                let pill_y = cy.round() as i32 + 18;
                let pill_w = text_w + 14;
                let pill_h = 17;
                self.draw_rounded_rect(
                    pill_x,
                    pill_y,
                    pill_w,
                    pill_h,
                    6.0,
                    OBSIDIAN,
                    cursor_a * 0.90,
                    CYAN,
                    cursor_a * 0.95,
                );
                self.draw_text_5x7(pill_x + 7, pill_y + 5, &state.label, WHITE, cursor_a);
            }
        }
    }
}

#[cfg(any(target_os = "windows", test))]
fn point_in_polygon(x: f32, y: f32, poly: &[(f32, f32)]) -> bool {
    let mut inside = false;
    let mut j = poly.len() - 1;
    for i in 0..poly.len() {
        let (xi, yi) = poly[i];
        let (xj, yj) = poly[j];
        let intersects = ((yi > y) != (yj > y))
            && (x < (xj - xi) * (y - yi) / ((yj - yi) + 1e-6) + xi);
        if intersects {
            inside = !inside;
        }
        j = i;
    }
    inside
}

/// Crisp built-in 5x7 ASCII bitmap font (no external font crate required).
#[cfg(any(target_os = "windows", test))]
fn glyph_5x7(ch: char) -> [u8; 7] {
    match ch.to_ascii_uppercase() {
        'A' => [0b01110, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001],
        'B' => [0b11110, 0b10001, 0b10001, 0b11110, 0b10001, 0b10001, 0b11110],
        'C' => [0b01110, 0b10001, 0b10000, 0b10000, 0b10000, 0b10001, 0b01110],
        'D' => [0b11100, 0b10010, 0b10001, 0b10001, 0b10001, 0b10010, 0b11100],
        'E' => [0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b11111],
        'F' => [0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b10000],
        'G' => [0b01110, 0b10001, 0b10000, 0b10111, 0b10001, 0b10001, 0b01110],
        'H' => [0b10001, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001],
        'I' => [0b01110, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110],
        'J' => [0b00111, 0b00010, 0b00010, 0b00010, 0b10010, 0b10010, 0b01100],
        'K' => [0b10001, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010, 0b10001],
        'L' => [0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b11111],
        'M' => [0b10001, 0b11011, 0b10101, 0b10101, 0b10001, 0b10001, 0b10001],
        'N' => [0b10001, 0b11001, 0b10101, 0b10011, 0b10001, 0b10001, 0b10001],
        'O' => [0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110],
        'P' => [0b11110, 0b10001, 0b10001, 0b11110, 0b10000, 0b10000, 0b10000],
        'Q' => [0b01110, 0b10001, 0b10001, 0b10001, 0b10101, 0b10010, 0b01101],
        'R' => [0b11110, 0b10001, 0b10001, 0b11110, 0b10100, 0b10010, 0b10001],
        'S' => [0b01111, 0b10000, 0b10000, 0b01110, 0b00001, 0b00001, 0b11110],
        'T' => [0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100],
        'U' => [0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110],
        'V' => [0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100],
        'W' => [0b10001, 0b10001, 0b10001, 0b10101, 0b10101, 0b11011, 0b10001],
        'X' => [0b10001, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001, 0b10001],
        'Y' => [0b10001, 0b10001, 0b01010, 0b00100, 0b00100, 0b00100, 0b00100],
        'Z' => [0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b11111],
        '0' => [0b01110, 0b10011, 0b10101, 0b10101, 0b11001, 0b10001, 0b01110],
        '1' => [0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110],
        '2' => [0b01110, 0b10001, 0b00001, 0b00110, 0b01000, 0b10000, 0b11111],
        '3' => [0b11110, 0b00001, 0b00001, 0b01110, 0b00001, 0b00001, 0b11110],
        '4' => [0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010],
        '5' => [0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110],
        '6' => [0b01110, 0b10000, 0b11110, 0b10001, 0b10001, 0b10001, 0b01110],
        '7' => [0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000],
        '8' => [0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110],
        '9' => [0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b00001, 0b01110],
        '-' => [0b00000, 0b00000, 0b00000, 0b11111, 0b00000, 0b00000, 0b00000],
        '+' => [0b00000, 0b00100, 0b00100, 0b11111, 0b00100, 0b00100, 0b00000],
        '.' => [0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b01100, 0b01100],
        ':' => [0b00000, 0b01100, 0b01100, 0b00000, 0b01100, 0b01100, 0b00000],
        '/' => [0b00001, 0b00010, 0b00010, 0b00100, 0b01000, 0b01000, 0b10000],
        '_' => [0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b11111],
        '!' => [0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00000, 0b00100],
        '?' => [0b01110, 0b10001, 0b00010, 0b00100, 0b00100, 0b00000, 0b00100],
        ',' => [0b00000, 0b00000, 0b00000, 0b00000, 0b00110, 0b00010, 0b00100],
        '(' => [0b00010, 0b00100, 0b01000, 0b01000, 0b01000, 0b00100, 0b00010],
        ')' => [0b01000, 0b00100, 0b00010, 0b00010, 0b00010, 0b00100, 0b01000],
        '[' => [0b01110, 0b01000, 0b01000, 0b01000, 0b01000, 0b01000, 0b01110],
        ']' => [0b01110, 0b00010, 0b00010, 0b00010, 0b00010, 0b00010, 0b01110],
        '%' => [0b11001, 0b11010, 0b00010, 0b00100, 0b01000, 0b01011, 0b10011],
        ' ' => [0; 7],
        _ => [0b11111, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b11111],
    }
}

#[cfg(target_os = "windows")]
mod win32 {
    use std::ffi::c_void;
    use std::mem::size_of;
    use std::ptr;
    use std::sync::Arc;
    use std::time::Instant;

    use windows_sys::Win32::Foundation::{BOOL, HWND, LPARAM, LRESULT, POINT, SIZE, WPARAM};
    use windows_sys::Win32::Graphics::Gdi::{
        CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, ReleaseDC,
        SelectObject, AC_SRC_ALPHA, AC_SRC_OVER, BITMAPINFO, BITMAPINFOHEADER, BI_RGB,
        BLENDFUNCTION, DIB_RGB_COLORS, HBITMAP, HDC, HGDIOBJ,
    };
    use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
    use windows_sys::Win32::System::Threading::GetCurrentProcessId;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, EnumWindows,
        GetCursorPos, GetSystemMetrics, GetWindowThreadProcessId, IsWindowVisible, PeekMessageW,
        RegisterClassW, SetWindowPos, ShowWindow, TranslateMessage, UpdateLayeredWindow,
        HWND_TOPMOST, MSG, PM_REMOVE, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN,
        SM_YVIRTUALSCREEN, SWP_NOACTIVATE, SWP_SHOWWINDOW, SW_HIDE, ULW_ALPHA, WNDCLASSW,
        WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT,
        WS_POPUP,
    };

    use super::{
        compute_overlay_bounds, OverlayBounds, PixelCanvas, SharedOverlay, FRAME_INTERVAL,
        WDA_EXCLUDEFROMCAPTURE,
    };

    type SetWindowDisplayAffinityFn = unsafe extern "system" fn(HWND, u32) -> BOOL;
    type SetDpiCtxFn = unsafe extern "system" fn(isize) -> i32;

    pub(super) fn ensure_dpi_aware() {
        static DPI_ONCE: std::sync::Once = std::sync::Once::new();
        DPI_ONCE.call_once(|| unsafe {
            let user32 = utf16_nul("user32.dll");
            let module = GetModuleHandleW(user32.as_ptr());
            if module.is_null() {
                return;
            }
            if let Some(proc_addr) =
                GetProcAddress(module, b"SetProcessDpiAwarenessContext\0".as_ptr())
            {
                let set_dpi: SetDpiCtxFn = std::mem::transmute(proc_addr);
                // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
                let _ = set_dpi(-4);
            }
        });
    }

    struct ExcludeCtx {
        pid: u32,
        excluded_count: usize,
    }

    unsafe extern "system" fn exclude_window_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
        if lparam == 0 {
            return 0;
        }
        let ctx = &mut *(lparam as *mut ExcludeCtx);
        let mut win_pid: u32 = 0;
        GetWindowThreadProcessId(hwnd, &mut win_pid);
        if win_pid == ctx.pid && IsWindowVisible(hwnd) != 0 && apply_exclude_from_capture(hwnd) {
            ctx.excluded_count += 1;
        }
        1
    }

    pub(super) fn exclude_current_process_windows() -> bool {
        let mut ctx = ExcludeCtx {
            pid: unsafe { GetCurrentProcessId() },
            excluded_count: 0,
        };
        unsafe {
            let _ = EnumWindows(Some(exclude_window_proc), (&mut ctx as *mut ExcludeCtx) as LPARAM);
        }
        ctx.excluded_count > 0
    }

    unsafe extern "system" fn overlay_wndproc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        DefWindowProcW(hwnd, msg, wparam, lparam)
    }

    fn utf16_nul(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    /// Dynamically look up `SetWindowDisplayAffinity` so older Windows builds without
    /// `WDA_EXCLUDEFROMCAPTURE` (Win10 < 2004) degrade gracefully instead of failing to load.
    fn apply_exclude_from_capture(hwnd: HWND) -> bool {
        unsafe {
            let user32 = utf16_nul("user32.dll");
            let module = GetModuleHandleW(user32.as_ptr());
            if module.is_null() {
                return false;
            }
            let Some(proc_addr) = GetProcAddress(module, b"SetWindowDisplayAffinity\0".as_ptr())
            else {
                return false;
            };
            let set_affinity: SetWindowDisplayAffinityFn = std::mem::transmute(proc_addr);
            let ok = set_affinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
            if ok == 0 {
                tracing::debug!(
                    "SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) returned 0; continuing"
                );
                false
            } else {
                true
            }
        }
    }

    struct DibSurface {
        width: i32,
        height: i32,
        hdc_mem: HDC,
        hbmp: HBITMAP,
        old_obj: HGDIOBJ,
        bits: *mut u32,
    }

    impl DibSurface {
        fn new(screen_dc: HDC, width: i32, height: i32) -> Option<Self> {
            unsafe {
                let hdc_mem = CreateCompatibleDC(screen_dc);
                if hdc_mem.is_null() {
                    return None;
                }
                let bmi = BITMAPINFO {
                    bmiHeader: BITMAPINFOHEADER {
                        biSize: size_of::<BITMAPINFOHEADER>() as u32,
                        biWidth: width,
                        // Negative height = top-down DIB matching PixelCanvas row order.
                        biHeight: -height,
                        biPlanes: 1,
                        biBitCount: 32,
                        biCompression: BI_RGB,
                        biSizeImage: 0,
                        biXPelsPerMeter: 0,
                        biYPelsPerMeter: 0,
                        biClrUsed: 0,
                        biClrImportant: 0,
                    },
                    bmiColors: [std::mem::zeroed(); 1],
                };
                let mut raw_bits: *mut c_void = ptr::null_mut();
                let hbmp = CreateDIBSection(
                    screen_dc,
                    &bmi,
                    DIB_RGB_COLORS,
                    &mut raw_bits,
                    ptr::null_mut(),
                    0,
                );
                if hbmp.is_null() || raw_bits.is_null() {
                    if !hbmp.is_null() {
                        DeleteObject(hbmp);
                    }
                    DeleteDC(hdc_mem);
                    return None;
                }
                let old_obj = SelectObject(hdc_mem, hbmp);
                Some(Self {
                    width,
                    height,
                    hdc_mem,
                    hbmp,
                    old_obj,
                    bits: raw_bits as *mut u32,
                })
            }
        }

        fn upload_and_present(&self, hwnd: HWND, screen_dc: HDC, bounds: OverlayBounds, pixels: &[u32]) {
            let expected = (self.width as usize).saturating_mul(self.height as usize);
            if pixels.len() != expected {
                return;
            }
            unsafe {
                ptr::copy_nonoverlapping(pixels.as_ptr(), self.bits, expected);
                let pt_dst = POINT {
                    x: bounds.left,
                    y: bounds.top,
                };
                let size = SIZE {
                    cx: bounds.width,
                    cy: bounds.height,
                };
                let pt_src = POINT { x: 0, y: 0 };
                let blend = BLENDFUNCTION {
                    BlendOp: AC_SRC_OVER as u8,
                    BlendFlags: 0,
                    SourceConstantAlpha: 255,
                    AlphaFormat: AC_SRC_ALPHA as u8,
                };
                UpdateLayeredWindow(
                    hwnd,
                    screen_dc,
                    &pt_dst,
                    &size,
                    self.hdc_mem,
                    &pt_src,
                    0,
                    &blend,
                    ULW_ALPHA,
                );
                SetWindowPos(
                    hwnd,
                    HWND_TOPMOST,
                    bounds.left,
                    bounds.top,
                    bounds.width,
                    bounds.height,
                    SWP_NOACTIVATE | SWP_SHOWWINDOW,
                );
            }
        }
    }

    impl Drop for DibSurface {
        fn drop(&mut self) {
            unsafe {
                if !self.old_obj.is_null() {
                    SelectObject(self.hdc_mem, self.old_obj);
                }
                if !self.hbmp.is_null() {
                    DeleteObject(self.hbmp);
                }
                if !self.hdc_mem.is_null() {
                    DeleteDC(self.hdc_mem);
                }
            }
        }
    }

    fn pump_messages() {
        unsafe {
            let mut msg: MSG = std::mem::zeroed();
            while PeekMessageW(&mut msg, ptr::null_mut(), 0, 0, PM_REMOVE) != 0 {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }

    pub(super) fn overlay_thread_main(shared: Arc<SharedOverlay>) {
        let class_name = utf16_nul("PARADOXCursorOverlay");
        let title = utf16_nul("PARADOX Overlay");
        let hwnd = unsafe {
            let hinst = GetModuleHandleW(ptr::null());
            let wc = WNDCLASSW {
                style: 0,
                lpfnWndProc: Some(overlay_wndproc),
                cbClsExtra: 0,
                cbWndExtra: 0,
                hInstance: hinst,
                hIcon: ptr::null_mut(),
                hCursor: ptr::null_mut(),
                hbrBackground: ptr::null_mut(),
                lpszMenuName: ptr::null(),
                lpszClassName: class_name.as_ptr(),
            };
            let _ = RegisterClassW(&wc);

            let ex_style = WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_NOACTIVATE;
            CreateWindowExW(
                ex_style,
                class_name.as_ptr(),
                title.as_ptr(),
                WS_POPUP,
                0,
                0,
                1,
                1,
                ptr::null_mut(),
                ptr::null_mut(),
                hinst,
                ptr::null(),
            )
        };
        if hwnd.is_null() {
            tracing::warn!("failed to create Win32 PARADOX cursor overlay window");
            return;
        }

        // CRITICAL: exclude overlay from Win32 GDI screenshots / screen sharing.
        ensure_dpi_aware();
        let _ = apply_exclude_from_capture(hwnd);

        let mut shown = false;
        let mut surface: Option<DibSurface> = None;
        let mut canvas = PixelCanvas::new(1, 1);

        loop {
            pump_messages();

            let (mut snapshot, now) = {
                let mut guard = match shared.state.lock() {
                    Ok(g) => g,
                    Err(_) => break,
                };
                loop {
                    let now = Instant::now();
                    guard.clear_expired(now);
                    if guard.shutdown {
                        break (guard.clone(), now);
                    }
                    if !guard.is_idle(now) {
                        break (guard.clone(), now);
                    }
                    if shown {
                        unsafe {
                            ShowWindow(hwnd, SW_HIDE);
                        }
                        shown = false;
                    }
                    guard = match shared.cv.wait(guard) {
                        Ok(g) => g,
                        Err(_) => return,
                    };
                }
            };

            if snapshot.shutdown {
                break;
            }

            // Lock the glowing cursor ring 1:1 to the real OS cursor tip while active so the
            // visual overlay never races ahead of or lags behind actual pointer movement.
            if snapshot.visible {
                let mut pt = POINT { x: 0, y: 0 };
                if unsafe { GetCursorPos(&mut pt) } != 0 {
                    snapshot.start_x = pt.x as f32;
                    snapshot.start_y = pt.y as f32;
                    snapshot.target_x = pt.x as f32;
                    snapshot.target_y = pt.y as f32;
                }
            }

            let (screen_left, screen_top, screen_w, screen_h) = unsafe {
                (
                    GetSystemMetrics(SM_XVIRTUALSCREEN),
                    GetSystemMetrics(SM_YVIRTUALSCREEN),
                    GetSystemMetrics(SM_CXVIRTUALSCREEN).max(1),
                    GetSystemMetrics(SM_CYVIRTUALSCREEN).max(1),
                )
            };

            if let Some(bounds) =
                compute_overlay_bounds(&snapshot, now, screen_left, screen_top, screen_w, screen_h)
            {
                if canvas.width != bounds.width || canvas.height != bounds.height {
                    canvas = PixelCanvas::new(bounds.width, bounds.height);
                }
                canvas.render_state(&snapshot, bounds, now);

                let screen_dc = unsafe { GetDC(ptr::null_mut()) };
                if !screen_dc.is_null() {
                    let needs_new = surface
                        .as_ref()
                        .map(|s| s.width != bounds.width || s.height != bounds.height)
                        .unwrap_or(true);
                    if needs_new {
                        surface = DibSurface::new(screen_dc, bounds.width, bounds.height);
                    }
                    if let Some(dib) = surface.as_ref() {
                        dib.upload_and_present(hwnd, screen_dc, bounds, &canvas.pixels);
                        shown = true;
                    }
                    unsafe {
                        ReleaseDC(ptr::null_mut(), screen_dc);
                    }
                }
            }

            let guard = match shared.state.lock() {
                Ok(g) => g,
                Err(_) => break,
            };
            if !guard.shutdown && !guard.is_idle(Instant::now()) {
                let _ = shared.cv.wait_timeout(guard, FRAME_INTERVAL);
            }
        }

        drop(surface);
        unsafe {
            DestroyWindow(hwnd);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn interpolation_eases_smoothly_and_clamps() {
        let now = Instant::now();
        let mut st = OverlayState::new(now);
        st.move_to(0, 0, "init".into(), 900, now);
        st.move_to(100, 200, "move".into(), 900, now);

        let (x0, y0) = st.interpolate_pos(now);
        assert!((x0 - 0.0).abs() < 1e-3 && (y0 - 0.0).abs() < 1e-3);

        let (xm, ym) = st.interpolate_pos(now + Duration::from_millis(80));
        // ease_out_cubic(0.5) = 0.875 > linear 0.5
        assert!(xm > 70.0 && xm < 100.0, "got xm={xm}");
        assert!(ym > 140.0 && ym < 200.0, "got ym={ym}");

        let (x1, y1) = st.interpolate_pos(now + Duration::from_millis(500));
        assert!((x1 - 100.0).abs() < 1e-3 && (y1 - 200.0).abs() < 1e-3);
    }

    #[test]
    fn fade_expiry_and_idle_detection() {
        let now = Instant::now();
        let mut st = OverlayState::new(now);
        st.move_to(50, 60, "click".into(), 600, now);
        assert!((st.cursor_opacity(now) - 1.0).abs() < 1e-3);
        assert!(!st.is_idle(now));

        let fading = now + Duration::from_millis(470); // 130ms remaining < 260ms fade
        let op = st.cursor_opacity(fading);
        assert!(op > 0.0 && op < 1.0, "expected partial fade opacity, got {op}");

        let expired = now + Duration::from_millis(650);
        assert_eq!(st.cursor_opacity(expired), 0.0);
        assert!(st.is_idle(expired));
        st.clear_expired(expired);
        assert!(!st.visible);
    }

    #[test]
    fn click_ripple_and_trail_render_premultiplied_pixels() {
        let now = Instant::now();
        let mut st = OverlayState::new(now);
        st.show_trail(vec![[100, 100], [180, 160]], "DRAW".into(), now);
        st.pulse_click(180, 160, "CLICK".into(), now);

        let bounds = compute_overlay_bounds(&st, now, 0, 0, 1920, 1080).expect("bounds");
        let mut canvas = PixelCanvas::new(bounds.width, bounds.height);
        canvas.render_state(&st, bounds, now + Duration::from_millis(60));

        let non_zero = canvas.pixels.iter().filter(|&&p| p != 0).count();
        assert!(non_zero > 100, "expected rendered cursor/ripple/trail pixels, got {non_zero}");
        // Verify premultiplied-alpha invariant (r,g,b <= a) for every pixel.
        for &px in &canvas.pixels {
            let a = (px >> 24) & 0xff;
            let r = (px >> 16) & 0xff;
            let g = (px >> 8) & 0xff;
            let b = px & 0xff;
            assert!(r <= a && g <= a && b <= a, "non-premultiplied pixel 0x{px:08x}");
        }
    }

    #[test]
    fn label_sanitization_and_handle_drop_are_safe() {
        assert_eq!(sanitize_label("  click\nnow!  "), "CLICKNOW!");
        assert!(sanitize_label(&"a".repeat(100)).len() == MAX_LABEL_CHARS);

        let overlay = CursorOverlayHandle::new();
        overlay.move_to(25, 35, "look".into(), 500);
        assert!(overlay.snapshot().visible);
        overlay.set_enabled(false);
        assert!(!overlay.snapshot().visible);
        // Disabled overlay ignores new moves.
        overlay.move_to(100, 100, "blocked".into(), 500);
        assert!(!overlay.snapshot().visible);
        overlay.set_enabled(true);
        overlay.pulse_click(200, 200, "tap".into());
        assert!(overlay.snapshot().visible);
        overlay.hide();
        assert!(!overlay.snapshot().visible);
        drop(overlay);
    }
}
