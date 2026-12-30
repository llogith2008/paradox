//! Windows platform backend using pure-Rust `windows-sys` bindings for
//! GDI `BitBlt`/`GetDIBits` capture, `SendInput` mouse/keyboard injection,
//! Win32 clipboard access, and PowerShell/`cmd.exe` execution.

use std::mem::size_of;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::ptr;

use windows_sys::Win32::Foundation::{GlobalFree, HANDLE, HGLOBAL};
use windows_sys::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits,
    ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT, DIB_RGB_COLORS,
    HBITMAP, HDC, SRCCOPY,
};
use windows_sys::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, GetClipboardData, OpenClipboard, SetClipboardData,
};
use windows_sys::Win32::System::Memory::{
    GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock, GMEM_MOVEABLE,
};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    SendInput, VkKeyScanW, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP,
    MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL, MOUSEINPUT, VIRTUAL_KEY, VK_BACK, VK_CONTROL, VK_DELETE, VK_DOWN, VK_END,
    VK_ESCAPE, VK_F1, VK_F10, VK_F11, VK_F12, VK_F2, VK_F3, VK_F4, VK_F5, VK_F6, VK_F7, VK_F8,
    VK_F9, VK_HOME, VK_INSERT, VK_LEFT, VK_LWIN, VK_MENU, VK_NEXT, VK_PRIOR, VK_RETURN, VK_RIGHT,
    VK_SHIFT, VK_SPACE, VK_TAB, VK_UP,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GetSystemMetrics, SM_CXSCREEN, SM_CXVIRTUALSCREEN, SM_CYSCREEN, SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, WHEEL_DELTA,
};

use crate::command::{run_shell_command, safe_list_dir, safe_read_file, safe_write_file};
use crate::delta::encode_jpeg_rgb;
use crate::{
    CapturedFrame, CommandOutput, DirEntryInfo, MouseButton, PlatformBackend, PlatformError,
    PlatformInfo, ScrollDir,
};

/// Win32 ABI constant for UTF-16 clipboard text (avoids pulling `Win32_System_Ole`).
const CF_UNICODETEXT: u32 = 13;

/// Windows desktop control backend using Win32 APIs via `windows-sys`.
#[derive(Debug, Clone, Default)]
pub struct WindowsPlatform {
    allowed_roots: Option<Vec<PathBuf>>,
}

impl WindowsPlatform {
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
}

struct ScreenDcGuard(HDC);
impl Drop for ScreenDcGuard {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                ReleaseDC(ptr::null_mut(), self.0);
            }
        }
    }
}

struct MemDcGuard(HDC);
impl Drop for MemDcGuard {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                DeleteDC(self.0);
            }
        }
    }
}

struct BitmapGuard(HBITMAP);
impl Drop for BitmapGuard {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                DeleteObject(self.0);
            }
        }
    }
}

struct ClipboardGuard;
impl Drop for ClipboardGuard {
    fn drop(&mut self) {
        unsafe {
            CloseClipboard();
        }
    }
}

fn virtual_screen_rect() -> (i32, i32, i32, i32) {
    unsafe {
        let vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
        let vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
        let vw = GetSystemMetrics(SM_CXVIRTUALSCREEN);
        let vh = GetSystemMetrics(SM_CYVIRTUALSCREEN);
        if vw > 0 && vh > 0 {
            (vx, vy, vw, vh)
        } else {
            let w = GetSystemMetrics(SM_CXSCREEN).max(1);
            let h = GetSystemMetrics(SM_CYSCREEN).max(1);
            (0, 0, w, h)
        }
    }
}

fn normalize_absolute(x: i32, y: i32) -> (i32, i32) {
    let (vx, vy, vw, vh) = virtual_screen_rect();
    let nx = ((x - vx) as i64 * 65_535 / (vw.max(2) - 1) as i64).clamp(0, 65_535) as i32;
    let ny = ((y - vy) as i64 * 65_535 / (vh.max(2) - 1) as i64).clamp(0, 65_535) as i32;
    (nx, ny)
}

fn mouse_input(dx: i32, dy: i32, mouse_data: u32, flags: u32) -> INPUT {
    INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dx,
                dy,
                mouseData: mouse_data,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    }
}

fn key_input(vk: VIRTUAL_KEY, scan: u16, flags: u32) -> INPUT {
    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: vk,
                wScan: scan,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    }
}

fn send_inputs(inputs: &[INPUT]) -> Result<(), PlatformError> {
    if inputs.is_empty() {
        return Ok(());
    }
    let sent = unsafe { SendInput(inputs.len() as u32, inputs.as_ptr(), size_of::<INPUT>() as i32) };
    if sent as usize != inputs.len() {
        return Err(PlatformError::Input(format!(
            "SendInput dispatched {sent}/{} events",
            inputs.len()
        )));
    }
    Ok(())
}

fn vk_for_name(name: &str) -> Option<(VIRTUAL_KEY, bool)> {
    let lower = name.trim().to_ascii_lowercase();
    let vk = match lower.as_str() {
        "ctrl" | "control" | "ctrl_l" | "control_l" | "ctrl_r" => VK_CONTROL,
        "shift" | "shift_l" | "shift_r" => VK_SHIFT,
        "alt" | "alt_l" | "alt_r" => VK_MENU,
        "win" | "super" | "meta" | "lwin" => VK_LWIN,
        "enter" | "return" => VK_RETURN,
        "esc" | "escape" => VK_ESCAPE,
        "tab" => VK_TAB,
        "backspace" | "bksp" => VK_BACK,
        "delete" | "del" => VK_DELETE,
        "insert" | "ins" => VK_INSERT,
        "home" => VK_HOME,
        "end" => VK_END,
        "pageup" | "pgup" | "prior" => VK_PRIOR,
        "pagedown" | "pgdn" | "next" => VK_NEXT,
        "left" => VK_LEFT,
        "up" => VK_UP,
        "right" => VK_RIGHT,
        "down" => VK_DOWN,
        "space" => VK_SPACE,
        "f1" => VK_F1,
        "f2" => VK_F2,
        "f3" => VK_F3,
        "f4" => VK_F4,
        "f5" => VK_F5,
        "f6" => VK_F6,
        "f7" => VK_F7,
        "f8" => VK_F8,
        "f9" => VK_F9,
        "f10" => VK_F10,
        "f11" => VK_F11,
        "f12" => VK_F12,
        _ => {
            let mut chars = name.chars();
            let ch = chars.next()?;
            if chars.next().is_some() {
                return None;
            }
            let scan = unsafe { VkKeyScanW(ch as u16) };
            if scan == -1 {
                return None;
            }
            let vk = (scan & 0xff) as VIRTUAL_KEY;
            let needs_shift = ((scan >> 8) & 0x01) != 0;
            return Some((vk, needs_shift));
        }
    };
    Some((vk, false))
}

fn is_safe_url(target: &str) -> bool {
    (target.starts_with("http://") || target.starts_with("https://"))
        && !target
            .chars()
            .any(|c| c.is_control() || c.is_whitespace() || "\"'&|;^%<>`".contains(c))
}

impl PlatformBackend for WindowsPlatform {
    fn info(&self) -> PlatformInfo {
        let (_vx, _vy, vw, vh) = virtual_screen_rect();
        PlatformInfo {
            os: std::env::consts::OS.to_string(),
            arch: std::env::consts::ARCH.to_string(),
            screen_width: vw.max(0) as u32,
            screen_height: vh.max(0) as u32,
            display_backend: "win32-gdi".to_string(),
            capabilities: vec![
                "capture".into(),
                "input".into(),
                "clipboard".into(),
                "filesystem".into(),
                "command".into(),
            ],
        }
    }

    fn capture_screen(&self) -> Result<CapturedFrame, PlatformError> {
        let (vx, vy, vw, vh) = virtual_screen_rect();
        if vw <= 0 || vh <= 0 {
            return Err(PlatformError::Capture(
                "invalid Windows screen dimensions".into(),
            ));
        }

        let screen_dc = ScreenDcGuard(unsafe { GetDC(ptr::null_mut()) });
        if screen_dc.0.is_null() {
            return Err(PlatformError::Capture("GetDC returned null".into()));
        }
        let mem_dc = MemDcGuard(unsafe { CreateCompatibleDC(screen_dc.0) });
        if mem_dc.0.is_null() {
            return Err(PlatformError::Capture(
                "CreateCompatibleDC returned null".into(),
            ));
        }
        let bitmap = BitmapGuard(unsafe { CreateCompatibleBitmap(screen_dc.0, vw, vh) });
        if bitmap.0.is_null() {
            return Err(PlatformError::Capture(
                "CreateCompatibleBitmap returned null".into(),
            ));
        }

        let old_obj = unsafe { SelectObject(mem_dc.0, bitmap.0) };
        if old_obj.is_null() {
            return Err(PlatformError::Capture("SelectObject returned null".into()));
        }

        let blt_ok = unsafe {
            BitBlt(
                mem_dc.0,
                0,
                0,
                vw,
                vh,
                screen_dc.0,
                vx,
                vy,
                SRCCOPY | CAPTUREBLT,
            )
        };
        if blt_ok == 0 {
            unsafe {
                SelectObject(mem_dc.0, old_obj);
            }
            return Err(PlatformError::Capture("BitBlt failed".into()));
        }

        let mut bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: vw,
                biHeight: -vh, // top-down DIB
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB,
                biSizeImage: 0,
                biXPelsPerMeter: 0,
                biYPelsPerMeter: 0,
                biClrUsed: 0,
                biClrImportant: 0,
            },
            bmiColors: [unsafe { std::mem::zeroed() }],
        };

        let bgra_len = (vw as usize)
            .checked_mul(vh as usize)
            .and_then(|px| px.checked_mul(4))
            .ok_or_else(|| PlatformError::Capture("DIB buffer size overflow".into()))?;
        let mut bgra = vec![0u8; bgra_len];

        let rows = unsafe {
            GetDIBits(
                mem_dc.0,
                bitmap.0,
                0,
                vh as u32,
                bgra.as_mut_ptr() as *mut _,
                &mut bmi,
                DIB_RGB_COLORS,
            )
        };
        unsafe {
            SelectObject(mem_dc.0, old_obj);
        }
        if rows == 0 {
            return Err(PlatformError::Capture("GetDIBits returned 0 rows".into()));
        }

        let mut raw_rgb = Vec::with_capacity((vw as usize) * (vh as usize) * 3);
        for px in bgra.chunks_exact(4) {
            raw_rgb.push(px[2]);
            raw_rgb.push(px[1]);
            raw_rgb.push(px[0]);
        }

        let w = vw as u32;
        let h = vh as u32;
        let jpeg_bytes = encode_jpeg_rgb(w, h, &raw_rgb, 80)?;
        Ok(CapturedFrame {
            width: w,
            height: h,
            jpeg_bytes,
            raw_rgb,
            source: "win32-gdi".to_string(),
        })
    }

    fn click(
        &self,
        x: i32,
        y: i32,
        button: MouseButton,
        double: bool,
    ) -> Result<(), PlatformError> {
        let (nx, ny) = normalize_absolute(x, y);
        let (down, up) = match button {
            MouseButton::Left => (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            MouseButton::Right => (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            MouseButton::Middle => (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        };
        let mut events = Vec::with_capacity(if double { 5 } else { 3 });
        events.push(mouse_input(
            nx,
            ny,
            0,
            MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        ));
        events.push(mouse_input(0, 0, 0, down));
        events.push(mouse_input(0, 0, 0, up));
        if double {
            events.push(mouse_input(0, 0, 0, down));
            events.push(mouse_input(0, 0, 0, up));
        }
        send_inputs(&events)
    }

    fn move_mouse(&self, x: i32, y: i32) -> Result<(), PlatformError> {
        let (nx, ny) = normalize_absolute(x, y);
        let ev = mouse_input(
            nx,
            ny,
            0,
            MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        );
        send_inputs(&[ev])
    }

    fn scroll(&self, dir: ScrollDir, amount: i32) -> Result<(), PlatformError> {
        let steps = amount.clamp(1, 100);
        let wheel_unit = WHEEL_DELTA as i32;
        let (flag, delta) = match dir {
            ScrollDir::Up => (MOUSEEVENTF_WHEEL, wheel_unit.saturating_mul(steps)),
            ScrollDir::Down => (MOUSEEVENTF_WHEEL, -wheel_unit.saturating_mul(steps)),
            ScrollDir::Right => (MOUSEEVENTF_HWHEEL, wheel_unit.saturating_mul(steps)),
            ScrollDir::Left => (MOUSEEVENTF_HWHEEL, -wheel_unit.saturating_mul(steps)),
        };
        send_inputs(&[mouse_input(0, 0, delta as u32, flag)])
    }

    fn type_text(&self, text: &str) -> Result<(), PlatformError> {
        if text.is_empty() {
            return Ok(());
        }
        let mut events = Vec::with_capacity(text.len() * 2);
        for unit in text.encode_utf16() {
            events.push(key_input(0, unit, KEYEVENTF_UNICODE));
            events.push(key_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP));
        }
        send_inputs(&events)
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

        let mut vks: Vec<VIRTUAL_KEY> = Vec::with_capacity(parts.len() + 1);
        for part in &parts {
            let (vk, needs_shift) = vk_for_name(part)
                .ok_or_else(|| PlatformError::InvalidArg(format!("unknown key '{part}'")))?;
            if needs_shift && !vks.contains(&VK_SHIFT) {
                vks.push(VK_SHIFT);
            }
            vks.push(vk);
        }

        let mut events = Vec::with_capacity(vks.len() * 2);
        for &vk in &vks {
            events.push(key_input(vk, 0, 0));
        }
        for &vk in vks.iter().rev() {
            events.push(key_input(vk, 0, KEYEVENTF_KEYUP));
        }
        send_inputs(&events)
    }

    fn open_app(&self, target: &str) -> Result<String, PlatformError> {
        let trimmed = target.trim();
        if trimmed.is_empty() || trimmed.contains('\0') || trimmed.chars().any(char::is_control) {
            return Err(PlatformError::InvalidArg("invalid app target".into()));
        }
        if is_safe_url(trimmed) {
            let child = Command::new("rundll32.exe")
                .args(["url.dll,FileProtocolHandler", trimmed])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|e| PlatformError::AppLaunch(format!("failed to open url: {e}")))?;
            return Ok(format!("opened url (pid={})", child.id()));
        }
        let child = Command::new(trimmed)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| PlatformError::AppLaunch(format!("failed to launch '{trimmed}': {e}")))?;
        Ok(format!("launched {trimmed} (pid={})", child.id()))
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
        if unsafe { OpenClipboard(ptr::null_mut()) } == 0 {
            return Err(PlatformError::Clipboard("OpenClipboard failed".into()));
        }
        let _guard = ClipboardGuard;

        let handle: HANDLE = unsafe { GetClipboardData(CF_UNICODETEXT) };
        if handle.is_null() {
            return Ok(String::new());
        }
        let byte_size = unsafe { GlobalSize(handle as HGLOBAL) };
        let max_u16 = (byte_size / size_of::<u16>()).min(16 * 1024 * 1024);
        if max_u16 == 0 {
            return Ok(String::new());
        }
        let ptr = unsafe { GlobalLock(handle as HGLOBAL) } as *const u16;
        if ptr.is_null() {
            return Err(PlatformError::Clipboard("GlobalLock failed".into()));
        }

        let mut len = 0usize;
        unsafe {
            while len < max_u16 && *ptr.add(len) != 0 {
                len += 1;
            }
        }
        let slice = unsafe { std::slice::from_raw_parts(ptr, len) };
        let text = String::from_utf16_lossy(slice);
        unsafe {
            GlobalUnlock(handle as HGLOBAL);
        }
        Ok(text)
    }

    fn clipboard_set(&self, text: &str) -> Result<(), PlatformError> {
        let mut utf16: Vec<u16> = text.encode_utf16().collect();
        utf16.push(0);
        let byte_len = utf16.len() * size_of::<u16>();

        if unsafe { OpenClipboard(ptr::null_mut()) } == 0 {
            return Err(PlatformError::Clipboard("OpenClipboard failed".into()));
        }
        let _guard = ClipboardGuard;

        if unsafe { EmptyClipboard() } == 0 {
            return Err(PlatformError::Clipboard("EmptyClipboard failed".into()));
        }

        let hmem: HGLOBAL = unsafe { GlobalAlloc(GMEM_MOVEABLE, byte_len) };
        if hmem.is_null() {
            return Err(PlatformError::Clipboard("GlobalAlloc failed".into()));
        }

        let dest = unsafe { GlobalLock(hmem) } as *mut u16;
        if dest.is_null() {
            unsafe {
                GlobalFree(hmem);
            }
            return Err(PlatformError::Clipboard("GlobalLock failed".into()));
        }
        unsafe {
            ptr::copy_nonoverlapping(utf16.as_ptr(), dest, utf16.len());
            GlobalUnlock(hmem);
        }

        let res = unsafe { SetClipboardData(CF_UNICODETEXT, hmem as HANDLE) };
        if res.is_null() {
            // Only free if SetClipboardData failed; on success the OS owns hmem.
            unsafe {
                GlobalFree(hmem);
            }
            return Err(PlatformError::Clipboard("SetClipboardData failed".into()));
        }
        Ok(())
    }
}
