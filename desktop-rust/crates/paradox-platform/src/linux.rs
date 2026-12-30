//! Linux platform backend using pure-Rust `x11rb` (X11 wire protocol, XTest, RandR)
//! with `xdotool`/`scrot` CLI fallbacks and explicit Wayland portal detection.

use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use x11rb::connection::Connection;
use x11rb::protocol::randr::ConnectionExt as RandrExt;
use x11rb::protocol::xproto::{
    ConnectionExt as XprotoExt, ImageFormat, ImageOrder, Screen, VisualClass,
    BUTTON_PRESS_EVENT, BUTTON_RELEASE_EVENT, KEY_PRESS_EVENT, KEY_RELEASE_EVENT,
    MOTION_NOTIFY_EVENT,
};
use x11rb::protocol::xtest::ConnectionExt as XtestExt;
use x11rb::rust_connection::RustConnection;
use x11rb::CURRENT_TIME;

use crate::command::{
    run_command_with_stdin_and_timeout, run_command_with_timeout, run_shell_command, safe_list_dir,
    safe_read_file, safe_write_file,
};
use crate::delta::encode_jpeg_rgb;
use crate::{
    CapturedFrame, CommandOutput, DirEntryInfo, MouseButton, PlatformBackend, PlatformError,
    PlatformInfo, ScrollDir,
};

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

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
            conn.xtest_fake_input(
                MOTION_NOTIFY_EVENT,
                0,
                CURRENT_TIME,
                root,
                x as i16,
                y as i16,
                0,
            )
            .map_err(|e| PlatformError::Input(format!("xtest move failed: {e}")))?;
            let reps = if double { 2 } else { 1 };
            for i in 0..reps {
                conn.xtest_fake_input(BUTTON_PRESS_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
                    .map_err(|e| PlatformError::Input(format!("xtest button press failed: {e}")))?;
                conn.xtest_fake_input(BUTTON_RELEASE_EVENT, btn, CURRENT_TIME, root, 0, 0, 0)
                    .map_err(|e| {
                        PlatformError::Input(format!("xtest button release failed: {e}"))
                    })?;
                conn.flush()
                    .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
                if i + 1 < reps {
                    thread::sleep(Duration::from_millis(40));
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
            conn.xtest_fake_input(
                MOTION_NOTIFY_EVENT,
                0,
                CURRENT_TIME,
                root,
                x as i16,
                y as i16,
                0,
            )
            .map_err(|e| PlatformError::Input(format!("xtest move failed: {e}")))?;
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
                }
                conn.flush()
                    .map_err(|e| PlatformError::Input(format!("x11 flush failed: {e}")))?;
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
            for part in &parts {
                let sym = keysym_for_name(part)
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
                keycodes.push(kc);
            }
            for &kc in &keycodes {
                send_key_event(&conn, root, kc, true)?;
            }
            for &kc in keycodes.iter().rev() {
                send_key_event(&conn, root, kc, false)?;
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
}
