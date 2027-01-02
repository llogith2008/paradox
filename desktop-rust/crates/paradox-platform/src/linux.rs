//! Linux platform backend using pure-Rust `x11rb` (X11 wire protocol, XTest, RandR)
//! with `xdotool`/`scrot` CLI fallbacks and explicit Wayland portal detection.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use x11rb::connection::Connection;
use x11rb::protocol::randr::ConnectionExt as RandrExt;
use x11rb::protocol::xproto::{
    Atom, AtomEnum, ClientMessageEvent, ConnectionExt as XprotoExt, EventMask, ImageFormat,
    ImageOrder, Screen, VisualClass, BUTTON_PRESS_EVENT, BUTTON_RELEASE_EVENT, KEY_PRESS_EVENT,
    KEY_RELEASE_EVENT, MOTION_NOTIFY_EVENT,
};
use x11rb::protocol::xtest::ConnectionExt as XtestExt;
use x11rb::rust_connection::RustConnection;
use x11rb::CURRENT_TIME;

use crate::command::{
    run_command_with_stdin_and_timeout, run_command_with_timeout, run_shell_command, safe_list_dir,
    safe_read_file, safe_write_file, MAX_CMD_TIMEOUT_MS,
};
use crate::delta::encode_jpeg_rgb;
use crate::{
    filter_and_sort_apps, interpolate_segment, match_text_score, AppEntry, CapturedFrame,
    CommandOutput, DirEntryInfo, MouseButton, PlatformBackend, PlatformError, PlatformInfo,
    ScrollDir, UiElementInfo, WindowInfo,
};

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);
const DRAG_STEP_DELAY: Duration = Duration::from_millis(6);
const MAX_PATH_POINTS: usize = 500;
const DESKTOP_MAX_DEPTH: usize = 2;
const DESKTOP_MAX_ENTRIES: usize = 2_000;

/// High-resolution sleep for smooth ~240+ Hz pointer gliding and reliable click holds.
fn precise_sleep(dur: Duration) {
    if dur.is_zero() {
        return;
    }
    let deadline = Instant::now() + dur;
    while let Some(rem) = deadline.checked_duration_since(Instant::now()) {
        if rem > Duration::from_millis(12) {
            thread::sleep(rem - Duration::from_millis(12));
        } else {
            std::hint::spin_loop();
        }
    }
}

/// Smoothly glide the X11 pointer along a subtle quadratic Bezier arc with smoothstep easing.
fn x11_glide_pointer(
    conn: &RustConnection,
    root: u32,
    x: i32,
    y: i32,
) -> Result<(), PlatformError> {
    let (sx, sy) = match conn.query_pointer(root).ok().and_then(|c| c.reply().ok()) {
        Some(r) => (r.root_x as i32, r.root_y as i32),
        None => (x, y),
    };
    let dx = (x - sx) as f64;
    let dy = (y - sy) as f64;
    let dist = (dx * dx + dy * dy).sqrt();
    if dist > 20.0 {
        let steps = ((dist / 36.0).round() as u32).clamp(14, 28);
        let sign = if (x.wrapping_add(y)) & 1 == 0 { 1.0 } else { -1.0 };
        let arc = (dist * 0.05).clamp(4.0, 22.0) * sign;
        let nx = -dy / dist;
        let ny = dx / dist;
        let cx = sx as f64 + dx * 0.5 + nx * arc;
        let cy = sy as f64 + dy * 0.5 + ny * arc;
        for i in 1..=steps {
            let (px, py) = if i == steps {
                (x, y)
            } else {
                let t = i as f64 / steps as f64;
                let e = t * t * (3.0 - 2.0 * t);
                let u = 1.0 - e;
                let bx = u * u * sx as f64 + 2.0 * u * e * cx + e * e * x as f64;
                let by = u * u * sy as f64 + 2.0 * u * e * cy + e * e * y as f64;
                (bx.round() as i32, by.round() as i32)
            };
            conn.xtest_fake_input(MOTION_NOTIFY_EVENT, 0, CURRENT_TIME, root, px as i16, py as i16, 0)
                .map_err(|e| PlatformError::Input(format!("xtest move failed: {e}")))?;
            conn.flush()
                .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
            precise_sleep(Duration::from_millis(2));
        }
        return Ok(());
    }
    conn.xtest_fake_input(MOTION_NOTIFY_EVENT, 0, CURRENT_TIME, root, x as i16, y as i16, 0)
        .map_err(|e| PlatformError::Input(format!("xtest move failed: {e}")))?;
    conn.flush()
        .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
    Ok(())
}

/// Linux desktop control backend (pure-Rust `x11rb` + `xdotool`/`scrot` fallbacks).
#[derive(Debug, Clone, Default)]
pub struct LinuxPlatform {
    allowed_roots: Option<Vec<PathBuf>>,
}

impl LinuxPlatform {
    pub fn new() -> Self {
        Self {
            allowed_roots: None,
        }
    }

    /// Restrict filesystem actions (`read_file`, `write_file`, `list_dir`) to explicit roots.
    pub fn with_allowed_roots(mut self, roots: Vec<PathBuf>) -> Self {
        self.allowed_roots = Some(roots);
        self
    }

    fn connect_x11(&self) -> Result<(RustConnection, usize), PlatformError> {
        let wayland_set = env_nonempty("WAYLAND_DISPLAY");
        let display_set = env_nonempty("DISPLAY");

        check_wayland_block(wayland_set, display_set)?;
        match x11rb::connect(None) {
            Ok(pair) => Ok(pair),
            Err(err) if wayland_set => Err(PlatformError::WaylandPortalRequired(format!(
                "Wayland session detected without reachable XWayland ({err}). Enable XWayland or configure xdg-desktop-portal (ScreenCast / RemoteDesktop)."
            ))),
            Err(err) => Err(PlatformError::Capture(format!(
                "failed to connect to X11 display: {err}"
            ))),
        }
    }
}

fn env_nonempty(key: &str) -> bool {
    std::env::var_os(key).is_some_and(|v| !v.is_empty())
}

fn check_wayland_block(wayland_set: bool, display_set: bool) -> Result<(), PlatformError> {
    if wayland_set && !display_set {
        Err(wayland_portal_error())
    } else {
        Ok(())
    }
}

fn wayland_portal_error() -> PlatformError {
    PlatformError::WaylandPortalRequired(
        "Wayland session detected without XWayland (DISPLAY unset). Enable XWayland or configure xdg-desktop-portal (ScreenCast / RemoteDesktop) to allow screen capture and input control.".into(),
    )
}

fn query_screen_dimensions(conn: &RustConnection, screen: &Screen) -> (u32, u32) {
    if let Ok(cookie) = conn.randr_get_screen_resources_current(screen.root) {
        if let Ok(res) = cookie.reply() {
            let mut max_w = 0u32;
            let mut max_h = 0u32;
            for crtc in res.crtcs {
                if let Ok(crtc_cookie) = conn.randr_get_crtc_info(crtc, res.config_timestamp) {
                    if let Ok(info) = crtc_cookie.reply() {
                        if info.width > 0 && info.height > 0 {
                            let right = (info.x.max(0) as u32).saturating_add(info.width as u32);
                            let bottom = (info.y.max(0) as u32).saturating_add(info.height as u32);
                            max_w = max_w.max(right);
                            max_h = max_h.max(bottom);
                        }
                    }
                }
            }
            if max_w > 0 && max_h > 0 {
                return (max_w, max_h);
            }
        }
    }
    (screen.width_in_pixels as u32, screen.height_in_pixels as u32)
}

fn find_visual_masks(screen: &Screen) -> Option<(u32, u32, u32)> {
    for depth in &screen.allowed_depths {
        if depth.depth == screen.root_depth {
            for visual in &depth.visuals {
                if visual.visual_id == screen.root_visual
                    && matches!(visual.class, VisualClass::TRUE_COLOR | VisualClass::DIRECT_COLOR)
                {
                    return Some((visual.red_mask, visual.green_mask, visual.blue_mask));
                }
            }
        }
    }
    None
}

fn scale_channel(value: u32, mask: u32) -> u8 {
    if mask == 0 {
        return 0;
    }
    let shift = mask.trailing_zeros();
    let max_val = mask >> shift;
    let raw = (value & mask) >> shift;
    if max_val == 255 {
        raw as u8
    } else if max_val == 0 {
        0
    } else {
        ((raw * 255 + max_val / 2) / max_val) as u8
    }
}

fn capture_via_x11rb(conn: &RustConnection, screen_num: usize) -> Result<CapturedFrame, PlatformError> {
    let setup = conn.setup();
    let screen = &setup.roots[screen_num];
    let width = screen.width_in_pixels;
    let height = screen.height_in_pixels;
    if width == 0 || height == 0 {
        return Err(PlatformError::Capture("X11 root window has zero size".into()));
    }

    let reply = conn
        .get_image(
            ImageFormat::Z_PIXMAP,
            screen.root,
            0,
            0,
            width,
            height,
            u32::MAX,
        )
        .map_err(|e| PlatformError::Capture(format!("x11 get_image request failed: {e}")))?
        .reply()
        .map_err(|e| PlatformError::Capture(format!("x11 get_image reply failed: {e}")))?;

    let fmt = setup.pixmap_formats.iter().find(|f| f.depth == reply.depth);
    let bpp = fmt.map(|f| f.bits_per_pixel as usize).unwrap_or(32);
    let scanline_pad = fmt.map(|f| f.scanline_pad as usize).unwrap_or(32).max(8);
    let bytes_per_pixel = bpp / 8;
    if bytes_per_pixel < 2 {
        return Err(PlatformError::Capture(format!(
            "unsupported X11 bits_per_pixel: {bpp}"
        )));
    }

    let raw_row_bits = (width as usize)
        .checked_mul(bpp)
        .ok_or_else(|| PlatformError::Capture("X11 image row overflow".into()))?;
    let padded_row_bits = raw_row_bits
        .checked_add(scanline_pad - 1)
        .map(|b| (b / scanline_pad) * scanline_pad)
        .ok_or_else(|| PlatformError::Capture("X11 padded row overflow".into()))?;
    let row_stride = padded_row_bits / 8;
    let expected_bytes = row_stride
        .checked_mul(height as usize)
        .ok_or_else(|| PlatformError::Capture("X11 image size overflow".into()))?;
    if reply.data.len() < expected_bytes {
        return Err(PlatformError::Capture(format!(
            "truncated X11 image data: got {}, expected {expected_bytes}",
            reply.data.len()
        )));
    }

    let (r_mask, g_mask, b_mask) = find_visual_masks(screen).unwrap_or((0x00ff_0000, 0x0000_ff00, 0x0000_00ff));
    let msb = setup.image_byte_order == ImageOrder::MSB_FIRST;

    let mut raw_rgb = Vec::with_capacity((width as usize) * (height as usize) * 3);
    let used_row_bytes = (width as usize) * bytes_per_pixel;
    for y in 0..(height as usize) {
        let row_start = y * row_stride;
        for chunk in reply.data[row_start..row_start + used_row_bytes].chunks_exact(bytes_per_pixel) {
            let pixel: u32 = match (bytes_per_pixel, msb) {
                (4, false) => u32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]),
                (4, true) => u32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]),
                (3, false) => u32::from_le_bytes([chunk[0], chunk[1], chunk[2], 0]),
                (3, true) => u32::from_be_bytes([0, chunk[0], chunk[1], chunk[2]]),
                (2, false) => u16::from_le_bytes([chunk[0], chunk[1]]) as u32,
                (2, true) => u16::from_be_bytes([chunk[0], chunk[1]]) as u32,
                _ => {
                    let mut acc = 0u32;
                    if msb {
                        for &b in chunk {
                            acc = (acc << 8) | b as u32;
                        }
                    } else {
                        for (i, &b) in chunk.iter().enumerate() {
                            acc |= (b as u32) << (i * 8);
                        }
                    }
                    acc
                }
            };
            raw_rgb.push(scale_channel(pixel, r_mask));
            raw_rgb.push(scale_channel(pixel, g_mask));
            raw_rgb.push(scale_channel(pixel, b_mask));
        }
    }

    let w = width as u32;
    let h = height as u32;
    let jpeg_bytes = encode_jpeg_rgb(w, h, &raw_rgb, 80)?;
    Ok(CapturedFrame {
        width: w,
        height: h,
        jpeg_bytes,
        raw_rgb,
        source: "x11rb".to_string(),
    })
}

struct TempFileGuard(PathBuf);

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn capture_via_scrot() -> Result<CapturedFrame, PlatformError> {
    let seq = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let path = std::env::temp_dir().join(format!(
        "paradox_cap_{}_{}_{}.png",
        std::process::id(),
        nanos,
        seq
    ));
    let _guard = TempFileGuard(path.clone());
    let path_str = path
        .to_str()
        .ok_or_else(|| PlatformError::Capture("temp path is not UTF-8".into()))?;

    let out = run_command_with_timeout("scrot", &["-o", path_str], 10_000)
        .map_err(|e| PlatformError::Capture(format!("scrot fallback failed: {e}")))?;
    if out.timed_out || out.exit_code != 0 {
        return Err(PlatformError::Capture(format!(
            "scrot exited with {}: {}",
            out.exit_code,
            out.stderr.trim()
        )));
    }
    let bytes = std::fs::read(&path)
        .map_err(|e| PlatformError::Capture(format!("failed reading scrot output: {e}")))?;
    let img = image::load_from_memory(&bytes)
        .map_err(|e| PlatformError::Image(format!("failed decoding scrot image: {e}")))?
        .to_rgb8();
    let (width, height) = img.dimensions();
    let raw_rgb = img.into_raw();
    let jpeg_bytes = encode_jpeg_rgb(width, height, &raw_rgb, 80)?;
    Ok(CapturedFrame {
        width,
        height,
        jpeg_bytes,
        raw_rgb,
        source: "scrot".to_string(),
    })
}

fn x11_button(btn: MouseButton) -> u8 {
    match btn {
        MouseButton::Left => 1,
        MouseButton::Middle => 2,
        MouseButton::Right => 3,
    }
}

fn x11_scroll_button(dir: ScrollDir) -> u8 {
    match dir {
        ScrollDir::Up => 4,
        ScrollDir::Down => 5,
        ScrollDir::Left => 6,
        ScrollDir::Right => 7,
    }
}

fn run_xdotool(args: &[&str]) -> Result<(), PlatformError> {
    let out = run_command_with_timeout("xdotool", args, 8_000)
        .map_err(|e| PlatformError::Input(format!("xdotool failed: {e}")))?;
    if out.timed_out || out.exit_code != 0 {
        return Err(PlatformError::Input(format!(
            "xdotool {:?} exited {}: {}",
            args,
            out.exit_code,
            out.stderr.trim()
        )));
    }
    Ok(())
}

fn keysym_for_name(name: &str) -> Option<u32> {
    let lower = name.trim().to_ascii_lowercase();
    let sym = match lower.as_str() {
        "ctrl" | "control" | "ctrl_l" | "control_l" => 0xffe3,
        "ctrl_r" | "control_r" => 0xffe4,
        "shift" | "shift_l" => 0xffe1,
        "shift_r" => 0xffe2,
        "alt" | "alt_l" => 0xffe9,
        "alt_r" => 0xffea,
        "super" | "meta" | "win" | "super_l" => 0xffeb,
        "return" | "enter" => 0xff0d,
        "esc" | "escape" => 0xff1b,
        "tab" => 0xff09,
        "backspace" | "bksp" => 0xff08,
        "delete" | "del" => 0xffff,
        "insert" | "ins" => 0xff63,
        "home" => 0xff50,
        "end" => 0xff57,
        "pageup" | "pgup" | "prior" => 0xff55,
        "pagedown" | "pgdn" | "next" => 0xff56,
        "left" => 0xff51,
        "up" => 0xff52,
        "right" => 0xff53,
        "down" => 0xff54,
        "space" => 0x0020,
        "f1" => 0xffbe,
        "f2" => 0xffbf,
        "f3" => 0xffc0,
        "f4" => 0xffc1,
        "f5" => 0xffc2,
        "f6" => 0xffc3,
        "f7" => 0xffc4,
        "f8" => 0xffc5,
        "f9" => 0xffc6,
        "f10" => 0xffc7,
        "f11" => 0xffc8,
        "f12" => 0xffc9,
        "volume_down" | "vol_down" | "audio_lower_volume" => 0x1008_ff11,
        "volume_mute" | "vol_mute" | "mute" | "audio_mute" => 0x1008_ff12,
        "volume_up" | "vol_up" | "audio_raise_volume" => 0x1008_ff13,
        "media_play_pause" | "play_pause" | "audio_play" => 0x1008_ff14,
        "media_stop" | "audio_stop" => 0x1008_ff15,
        "media_prev" | "prev_track" | "audio_prev" => 0x1008_ff16,
        "media_next" | "next_track" | "audio_next" => 0x1008_ff17,
        "plus" => 0x002b,
        "equal" | "equals" => 0x003d,
        "minus" | "dash" | "hyphen" => 0x002d,
        "comma" => 0x002c,
        "period" | "dot" => 0x002e,
        "slash" => 0x002f,
        "backslash" => 0x005c,
        "semicolon" => 0x003b,
        "quote" | "apostrophe" => 0x0027,
        "lbracket" | "bracketleft" => 0x005b,
        "rbracket" | "bracketright" => 0x005d,
        "backtick" | "grave" => 0x0060,
        "capslock" | "caps" => 0xffe5,
        "numlock" => 0xff7f,
        "printscreen" | "prtsc" => 0xff61,
        _ => {
            let mut chars = name.chars();
            let ch = chars.next()?;
            if chars.next().is_some() {
                return None;
            }
            if ch.is_ascii_graphic() || ch == ' ' {
                ch as u32
            } else {
                return None;
            }
        }
    };
    Some(sym)
}

fn xdotool_key_name(name: &str) -> String {
    match name.trim().to_ascii_lowercase().as_str() {
        "ctrl" | "control" => "Control_L".into(),
        "shift" => "Shift_L".into(),
        "alt" => "Alt_L".into(),
        "super" | "meta" | "win" => "Super_L".into(),
        "enter" | "return" => "Return".into(),
        "esc" | "escape" => "Escape".into(),
        "tab" => "Tab".into(),
        "backspace" | "bksp" => "BackSpace".into(),
        "delete" | "del" => "Delete".into(),
        "home" => "Home".into(),
        "end" => "End".into(),
        "pageup" | "pgup" => "Prior".into(),
        "pagedown" | "pgdn" => "Next".into(),
        "left" => "Left".into(),
        "up" => "Up".into(),
        "right" => "Right".into(),
        "down" => "Down".into(),
        "space" => "space".into(),
        "volume_down" | "vol_down" | "audio_lower_volume" => "XF86AudioLowerVolume".into(),
        "volume_mute" | "vol_mute" | "mute" | "audio_mute" => "XF86AudioMute".into(),
        "volume_up" | "vol_up" | "audio_raise_volume" => "XF86AudioRaiseVolume".into(),
        "media_play_pause" | "play_pause" | "audio_play" => "XF86AudioPlay".into(),
        "media_stop" | "audio_stop" => "XF86AudioStop".into(),
        "media_prev" | "prev_track" | "audio_prev" => "XF86AudioPrev".into(),
        "media_next" | "next_track" | "audio_next" => "XF86AudioNext".into(),
        "plus" => "plus".into(),
        "equal" | "equals" => "equal".into(),
        "minus" | "dash" | "hyphen" => "minus".into(),
        "comma" => "comma".into(),
        "period" | "dot" => "period".into(),
        "slash" => "slash".into(),
        "backslash" => "backslash".into(),
        "semicolon" => "semicolon".into(),
        "quote" | "apostrophe" => "apostrophe".into(),
        "lbracket" | "bracketleft" => "bracketleft".into(),
        "rbracket" | "bracketright" => "bracketright".into(),
        "backtick" | "grave" => "grave".into(),
        "capslock" | "caps" => "Caps_Lock".into(),
        "numlock" => "Num_Lock".into(),
        "printscreen" | "prtsc" => "Print".into(),
        other if other.starts_with('f') && other[1..].parse::<u8>().is_ok() => other.to_uppercase(),
        _ => name.trim().to_string(),
    }
}

fn lookup_keycode(
    conn: &RustConnection,
    keysym: u32,
) -> Result<Option<(u8, bool)>, PlatformError> {
    let min_kc = conn.setup().min_keycode;
    let max_kc = conn.setup().max_keycode;
    let count = max_kc.saturating_sub(min_kc).saturating_add(1);
    let mapping = conn
        .get_keyboard_mapping(min_kc, count)
        .map_err(|e| PlatformError::Input(format!("get_keyboard_mapping failed: {e}")))?
        .reply()
        .map_err(|e| PlatformError::Input(format!("get_keyboard_mapping reply failed: {e}")))?;
    let per = mapping.keysyms_per_keycode as usize;
    if per == 0 {
        return Ok(None);
    }
    for (idx, chunk) in mapping.keysyms.chunks_exact(per).enumerate() {
        let kc = min_kc.saturating_add(idx as u8);
        if chunk[0] == keysym {
            return Ok(Some((kc, false)));
        }
        if per > 1 && chunk[1] == keysym {
            return Ok(Some((kc, true)));
        }
    }
    Ok(None)
}

fn send_key_event(
    conn: &RustConnection,
    root: u32,
    keycode: u8,
    press: bool,
) -> Result<(), PlatformError> {
    let ev = if press {
        KEY_PRESS_EVENT
    } else {
        KEY_RELEASE_EVENT
    };
    conn.xtest_fake_input(ev, keycode, CURRENT_TIME, root, 0, 0, 0)
        .map_err(|e| PlatformError::Input(format!("xtest key event failed: {e}")))?;
    Ok(())
}

fn is_safe_url(target: &str) -> bool {
    (target.starts_with("http://") || target.starts_with("https://"))
        && !target
            .chars()
            .any(|c| c.is_control() || c.is_whitespace())
}

/// RAII guard ensuring an XTest mouse button is released even if an intermediate call fails.
struct XtestButtonGuard<'a> {
    conn: &'a RustConnection,
    root: u32,
    btn: u8,
    active: bool,
}

impl<'a> XtestButtonGuard<'a> {
    fn press(conn: &'a RustConnection, root: u32, btn: u8) -> Result<Self, PlatformError> {
        conn.xtest_fake_input(BUTTON_PRESS_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
            .map_err(|e| PlatformError::Input(format!("xtest button press failed: {e}")))?;
        conn.flush()
            .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
        Ok(Self {
            conn,
            root,
            btn,
            active: true,
        })
    }

    fn release(mut self) -> Result<(), PlatformError> {
        self.active = false;
        self.conn
            .xtest_fake_input(BUTTON_RELEASE_EVENT, self.btn, CURRENT_TIME, self.root, 0, 0, 0)
            .map_err(|e| PlatformError::Input(format!("xtest button release failed: {e}")))?;
        self.conn
            .flush()
            .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
        Ok(())
    }
}

impl Drop for XtestButtonGuard<'_> {
    fn drop(&mut self) {
        if self.active {
            let _ = self.conn.xtest_fake_input(
                BUTTON_RELEASE_EVENT,
                self.btn,
                CURRENT_TIME,
                self.root,
                0,
                0,
                0,
            );
            let _ = self.conn.flush();
        }
    }
}

/// RAII guard guaranteeing `xdotool mouseup` runs if a fallback drag/draw fails midway.
struct XdotoolReleaseGuard {
    btn: u8,
    active: bool,
}

impl XdotoolReleaseGuard {
    fn disarm(mut self) {
        self.active = false;
    }
}

impl Drop for XdotoolReleaseGuard {
    fn drop(&mut self) {
        if self.active {
            let bs = self.btn.to_string();
            let _ = run_xdotool(&["mouseup", &bs]);
        }
    }
}

fn xtest_move(conn: &RustConnection, root: u32, x: i32, y: i32) -> Result<(), PlatformError> {
    conn.xtest_fake_input(
        MOTION_NOTIFY_EVENT,
        0,
        CURRENT_TIME,
        root,
        x.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        y.clamp(i16::MIN as i32, i16::MAX as i32) as i16,
        0,
    )
    .map_err(|e| PlatformError::Input(format!("xtest move failed: {e}")))?;
    conn.flush()
        .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
    Ok(())
}

fn xtest_stroke(
    conn: &RustConnection,
    root: u32,
    points: &[[i32; 2]],
    btn: u8,
    steps_per_segment: u32,
) -> Result<(), PlatformError> {
    let clamped = steps_per_segment.clamp(1, 200);
    xtest_move(conn, root, points[0][0], points[0][1])?;
    let guard = XtestButtonGuard::press(conn, root, btn)?;
    thread::sleep(DRAG_STEP_DELAY);
    for seg in points.windows(2) {
        for (px, py) in interpolate_segment(seg[0][0], seg[0][1], seg[1][0], seg[1][1], clamped) {
            xtest_move(conn, root, px, py)?;
            thread::sleep(DRAG_STEP_DELAY);
        }
    }
    guard.release()
}

fn xdotool_stroke(
    points: &[[i32; 2]],
    btn: u8,
    steps_per_segment: u32,
) -> Result<(), PlatformError> {
    let clamped = steps_per_segment.clamp(1, 200);
    let mut script = String::new();
    script.push_str(&format!("mousemove {} {}\n", points[0][0], points[0][1]));
    script.push_str(&format!("mousedown {btn}\n"));
    let guard = XdotoolReleaseGuard { btn, active: true };
    for seg in points.windows(2) {
        for (px, py) in interpolate_segment(seg[0][0], seg[0][1], seg[1][0], seg[1][1], clamped) {
            script.push_str(&format!("mousemove {px} {py}\n"));
            script.push_str("sleep 0.006\n");
        }
    }
    script.push_str(&format!("mouseup {btn}\n"));

    let out = run_command_with_stdin_and_timeout(
        "xdotool",
        &["-"],
        Some(script.as_bytes()),
        MAX_CMD_TIMEOUT_MS,
    )
    .map_err(|e| PlatformError::Input(format!("xdotool stroke failed: {e}")))?;
    if out.timed_out || out.exit_code != 0 {
        return Err(PlatformError::Input(format!(
            "xdotool stroke exited {}: {}",
            out.exit_code,
            out.stderr.trim()
        )));
    }
    guard.disarm();
    Ok(())
}

fn intern_atom(conn: &RustConnection, name: &str) -> Result<Atom, PlatformError> {
    Ok(conn
        .intern_atom(false, name.as_bytes())
        .map_err(|e| PlatformError::Input(format!("intern_atom({name}) failed: {e}")))?
        .reply()
        .map_err(|e| PlatformError::Input(format!("intern_atom({name}) reply failed: {e}")))?
        .atom)
}

fn get_window_ids_prop(
    conn: &RustConnection,
    win: u32,
    prop: Atom,
) -> Result<Vec<u32>, PlatformError> {
    let reply = conn
        .get_property(false, win, prop, AtomEnum::WINDOW, 0, 1024)
        .map_err(|e| PlatformError::Input(format!("get_property failed: {e}")))?
        .reply()
        .map_err(|e| PlatformError::Input(format!("get_property reply failed: {e}")))?;
    if reply.format != 32 {
        return Ok(Vec::new());
    }
    Ok(reply
        .value32()
        .map(|it| it.collect())
        .unwrap_or_default())
}

fn get_window_text_prop(conn: &RustConnection, win: u32, prop: Atom) -> Option<String> {
    let reply = conn
        .get_property(false, win, prop, AtomEnum::ANY, 0, 4096)
        .ok()?
        .reply()
        .ok()?;
    if reply.format != 8 || reply.value.is_empty() {
        return None;
    }
    let text = String::from_utf8_lossy(&reply.value).trim().to_string();
    if text.is_empty() {
        None
    } else {
        Some(text)
    }
}

fn get_window_app_class(conn: &RustConnection, win: u32) -> String {
    let Ok(cookie) = conn.get_property(false, win, AtomEnum::WM_CLASS, AtomEnum::STRING, 0, 256)
    else {
        return String::new();
    };
    let Ok(reply) = cookie.reply() else {
        return String::new();
    };
    if reply.format != 8 || reply.value.is_empty() {
        return String::new();
    }
    let parts: Vec<&[u8]> = reply
        .value
        .split(|&b| b == 0)
        .filter(|s| !s.is_empty())
        .collect();
    let chosen = parts.get(1).or_else(|| parts.first()).copied().unwrap_or(&[]);
    String::from_utf8_lossy(chosen).into_owned()
}

fn list_windows_x11(conn: &RustConnection, screen: &Screen) -> Result<Vec<(u32, WindowInfo)>, PlatformError> {
    let net_client_list = intern_atom(conn, "_NET_CLIENT_LIST")?;
    let net_active_window = intern_atom(conn, "_NET_ACTIVE_WINDOW")?;
    let net_wm_name = intern_atom(conn, "_NET_WM_NAME")?;

    let client_ids = get_window_ids_prop(conn, screen.root, net_client_list)?;
    let active_id = get_window_ids_prop(conn, screen.root, net_active_window)?
        .into_iter()
        .next()
        .filter(|&w| w != 0);

    let mut out = Vec::with_capacity(client_ids.len());
    for wid in client_ids {
        let title = get_window_text_prop(conn, wid, net_wm_name)
            .or_else(|| get_window_text_prop(conn, wid, AtomEnum::WM_NAME.into()))
            .unwrap_or_default();
        if title.is_empty() {
            continue;
        }
        let app = get_window_app_class(conn, wid);
        out.push((
            wid,
            WindowInfo {
                id: wid.to_string(),
                title,
                app,
                is_foreground: Some(wid) == active_id,
            },
        ));
    }
    Ok(out)
}

fn parse_wmctrl_line(line: &str, with_class: bool) -> Option<(u32, WindowInfo)> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return None;
    }
    let mut it = trimmed.split_whitespace();
    let wid_str = it.next()?;
    let wid = if let Some(hex) = wid_str.strip_prefix("0x").or_else(|| wid_str.strip_prefix("0X")) {
        u32::from_str_radix(hex, 16).ok()?
    } else {
        wid_str.parse::<u32>().ok()?
    };
    let _desktop = it.next()?;
    let app = if with_class {
        let raw_class = it.next()?;
        raw_class
            .split('.')
            .next_back()
            .unwrap_or(raw_class)
            .to_string()
    } else {
        String::new()
    };
    let _host = it.next()?;
    let title = it.collect::<Vec<_>>().join(" ").trim().to_string();
    if title.is_empty() {
        return None;
    }
    Some((
        wid,
        WindowInfo {
            id: wid.to_string(),
            title,
            app,
            is_foreground: false,
        },
    ))
}

fn list_windows_wmctrl() -> Result<Vec<(u32, WindowInfo)>, PlatformError> {
    if let Ok(out) = run_command_with_timeout("wmctrl", &["-l", "-x"], 5_000) {
        if !out.timed_out && out.exit_code == 0 {
            let parsed = out
                .stdout
                .lines()
                .filter_map(|line| parse_wmctrl_line(line, true))
                .collect();
            return Ok(parsed);
        }
    }
    let out = run_command_with_timeout("wmctrl", &["-l"], 5_000)
        .map_err(|e| PlatformError::Input(format!("wmctrl fallback failed: {e}")))?;
    if out.timed_out || out.exit_code != 0 {
        return Err(PlatformError::Input(format!(
            "wmctrl exited {}: {}",
            out.exit_code,
            out.stderr.trim()
        )));
    }
    Ok(out
        .stdout
        .lines()
        .filter_map(|line| parse_wmctrl_line(line, false))
        .collect())
}

fn focus_window_x11(conn: &RustConnection, screen: &Screen, wid: u32) -> Result<(), PlatformError> {
    let net_active_window = intern_atom(conn, "_NET_ACTIVE_WINDOW")?;
    let event = ClientMessageEvent::new(32, wid, net_active_window, [2u32, CURRENT_TIME, 0, 0, 0]);
    conn.send_event(
        false,
        screen.root,
        EventMask::SUBSTRUCTURE_NOTIFY | EventMask::SUBSTRUCTURE_REDIRECT,
        event,
    )
    .map_err(|e| PlatformError::Input(format!("x11 send_event _NET_ACTIVE_WINDOW failed: {e}")))?;
    conn.flush()
        .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
    Ok(())
}

fn parse_exec_target(exec: &str) -> Option<String> {
    let trimmed = exec.trim();
    if trimmed.is_empty() {
        return None;
    }
    let mut chars = trimmed.chars().peekable();
    let mut tokens = Vec::new();
    while let Some(&ch) = chars.peek() {
        if ch.is_whitespace() {
            chars.next();
            continue;
        }
        let mut tok = String::new();
        if ch == '"' || ch == '\'' {
            let quote = ch;
            chars.next();
            while let Some(c) = chars.next() {
                if c == quote {
                    break;
                }
                if c == '\\' && quote == '"' {
                    if let Some(escaped) = chars.next() {
                        tok.push(escaped);
                        continue;
                    }
                }
                tok.push(c);
            }
        } else {
            while let Some(&c) = chars.peek() {
                if c.is_whitespace() {
                    break;
                }
                chars.next();
                tok.push(c);
            }
        }
        if !tok.is_empty() && !(tok.starts_with('%') && tok.len() == 2) {
            tokens.push(tok);
        }
    }
    let first = tokens.into_iter().next()?;
    if first.contains('\0') || first.chars().any(char::is_control) {
        return None;
    }
    Some(first)
}

fn parse_desktop_entry(contents: &str) -> Option<AppEntry> {
    let mut in_desktop_entry = false;
    let mut name: Option<String> = None;
    let mut exec: Option<String> = None;
    let mut app_type: Option<String> = None;
    let mut no_display = false;
    let mut hidden = false;

    for raw_line in contents.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            in_desktop_entry = line == "[Desktop Entry]";
            continue;
        }
        if !in_desktop_entry {
            continue;
        }
        let Some((key, val)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim();
        let val = val.trim();
        match key {
            "Name" if name.is_none() => name = Some(val.to_string()),
            "Exec" if exec.is_none() => exec = Some(val.to_string()),
            "Type" => app_type = Some(val.to_string()),
            "NoDisplay" => no_display = val.eq_ignore_ascii_case("true"),
            "Hidden" => hidden = val.eq_ignore_ascii_case("true"),
            _ => {}
        }
    }

    if no_display || hidden {
        return None;
    }
    if let Some(t) = app_type.as_deref() {
        if t != "Application" {
            return None;
        }
    }
    let name = name?.trim().to_string();
    let target = parse_exec_target(&exec?)?;
    if name.is_empty() {
        return None;
    }
    Some(AppEntry {
        name,
        target,
        source: "desktop".to_string(),
    })
}

fn scan_desktop_dir(dir: &Path, depth: usize, out: &mut Vec<AppEntry>) {
    if depth > DESKTOP_MAX_DEPTH || out.len() >= DESKTOP_MAX_ENTRIES {
        return;
    }
    let Ok(read_dir) = fs::read_dir(dir) else {
        return;
    };
    for entry in read_dir.flatten() {
        if out.len() >= DESKTOP_MAX_ENTRIES {
            break;
        }
        let path = entry.path();
        if path.is_dir() {
            scan_desktop_dir(&path, depth + 1, out);
        } else if path.is_file()
            && path
                .extension()
                .and_then(|e| e.to_str())
                .is_some_and(|e| e == "desktop")
        {
            if let Ok(contents) = fs::read_to_string(&path) {
                if let Some(app) = parse_desktop_entry(&contents) {
                    out.push(app);
                }
            }
        }
    }
}

fn linux_desktop_dirs() -> Vec<PathBuf> {
    let mut dirs = vec![
        PathBuf::from("/usr/share/applications"),
        PathBuf::from("/usr/local/share/applications"),
    ];
    if let Some(xdg) = std::env::var_os("XDG_DATA_HOME") {
        if !xdg.is_empty() {
            dirs.push(PathBuf::from(xdg).join("applications"));
        }
    }
    if let Some(home) = std::env::var_os("HOME") {
        if !home.is_empty() {
            dirs.push(PathBuf::from(home).join(".local/share/applications"));
        }
    }
    dirs
}

impl PlatformBackend for LinuxPlatform {
    fn info(&self) -> PlatformInfo {
        let wayland = env_nonempty("WAYLAND_DISPLAY");
        let (screen_width, screen_height, display_backend, has_display) = match x11rb::connect(None) {
            Ok((conn, screen_num)) => {
                let screen = &conn.setup().roots[screen_num];
                let (w, h) = query_screen_dimensions(&conn, screen);
                let backend = if wayland { "xwayland" } else { "x11" };
                (w, h, backend.to_string(), true)
            }
            Err(_) if wayland => (0, 0, "wayland-no-xwayland".to_string(), false),
            Err(_) => (0, 0, "headless".to_string(), false),
        };

        let mut capabilities = vec!["filesystem".to_string(), "command".to_string()];
        if has_display {
            capabilities.push("capture".into());
            capabilities.push("input".into());
        }
        if which_exists("xclip") || which_exists("xsel") || which_exists("wl-paste") {
            capabilities.push("clipboard".into());
        }

        PlatformInfo {
            os: std::env::consts::OS.to_string(),
            arch: std::env::consts::ARCH.to_string(),
            screen_width,
            screen_height,
            display_backend,
            capabilities,
        }
    }

    fn capture_screen(&self) -> Result<CapturedFrame, PlatformError> {
        let (conn, screen_num) = self.connect_x11()?;
        match capture_via_x11rb(&conn, screen_num) {
            Ok(frame) => Ok(frame),
            Err(x11_err) => {
                tracing::warn!(error = %x11_err, "x11rb capture failed; trying scrot fallback");
                capture_via_scrot().map_err(|scrot_err| {
                    PlatformError::Capture(format!(
                        "x11rb failed ({x11_err}); scrot fallback failed ({scrot_err})"
                    ))
                })
            }
        }
    }

    fn click(
        &self,
        x: i32,
        y: i32,
        button: MouseButton,
        double: bool,
    ) -> Result<(), PlatformError> {
        let btn = x11_button(button);
        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let root = conn.setup().roots[screen_num].root;
            x11_glide_pointer(&conn, root, x, y)?;
            precise_sleep(Duration::from_millis(18));
            let reps = if double { 2 } else { 1 };
            for i in 0..reps {
                conn.xtest_fake_input(BUTTON_PRESS_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
                    .map_err(|e| PlatformError::Input(format!("xtest button press failed: {e}")))?;
                conn.flush()
                    .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
                precise_sleep(Duration::from_millis(18));
                conn.xtest_fake_input(BUTTON_RELEASE_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
                    .map_err(|e| {
                        PlatformError::Input(format!("xtest button release failed: {e}"))
                    })?;
                conn.flush()
                    .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
                if i + 1 < reps {
                    precise_sleep(Duration::from_millis(40));
                }
            }
            Ok(())
        });

        match x11_res {
            Ok(()) => Ok(()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => {
                let xs = x.to_string();
                let ys = y.to_string();
                let bs = btn.to_string();
                if double {
                    run_xdotool(&["mousemove", &xs, &ys, "click", "--repeat", "2", &bs])
                } else {
                    run_xdotool(&["mousemove", &xs, &ys, "click", &bs])
                }
            }
        }
    }

    fn move_mouse(&self, x: i32, y: i32) -> Result<(), PlatformError> {
        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let root = conn.setup().roots[screen_num].root;
            x11_glide_pointer(&conn, root, x, y)
        });

        match x11_res {
            Ok(()) => Ok(()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => {
                let xs = x.to_string();
                let ys = y.to_string();
                run_xdotool(&["mousemove", &xs, &ys])
            }
        }
    }

    fn scroll(&self, dir: ScrollDir, amount: i32) -> Result<(), PlatformError> {
        let count = amount.clamp(1, 100);
        let btn = x11_scroll_button(dir);
        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let root = conn.setup().roots[screen_num].root;
            for _ in 0..count {
                conn.xtest_fake_input(BUTTON_PRESS_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
                    .map_err(|e| PlatformError::Input(format!("xtest scroll press failed: {e}")))?;
                conn.xtest_fake_input(BUTTON_RELEASE_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
                    .map_err(|e| {
                        PlatformError::Input(format!("xtest scroll release failed: {e}"))
                    })?;
            }
            conn.flush()
                .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
            Ok(())
        });

        match x11_res {
            Ok(()) => Ok(()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => {
                let cs = count.to_string();
                let bs = btn.to_string();
                run_xdotool(&["click", "--repeat", &cs, &bs])
            }
        }
    }

    fn type_text(&self, text: &str) -> Result<(), PlatformError> {
        if text.is_empty() {
            return Ok(());
        }
        if env_nonempty("WAYLAND_DISPLAY") && !env_nonempty("DISPLAY") {
            return Err(wayland_portal_error());
        }
        // Prefer pure-Rust x11rb when all characters map cleanly onto the current X11 keymap;
        // fall back to xdotool for full Unicode or headless/XTest errors.
        if text.is_ascii() {
            let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
                let root = conn.setup().roots[screen_num].root;
                let shift_kc = lookup_keycode(&conn, 0xffe1)?
                    .map(|(kc, _)| kc)
                    .ok_or_else(|| PlatformError::Input("Shift_L keycode not found".into()))?;
                let mut plan = Vec::with_capacity(text.len());
                for ch in text.chars() {
                    let sym = match ch {
                        '\n' => 0xff0d,
                        '\t' => 0xff09,
                        c if c.is_ascii_graphic() || c == ' ' => c as u32,
                        _ => {
                            return Err(PlatformError::Input(format!(
                                "unmapped ASCII char: {ch:?}"
                            )))
                        }
                    };
                    let entry = lookup_keycode(&conn, sym)?.ok_or_else(|| {
                        PlatformError::Input(format!("keysym 0x{sym:x} not mapped"))
                    })?;
                    plan.push(entry);
                }
                for (kc, needs_shift) in plan {
                    if needs_shift {
                        send_key_event(&conn, root, shift_kc, true)?;
                    }
                    send_key_event(&conn, root, kc, true)?;
                    send_key_event(&conn, root, kc, false)?;
                    if needs_shift {
                        send_key_event(&conn, root, shift_kc, false)?;
                    }
                    conn.flush()
                        .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
                    precise_sleep(Duration::from_millis(2));
                }
                Ok(())
            });
            if x11_res.is_ok() {
                return Ok(());
            }
        }
        run_xdotool(&["type", "--clearmodifiers", "--delay", "12", "--", text])
    }

    fn press_key(&self, chord: &str) -> Result<(), PlatformError> {
        let parts: Vec<&str> = chord
            .split('+')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect();
        if parts.is_empty() {
            return Err(PlatformError::InvalidArg("empty key chord".into()));
        }

        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let root = conn.setup().roots[screen_num].root;
            let mut keycodes = Vec::with_capacity(parts.len() + 1);
            let shift_kc = lookup_keycode(&conn, 0xffe1)?.map(|(kc, _)| kc);
            let is_chord = parts.len() > 1;
            for part in &parts {
                // Lowercase single ASCII letters inside chords so `"Ctrl+M"` stays `ctrl+m`
                // instead of injecting a phantom Shift_L (`Ctrl+Shift+M`).
                let owned_low;
                let eff_part = if is_chord
                    && part.len() == 1
                    && part.as_bytes()[0].is_ascii_uppercase()
                {
                    owned_low = part.to_ascii_lowercase();
                    owned_low.as_str()
                } else {
                    part
                };
                let sym = keysym_for_name(eff_part)
                    .ok_or_else(|| PlatformError::InvalidArg(format!("unknown key '{part}'")))?;
                let (kc, needs_shift) = lookup_keycode(&conn, sym)?
                    .ok_or_else(|| PlatformError::Input(format!("key '{part}' not in keymap")))?;
                if needs_shift {
                    if let Some(sk) = shift_kc {
                        if !keycodes.contains(&sk) {
                            keycodes.push(sk);
                        }
                    }
                }
                if !keycodes.contains(&kc) {
                    keycodes.push(kc);
                }
            }
            if keycodes.len() > 1 {
                for &kc in &keycodes[..keycodes.len() - 1] {
                    send_key_event(&conn, root, kc, true)?;
                }
                conn.flush()
                    .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
                precise_sleep(Duration::from_millis(18));
                let last_kc = keycodes[keycodes.len() - 1];
                send_key_event(&conn, root, last_kc, true)?;
                send_key_event(&conn, root, last_kc, false)?;
                conn.flush()
                    .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
                precise_sleep(Duration::from_millis(18));
                for &kc in keycodes[..keycodes.len() - 1].iter().rev() {
                    send_key_event(&conn, root, kc, false)?;
                }
            } else {
                send_key_event(&conn, root, keycodes[0], true)?;
                send_key_event(&conn, root, keycodes[0], false)?;
            }
            conn.flush()
                .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
            Ok(())
        });

        match x11_res {
            Ok(()) => Ok(()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => {
                let mapped: Vec<String> = parts.iter().map(|p| xdotool_key_name(p)).collect();
                let joined = mapped.join("+");
                run_xdotool(&["key", "--clearmodifiers", &joined])
            }
        }
    }

    fn open_app(&self, target: &str) -> Result<String, PlatformError> {
        let trimmed = target.trim();
        if trimmed.is_empty() || trimmed.contains('\0') || trimmed.chars().any(char::is_control) {
            return Err(PlatformError::InvalidArg("invalid app target".into()));
        }
        if is_safe_url(trimmed) {
            let child = Command::new("xdg-open")
                .arg(trimmed)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| PlatformError::AppLaunch(format!("xdg-open failed: {e}")))?;
            return Ok(format!("opened url via xdg-open (pid={})", child.id()));
        }
        match Command::new(trimmed)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(child) => Ok(format!("launched {trimmed} (pid={})", child.id())),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                if trimmed.starts_with('-') {
                    return Err(PlatformError::InvalidArg(
                        "app target must not start with '-'".into(),
                    ));
                }
                let child = Command::new("xdg-open")
                    .arg(trimmed)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
                    .map_err(|e| {
                        PlatformError::AppLaunch(format!(
                            "failed to launch '{trimmed}' or xdg-open: {e}"
                        ))
                    })?;
                Ok(format!("opened '{trimmed}' via xdg-open (pid={})", child.id()))
            }
            Err(err) => Err(PlatformError::AppLaunch(format!(
                "failed to launch '{trimmed}': {err}"
            ))),
        }
    }

    fn run_command(&self, cmd: &str, timeout_ms: u64) -> Result<CommandOutput, PlatformError> {
        run_shell_command(cmd, timeout_ms)
    }

    fn read_file(&self, path: &str, max_bytes: usize) -> Result<String, PlatformError> {
        safe_read_file(path, self.allowed_roots.as_deref(), max_bytes)
    }

    fn write_file(&self, path: &str, content: &str) -> Result<(), PlatformError> {
        safe_write_file(path, self.allowed_roots.as_deref(), content)
    }

    fn list_dir(&self, path: &str) -> Result<Vec<DirEntryInfo>, PlatformError> {
        safe_list_dir(path, self.allowed_roots.as_deref())
    }

    fn clipboard_get(&self) -> Result<String, PlatformError> {
        let candidates: &[(&str, &[&str])] = &[
            ("xclip", &["-selection", "clipboard", "-o"]),
            ("xsel", &["--clipboard", "--output"]),
            ("wl-paste", &["--no-newline"]),
        ];
        for (bin, args) in candidates {
            if let Ok(out) = run_command_with_timeout(bin, args, 5_000) {
                if !out.timed_out && out.exit_code == 0 {
                    return Ok(out.stdout);
                }
            }
        }
        Err(PlatformError::Clipboard(
            "no working clipboard utility found (install xclip, xsel, or wl-clipboard)".into(),
        ))
    }

    fn clipboard_set(&self, text: &str) -> Result<(), PlatformError> {
        let candidates: &[(&str, &[&str])] = &[
            ("xclip", &["-selection", "clipboard", "-i"]),
            ("xsel", &["--clipboard", "--input"]),
            ("wl-copy", &[]),
        ];
        for (bin, args) in candidates {
            if let Ok(out) =
                run_command_with_stdin_and_timeout(bin, args, Some(text.as_bytes()), 5_000)
            {
                if !out.timed_out && out.exit_code == 0 {
                    return Ok(());
                }
            }
        }
        Err(PlatformError::Clipboard(
            "no working clipboard utility found (install xclip, xsel, or wl-clipboard)".into(),
        ))
    }

    fn drag_mouse(
        &self,
        x1: i32,
        y1: i32,
        x2: i32,
        y2: i32,
        button: MouseButton,
        steps: u32,
    ) -> Result<(), PlatformError> {
        let btn = x11_button(button);
        let points = [[x1, y1], [x2, y2]];
        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let root = conn.setup().roots[screen_num].root;
            xtest_stroke(&conn, root, &points, btn, steps)
        });
        match x11_res {
            Ok(()) => Ok(()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => xdotool_stroke(&points, btn, steps),
        }
    }

    fn draw_path(
        &self,
        points: &[[i32; 2]],
        button: MouseButton,
        steps_per_segment: u32,
    ) -> Result<(), PlatformError> {
        if points.len() < 2 || points.len() > MAX_PATH_POINTS {
            return Err(PlatformError::InvalidArg(format!(
                "draw_path requires 2..={MAX_PATH_POINTS} points, got {}",
                points.len()
            )));
        }
        let btn = x11_button(button);
        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let root = conn.setup().roots[screen_num].root;
            xtest_stroke(&conn, root, points, btn, steps_per_segment)
        });
        match x11_res {
            Ok(()) => Ok(()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => xdotool_stroke(points, btn, steps_per_segment),
        }
    }

    fn list_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        let x11_res = self.connect_x11().and_then(|(conn, screen_num)| {
            let screen = &conn.setup().roots[screen_num];
            list_windows_x11(&conn, screen)
        });
        match x11_res {
            Ok(wins) => Ok(wins.into_iter().map(|(_, info)| info).collect()),
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                Err(PlatformError::WaylandPortalRequired(msg))
            }
            Err(_) => Ok(list_windows_wmctrl()?
                .into_iter()
                .map(|(_, info)| info)
                .collect()),
        }
    }

    fn focus_window(&self, query: &str) -> Result<WindowInfo, PlatformError> {
        let trimmed = query.trim();
        if trimmed.is_empty() || trimmed.contains('\0') {
            return Err(PlatformError::InvalidArg("invalid window query".into()));
        }
        let q = trimmed.to_ascii_lowercase();

        let (conn_opt, windows) = match self.connect_x11() {
            Ok((conn, screen_num)) => {
                let list = list_windows_x11(&conn, &conn.setup().roots[screen_num]);
                match list {
                    Ok(wins) => (Some((conn, screen_num)), wins),
                    Err(_) => (None, list_windows_wmctrl()?),
                }
            }
            Err(PlatformError::WaylandPortalRequired(msg)) => {
                return Err(PlatformError::WaylandPortalRequired(msg));
            }
            Err(_) => (None, list_windows_wmctrl()?),
        };

        let mut best: Option<(u8, String, u32, WindowInfo)> = None;
        for (wid, info) in windows {
            if let Some(score) = match_text_score(&info.title, &q) {
                let lower = info.title.to_ascii_lowercase();
                let replace = match best.as_ref() {
                    None => true,
                    Some((bs, bt, _, _)) => (score, &lower) < (*bs, bt),
                };
                if replace {
                    best = Some((score, lower, wid, info));
                }
            }
        }
        let Some((_, _, wid, mut info)) = best else {
            return Err(PlatformError::InvalidArg(format!(
                "no visible window matching '{trimmed}'"
            )));
        };

        if let Some((conn, screen_num)) = conn_opt {
            focus_window_x11(&conn, &conn.setup().roots[screen_num], wid)?;
        } else {
            let hex_id = format!("0x{wid:08x}");
            let out = run_command_with_timeout("wmctrl", &["-ia", &hex_id], 5_000)
                .map_err(|e| PlatformError::Input(format!("wmctrl -ia failed: {e}")))?;
            if out.timed_out || out.exit_code != 0 {
                return Err(PlatformError::Input(format!(
                    "wmctrl -ia exited {}: {}",
                    out.exit_code,
                    out.stderr.trim()
                )));
            }
        }
        info.is_foreground = true;
        Ok(info)
    }

    fn list_apps(&self, query: &str) -> Result<Vec<AppEntry>, PlatformError> {
        if query.contains('\0') {
            return Err(PlatformError::InvalidArg(
                "app query contains null byte".into(),
            ));
        }
        let mut entries = Vec::new();
        for dir in linux_desktop_dirs() {
            if dir.is_dir() {
                scan_desktop_dir(&dir, 0, &mut entries);
            }
        }
        Ok(filter_and_sort_apps(entries, query))
    }

    fn inspect_ui(&self, max_elements: usize) -> Result<Vec<UiElementInfo>, PlatformError> {
        let info = self.info();
        let sw = info.screen_width.max(1) as f64;
        let sh = info.screen_height.max(1) as f64;
        let limit = max_elements.clamp(1, 64);
        let py = format!(
            "import json\ntry:\n import pyatspi\nexcept Exception:\n print('[]'); raise SystemExit(0)\n\
out=[]\nroles={{'push button','toggle button','text','entry','menu item','page tab','list item','check box','radio button','combo box','link','slider'}}\n\
def walk(node,depth=0):\n\
 if len(out)>={limit} or depth>8 or node is None: return\n\
 try:\n\
  role=(node.getRoleName() or '').lower()\n\
  name=(node.name or '').strip()\n\
  if role in roles and name:\n\
   comp=node.queryComponent(); ext=comp.getExtents(pyatspi.DESKTOP_COORDS)\n\
   if ext.width>=4 and ext.height>=4:\n\
    out.append({{'name':name[:48],'control_type':role,'norm_rect':[max(0,min(1000,round(ext.x/{sw}*1000))),max(0,min(1000,round(ext.y/{sh}*1000))),max(0,min(1000,round((ext.x+ext.width)/{sw}*1000))),max(0,min(1000,round((ext.y+ext.height)/{sh}*1000)))]}})\n\
 except Exception: pass\n\
 try:\n\
  for i in range(node.childCount):\n\
   if len(out)>={limit}: break\n\
   walk(node.getChildAtIndex(i),depth+1)\n\
 except Exception: pass\n\
try:\n\
 desk=pyatspi.Registry.getDesktop(0)\n\
 for i in range(desk.childCount):\n\
  app=desk.getChildAtIndex(i)\n\
  if app is None: continue\n\
  for j in range(app.childCount):\n\
   win=app.getChildAtIndex(j)\n\
   if win and win.getState().contains(pyatspi.STATE_ACTIVE):\n\
    walk(win); break\n\
except Exception: pass\nprint(json.dumps(out))"
        );
        let res = run_command_with_timeout("python3", &["-c", &py], 2_500);
        let Ok(out) = res else {
            return Ok(Vec::new());
        };
        let raw = out.stdout.trim();
        if raw.starts_with('[') {
            Ok(serde_json::from_str::<Vec<UiElementInfo>>(raw).unwrap_or_default())
        } else {
            Ok(Vec::new())
        }
    }

    fn click_ui(
        &self,
        name: &str,
        button: MouseButton,
        double: bool,
    ) -> Result<UiElementInfo, PlatformError> {
        let query = name.trim();
        if query.is_empty() || query.contains('\0') {
            return Err(PlatformError::InvalidArg("invalid UI control name".into()));
        }
        let elements = self.inspect_ui(64)?;
        let q_low = query.to_ascii_lowercase();
        let best = elements
            .into_iter()
            .filter_map(|el| match_text_score(&el.name, &q_low).map(|score| (score, el)))
            .min_by_key(|(score, _)| *score)
            .map(|(_, el)| el)
            .ok_or_else(|| {
                PlatformError::InvalidArg(format!("no foreground UI control matching '{query}'"))
            })?;
        let info = self.info();
        let sw = info.screen_width.max(1) as i64;
        let sh = info.screen_height.max(1) as i64;
        let cx_norm = ((best.norm_rect[0] + best.norm_rect[2]) / 2) as i64;
        let cy_norm = ((best.norm_rect[1] + best.norm_rect[3]) / 2) as i64;
        let px = ((cx_norm * sw) / 1000) as i32;
        let py = ((cy_norm * sh) / 1000) as i32;
        self.click(px, py, button, double)?;
        Ok(best)
    }
}

fn which_exists(bin: &str) -> bool {
    let Some(path_var) = std::env::var_os("PATH") else {
        return false;
    };
    std::env::split_paths(&path_var).any(|dir| dir.join(bin).is_file())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wayland_without_xwayland_returns_portal_error() {
        assert!(matches!(
            check_wayland_block(true, false),
            Err(PlatformError::WaylandPortalRequired(_))
        ));
        assert!(check_wayland_block(true, true).is_ok());
        assert!(check_wayland_block(false, false).is_ok());
        assert!(check_wayland_block(false, true).is_ok());
    }

    #[test]
    fn visual_channel_scaling_handles_8bit_and_5bit() {
        assert_eq!(scale_channel(0x00ab_cd12, 0x00ff_0000), 0xab);
        assert_eq!(scale_channel(0x00ab_cd12, 0x0000_ff00), 0xcd);
        assert_eq!(scale_channel(0x00ab_cd12, 0x0000_00ff), 0x12);
        assert_eq!(scale_channel(0b11111_000000_00000, 0b11111_000000_00000), 255);
        assert_eq!(scale_channel(0, 0x00ff_0000), 0);
    }

    #[test]
    fn parses_desktop_entries_and_filters_hidden() {
        let valid = "\
[Desktop Entry]
Type=Application
Name=My Paint
Exec=/usr/bin/my-paint %F
";
        let parsed = parse_desktop_entry(valid).unwrap();
        assert_eq!(parsed.name, "My Paint");
        assert_eq!(parsed.target, "/usr/bin/my-paint");
        assert_eq!(parsed.source, "desktop");

        let quoted = "\
[Desktop Entry]
Name=Quoted App
Exec=\"/opt/My App/bin\" %u
";
        assert_eq!(
            parse_desktop_entry(quoted).unwrap().target,
            "/opt/My App/bin"
        );

        let hidden = "\
[Desktop Entry]
Name=Hidden Utility
Exec=/usr/bin/hidden
NoDisplay=true
";
        assert!(parse_desktop_entry(hidden).is_none());

        let link = "\
[Desktop Entry]
Type=Link
Name=Docs
Exec=/usr/bin/xdg-open
";
        assert!(parse_desktop_entry(link).is_none());
    }

    #[test]
    fn parses_wmctrl_lines_with_and_without_class() {
        let with_cls = "0x02400003  0 navigator.Firefox  host  Mozilla Firefox";
        let (wid, info) = parse_wmctrl_line(with_cls, true).unwrap();
        assert_eq!(wid, 0x0240_0003);
        assert_eq!(info.id, 0x0240_0003u32.to_string());
        assert_eq!(info.app, "Firefox");
        assert_eq!(info.title, "Mozilla Firefox");

        let no_cls = "0x00a00007  0 host  Terminal Window";
        let (wid2, info2) = parse_wmctrl_line(no_cls, false).unwrap();
        assert_eq!(wid2, 0x00a0_0007);
        assert_eq!(info2.app, "");
        assert_eq!(info2.title, "Terminal Window");
    }

    #[test]
    fn interpolation_hits_exact_endpoint() {
        let pts = interpolate_segment(10, 20, 110, 220, 5);
        assert_eq!(pts.len(), 5);
        assert_eq!(pts[4], (110, 220));
        assert_eq!(pts[0], (30, 60));

        let clamped = interpolate_segment(0, 0, 10, 10, 0);
        assert_eq!(clamped, vec![(10, 10)]);
    }
}
