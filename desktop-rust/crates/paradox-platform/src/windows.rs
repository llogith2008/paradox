//! Windows platform backend using pure-Rust `windows-sys` bindings for
//! GDI `BitBlt`/`GetDIBits` capture, `SendInput` mouse/keyboard injection,
//! `ShellExecuteW` app launching, Win32 window management, clipboard access,
//! and PowerShell/`cmd.exe` execution.

use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::mem::size_of;
use std::path::{Path, PathBuf};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::ptr;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::{Mutex, Once, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use windows_sys::Win32::Foundation::{
    BOOL, CloseHandle, GlobalFree, HANDLE, HGLOBAL, HWND, LPARAM, POINT,
};
use windows_sys::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits,
    ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, HBITMAP, HDC,
    SRCCOPY,
};
use windows_sys::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, GetClipboardData, OpenClipboard, SetClipboardData,
};
use windows_sys::Win32::System::Memory::{
    GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock, GMEM_MOVEABLE,
};
use windows_sys::Win32::System::Threading::{
    AttachThreadInput, GetCurrentThreadId, OpenProcess, QueryFullProcessImageNameW,
    PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION,
};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    MapVirtualKeyW, SendInput, VkKeyScanW, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_WHEEL, MOUSEINPUT, VIRTUAL_KEY, VK_ADD, VK_APPS,
    VK_BACK, VK_CAPITAL, VK_CONTROL, VK_DELETE, VK_DIVIDE, VK_DOWN, VK_END, VK_ESCAPE, VK_F1,
    VK_F10, VK_F11, VK_F12, VK_F2, VK_F3, VK_F4, VK_F5, VK_F6, VK_F7, VK_F8, VK_F9, VK_HOME,
    VK_INSERT, VK_LEFT, VK_LWIN, VK_MEDIA_NEXT_TRACK, VK_MEDIA_PLAY_PAUSE, VK_MEDIA_PREV_TRACK,
    VK_MEDIA_STOP, VK_MENU, VK_MULTIPLY, VK_NEXT, VK_NUMLOCK, VK_OEM_1, VK_OEM_2, VK_OEM_3,
    VK_OEM_4, VK_OEM_5, VK_OEM_6, VK_OEM_7, VK_OEM_COMMA, VK_OEM_MINUS, VK_OEM_PERIOD,
    VK_OEM_PLUS, VK_PAUSE, VK_PRIOR, VK_RETURN, VK_RIGHT, VK_SHIFT, VK_SNAPSHOT, VK_SPACE,
    VK_SUBTRACT, VK_TAB, VK_UP, VK_VOLUME_DOWN, VK_VOLUME_MUTE, VK_VOLUME_UP,
};
use windows_sys::Win32::UI::Shell::ShellExecuteW;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    BringWindowToTop, EnumWindows, GetAncestor, GetClassNameW, GetCursorPos, GetForegroundWindow,
    GetSystemMetrics, GetWindowTextLengthW, GetWindowTextW, GetWindowThreadProcessId, IsIconic,
    IsWindowVisible, SetCursorPos, SetForegroundWindow, ShowWindow, WindowFromPoint, GA_ROOT,
    SM_CXSCREEN, SM_CXVIRTUALSCREEN, SM_CYSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN, SW_RESTORE, SW_SHOWNORMAL, WHEEL_DELTA,
};

use crate::command::{run_shell_command, safe_list_dir, safe_read_file, safe_write_file};
use crate::delta::encode_jpeg_rgb;
use crate::terminal::{TerminalExecOutput, TerminalManager};
use crate::{
    filter_and_sort_apps, interpolate_segment, match_text_score, AppEntry, CapturedFrame,
    CommandOutput, DirEntryInfo, MouseButton, PlatformBackend, PlatformError, PlatformInfo,
    ScrollDir, UiElementInfo, WindowInfo,
};

/// Win32 ABI constant for UTF-16 clipboard text (avoids pulling `Win32_System_Ole`).
const CF_UNICODETEXT: u32 = 13;
const START_MENU_MAX_DEPTH: usize = 4;
const START_MENU_MAX_ENTRIES: usize = 2_000;
const APP_CACHE_TTL: Duration = Duration::from_secs(60);
const CLICK_HOVER_SETTLE: Duration = Duration::from_millis(25);
const CLICK_DOWN_SETTLE: Duration = Duration::from_millis(25);
const FAST_CLICK_HOVER_SETTLE: Duration = Duration::from_millis(18);
const FAST_CLICK_DOWN_SETTLE: Duration = Duration::from_millis(18);
const MODIFIER_SETTLE: Duration = Duration::from_millis(20);
const TYPE_CHUNK_EVENTS: usize = 48;
const TYPE_CHUNK_GAP: Duration = Duration::from_millis(2);
const DOUBLE_CLICK_GAP: Duration = Duration::from_millis(40);
const DRAG_PRE_SETTLE: Duration = Duration::from_millis(25);
const DRAG_STEP_DELAY: Duration = Duration::from_millis(3);
const DRAG_DOWN_SETTLE: Duration = Duration::from_millis(30);
const DRAG_UP_SETTLE: Duration = Duration::from_millis(15);
const MAX_PATH_POINTS: usize = 500;
static DPI_INIT: Once = Once::new();

fn ensure_dpi_aware() {
    DPI_INIT.call_once(|| {
        use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
        type SetDpiCtxFn = unsafe extern "system" fn(isize) -> i32;
        let user32: Vec<u16> = "user32.dll\0".encode_utf16().collect();
        unsafe {
            let hmod = GetModuleHandleW(user32.as_ptr());
            if hmod.is_null() {
                return;
            }
            if let Some(proc_fn) =
                GetProcAddress(hmod, b"SetProcessDpiAwarenessContext\0".as_ptr())
            {
                let set_fn: SetDpiCtxFn = std::mem::transmute(proc_fn);
                // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
                let _ = set_fn(-4);
            }
        }
    });
}

const BUILTIN_APPS: &[(&str, &str)] = &[
    ("Paint", "mspaint"),
    ("Chrome", "chrome"),
    ("Edge", "msedge"),
    ("Notepad", "notepad"),
    ("Calculator", "calc"),
    ("Terminal", "wt"),
    ("PowerShell", "powershell"),
    ("Explorer", "explorer"),
    ("Settings", "ms-settings:"),
    ("WhatsApp", "whatsapp:"),
    ("Snipping Tool", "ms-screenclip:"),
    ("Task Manager", "taskmgr"),
];

const SAFE_APP_URIS: &[&str] = &["ms-settings:", "ms-screenclip:", "whatsapp:"];

static START_MENU_CACHE: Mutex<Option<(Instant, Vec<AppEntry>)>> = Mutex::new(None);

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
    ensure_dpi_aware();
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

/// Build a VK keyboard event populated with the real hardware scan code (`MAPVK_VK_TO_VSC = 0`)
/// so Office, Chrome/Electron, WinUI3, and Windows Search honor shortcuts identically to physical keys.
fn vk_key_input(vk: VIRTUAL_KEY, flags: u32) -> INPUT {
    let scan = unsafe { MapVirtualKeyW(vk as u32, 0) } as u16;
    key_input(vk, scan, flags)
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
        "volume_up" | "vol_up" | "audio_raise_volume" => VK_VOLUME_UP,
        "volume_down" | "vol_down" | "audio_lower_volume" => VK_VOLUME_DOWN,
        "volume_mute" | "vol_mute" | "mute" | "audio_mute" => VK_VOLUME_MUTE,
        "media_play_pause" | "play_pause" | "audio_play" => VK_MEDIA_PLAY_PAUSE,
        "media_next" | "next_track" | "audio_next" => VK_MEDIA_NEXT_TRACK,
        "media_prev" | "prev_track" | "audio_prev" => VK_MEDIA_PREV_TRACK,
        "media_stop" | "audio_stop" => VK_MEDIA_STOP,
        "plus" | "equal" | "equals" => VK_OEM_PLUS,
        "minus" | "dash" | "hyphen" => VK_OEM_MINUS,
        "comma" => VK_OEM_COMMA,
        "period" | "dot" => VK_OEM_PERIOD,
        "slash" => VK_OEM_2,
        "backslash" => VK_OEM_5,
        "semicolon" => VK_OEM_1,
        "quote" | "apostrophe" => VK_OEM_7,
        "lbracket" | "bracketleft" => VK_OEM_4,
        "rbracket" | "bracketright" => VK_OEM_6,
        "backtick" | "grave" => VK_OEM_3,
        "capslock" | "caps" => VK_CAPITAL,
        "numlock" => VK_NUMLOCK,
        "printscreen" | "prtsc" | "snapshot" => VK_SNAPSHOT,
        "pause" => VK_PAUSE,
        "contextmenu" | "menu" | "apps" => VK_APPS,
        "add" | "numpad_add" => VK_ADD,
        "subtract" | "numpad_sub" => VK_SUBTRACT,
        "multiply" | "numpad_mul" => VK_MULTIPLY,
        "divide" | "numpad_div" => VK_DIVIDE,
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

fn mouse_button_flags(button: MouseButton) -> (u32, u32) {
    match button {
        MouseButton::Left => (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        MouseButton::Right => (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        MouseButton::Middle => (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
}

fn move_mouse_abs(x: i32, y: i32) -> Result<(), PlatformError> {
    let (nx, ny) = normalize_absolute(x, y);
    send_inputs(&[mouse_input(
        nx,
        ny,
        0,
        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
    )])?;
    let mut pt = POINT { x: 0, y: 0 };
    if unsafe { GetCursorPos(&mut pt) } != 0
        && ((pt.x - x).abs() > 2 || (pt.y - y).abs() > 2)
    {
        // Fallback to direct physical virtual-screen positioning if SendInput drifted or rounded.
        let _ = unsafe { SetCursorPos(x, y) };
        if unsafe { GetCursorPos(&mut pt) } != 0
            && ((pt.x - x).abs() > 10 || (pt.y - y).abs() > 10)
        {
            tracing::warn!(
                target_x = x,
                target_y = y,
                actual_x = pt.x,
                actual_y = pt.y,
                "cursor move landed off-target (possible UIPI elevation boundary)"
            );
        }
    }
    Ok(())
}

/// High-resolution sleep bypassing Windows' default 15.6 ms timer quantization
/// so 240+ Hz cursor glides, drags, and WinUI3/Electron click holds stay exact.
fn precise_sleep(dur: Duration) {
    if dur.is_zero() {
        return;
    }
    let deadline = Instant::now() + dur;
    while let Some(rem) = deadline.checked_duration_since(Instant::now()) {
        if rem > Duration::from_millis(16) {
            thread::sleep(rem - Duration::from_millis(16));
        } else {
            std::hint::spin_loop();
        }
    }
}

/// Auto-focus the top-level window beneath `(x, y)` before clicking so Click #1 on an
/// unfocused window triggers the button immediately instead of only activating the window.
/// Skips taskbar windows so clicking Start/Search/tray icons doesn't dismiss open popups.
fn ensure_window_focused_at(x: i32, y: i32) {
    let hit = unsafe { WindowFromPoint(POINT { x, y }) };
    if hit.is_null() {
        return;
    }
    let root = unsafe { GetAncestor(hit, GA_ROOT) };
    let target = if root.is_null() { hit } else { root };
    if !target.is_null() && target != unsafe { GetForegroundWindow() } {
        let mut cls_buf = [0u16; 64];
        let n = unsafe { GetClassNameW(target, cls_buf.as_mut_ptr(), cls_buf.len() as i32) };
        if n > 0 {
            let cls = String::from_utf16_lossy(&cls_buf[..n as usize]);
            if cls == "Shell_TrayWnd" || cls == "Shell_SecondaryTrayWnd" {
                return;
            }
        }
        unsafe {
            SetForegroundWindow(target);
        }
        precise_sleep(Duration::from_millis(25));
    }
}

enum UiaQueryOutcome {
    Line(String),
    Timeout,
    BrokenPipe,
}

/// Persistent background PowerShell UI Automation worker with hard per-query timeouts.
/// Loads `UIAutomationClient` once and reads stdout on a helper thread so a hung UWP/game
/// UIA tree (e.g. Solitaire) can never block `batch_actions` / `inspect_ui` past ~1.5-3.2s.
struct UiaWorker {
    child: Child,
    stdin: ChildStdin,
    rx: Receiver<Option<String>>,
    warm: bool,
}

fn encode_ps_utf16le_b64(script: &str) -> String {
    let mut bytes = Vec::with_capacity(script.len() * 2);
    for u in script.encode_utf16() {
        bytes.extend_from_slice(&u.to_le_bytes());
    }
    BASE64_STD.encode(&bytes)
}

impl UiaWorker {
    fn spawn() -> Option<Self> {
        // Bounded TreeWalker BFS with per-window Stopwatch budgets so heavy WinUI3/WebView2 apps
        // (Apple Music, Settings, WhatsApp) never stall the worker or drop taskbar boxes.
        let script = concat!(
            "$ProgressPreference = 'SilentlyContinue'; ",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; ",
            "Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes; ",
            "if(-not ('ParadoxUia.Native' -as [type])){ ",
            "  try { Add-Type -Namespace ParadoxUia -Name Native -MemberDefinition '[DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] public static extern IntPtr FindWindowW(string cls, string title); [DllImport(\"user32.dll\")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v);' } catch {} ",
            "}; ",
            "if('ParadoxUia.Native' -as [type]){ try { [void][ParadoxUia.Native]::SetProcessDpiAwarenessContext([IntPtr](-4)) } catch {} }; ",
            "$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker; ",
            "$want = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase); ",
            "@('Button','SplitButton','Edit','Document','ComboBox','MenuItem','TabItem','ListItem','CheckBox','RadioButton','Slider','Hyperlink') | ForEach-Object { [void]$want.Add($_) }; ",
            "function Collect-UiaBfs($h, $cap, $budgetMs, $vx, $vy, $sw, $sh, $out, $seen){ ",
            "  if($h -eq [IntPtr]::Zero -or $out.Count -ge $cap){ return }; ",
            "  $timer = [System.Diagnostics.Stopwatch]::StartNew(); ",
            "  try{ ",
            "    $root = [System.Windows.Automation.AutomationElement]::FromHandle($h); ",
            "    if(-not $root){ return }; ",
            "    $q = New-Object 'System.Collections.Generic.Queue[System.Windows.Automation.AutomationElement]'; ",
            "    $q.Enqueue($root); ",
            "    $visited = 0; ",
            "    while($q.Count -gt 0 -and $out.Count -lt $cap -and $visited -lt 320 -and $timer.ElapsedMilliseconds -lt $budgetMs){ ",
            "      $el = $q.Dequeue(); $visited++; ",
            "      try{ ",
            "        $off = $el.Current.IsOffscreen; ",
            "        if(-not $off){ ",
            "          $ct = $el.Current.ControlType.ProgrammaticName -replace '^ControlType\\.',''; ",
            "          if($want.Contains($ct)){ ",
            "            $name = $el.Current.Name; ",
            "            if(-not [string]::IsNullOrWhiteSpace($name)){ ",
            "              $r = $el.Current.BoundingRectangle; ",
            "              if(-not $r.IsEmpty -and $r.Width -ge 4 -and $r.Height -ge 4){ ",
            "                $x0=[math]::Max(0,[math]::Min(1000,[int][math]::Round((($r.Left-$vx)/$sw)*1000))); ",
            "                $y0=[math]::Max(0,[math]::Min(1000,[int][math]::Round((($r.Top-$vy)/$sh)*1000))); ",
            "                $x1=[math]::Max(0,[math]::Min(1000,[int][math]::Round((($r.Right-$vx)/$sw)*1000))); ",
            "                $y1=[math]::Max(0,[math]::Min(1000,[int][math]::Round((($r.Bottom-$vy)/$sh)*1000))); ",
            "                $k = \"$([int](($x0+$x1)/16))_$([int](($y0+$y1)/16))\"; ",
            "                if($seen.Add($k)){ ",
            "                  $out.Add([pscustomobject]@{name=$name.Trim();control_type=$ct;norm_rect=@($x0,$y0,$x1,$y1)}) ",
            "                } ",
            "              } ",
            "            } ",
            "          } ",
            "        } ",
            "        if($timer.ElapsedMilliseconds -lt $budgetMs){ ",
            "          $child = $walker.GetFirstChild($el); $dc = 0; ",
            "          while($null -ne $child -and $dc -lt 48 -and $q.Count -lt 400){ ",
            "            $q.Enqueue($child); $dc++; ",
            "            $child = $walker.GetNextSibling($child) ",
            "          } ",
            "        } ",
            "      }catch{} ",
            "    } ",
            "  }catch{} ",
            "}; ",
            "while($null -ne ($line=[Console]::In.ReadLine())){ ",
            "  try{ ",
            "    $p=$line -split ' '; if($p.Count -lt 6){ [Console]::Out.WriteLine('[]'); [Console]::Out.Flush(); continue }; ",
            "    $hwnd=[IntPtr]([int64]$p[0]); $lim=[int]$p[1]; $vx=[double]$p[2]; $vy=[double]$p[3]; $sw=[double]$p[4]; $sh=[double]$p[5]; ",
            "    $out = New-Object 'System.Collections.Generic.List[object]'; ",
            "    $seen = New-Object 'System.Collections.Generic.HashSet[string]'; ",
            "    $tbReserve = 24; ",
            "    $fgLim = [math]::Max(1, $lim - $tbReserve); ",
            "    Collect-UiaBfs $hwnd $fgLim 1200 $vx $vy $sw $sh $out $seen; ",
            "    $fgCount = $out.Count; ",
            "    if('ParadoxUia.Native' -as [type]){ ",
            "      $tb = [ParadoxUia.Native]::FindWindowW('Shell_TrayWnd', $null); ",
            "      if($tb -ne [IntPtr]::Zero -and $tb -ne $hwnd){ Collect-UiaBfs $tb ([math]::Min($lim, $out.Count + $tbReserve)) 800 $vx $vy $sw $sh $out $seen }; ",
            "      if($fgCount -lt 6 -and $out.Count -lt $lim){ ",
            "        $pm = [ParadoxUia.Native]::FindWindowW('Progman', $null); ",
            "        if($pm -ne [IntPtr]::Zero -and $pm -ne $hwnd){ Collect-UiaBfs $pm $lim 500 $vx $vy $sw $sh $out $seen } ",
            "      } ",
            "    }; ",
            "    $fgPrior = New-Object 'System.Collections.Generic.List[object]'; ",
            "    $restOut = New-Object 'System.Collections.Generic.List[object]'; ",
            "    foreach($it in $out){ ",
            "      $nm = $it.name; $y0 = $it.norm_rect[1]; ",
            "      $isChrome = ($y0 -ge 935) -or ($nm -match '^(Minimize|Maximize|Restore|Close|Keep on top|Start|Search|Task View|Widgets|Show Hidden Icons)\\b'); ",
            "      if($isChrome){ $restOut.Add($it) } else { $fgPrior.Add($it) } ",
            "    }; ",
            "    $sorted = New-Object 'System.Collections.Generic.List[object]'; ",
            "    $sorted.AddRange($fgPrior); $sorted.AddRange($restOut); ",
            "    $json = if($sorted.Count -eq 0){ '[]' } elseif($sorted.Count -eq 1){ '[' + ($sorted[0] | ConvertTo-Json -Compress) + ']' } else { $sorted | ConvertTo-Json -Compress }; ",
            "    [Console]::Out.WriteLine($json); [Console]::Out.Flush() ",
            "  }catch{ [Console]::Out.WriteLine('[]'); [Console]::Out.Flush() } ",
            "}"
        );
        let encoded = encode_ps_utf16le_b64(script);
        let mut child = Command::new("powershell.exe")
            .args(["-NoProfile", "-NonInteractive", "-EncodedCommand", &encoded])
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .ok()?;
        let stdin = child.stdin.take()?;
        let stdout = BufReader::new(child.stdout.take()?);
        let (tx, rx) = mpsc::channel::<Option<String>>();
        thread::spawn(move || {
            let mut reader = stdout;
            let mut buf = Vec::with_capacity(4096);
            loop {
                buf.clear();
                match reader.read_until(b'\n', &mut buf) {
                    Ok(0) | Err(_) => {
                        let _ = tx.send(None);
                        break;
                    }
                    Ok(_) => {
                        let line = String::from_utf8_lossy(&buf).into_owned();
                        if tx.send(Some(line)).is_err() {
                            break;
                        }
                    }
                }
            }
        });
        Some(Self {
            child,
            stdin,
            rx,
            warm: false,
        })
    }

    fn query(&mut self, hwnd: usize, limit: usize, vx: i32, vy: i32, sw: i32, sh: i32) -> UiaQueryOutcome {
        let req = format!("{hwnd} {limit} {vx} {vy} {sw} {sh}\n");
        if self.stdin.write_all(req.as_bytes()).is_err() || self.stdin.flush().is_err() {
            return UiaQueryOutcome::BrokenPipe;
        }
        let timeout = if self.warm {
            Duration::from_millis(3200)
        } else {
            Duration::from_millis(6000)
        };
        match self.rx.recv_timeout(timeout) {
            Ok(Some(line)) => {
                self.warm = true;
                UiaQueryOutcome::Line(line)
            }
            Ok(None) | Err(RecvTimeoutError::Disconnected) => UiaQueryOutcome::BrokenPipe,
            Err(RecvTimeoutError::Timeout) => UiaQueryOutcome::Timeout,
        }
    }
}

impl Drop for UiaWorker {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn uia_worker() -> &'static Mutex<Option<UiaWorker>> {
    static WORKER: OnceLock<Mutex<Option<UiaWorker>>> = OnceLock::new();
    WORKER.get_or_init(|| Mutex::new(None))
}

/// Smoothly glide the real Win32 cursor along a subtle quadratic Bezier arc with
/// cubic smoothstep easing at ~240+ Hz for natural motion and reliable hover hit-testing.
fn glide_mouse_abs(x: i32, y: i32) -> Result<(), PlatformError> {
    let mut start = POINT { x, y };
    if unsafe { GetCursorPos(&mut start) } != 0 {
        let dx = (x - start.x) as f64;
        let dy = (y - start.y) as f64;
        let dist = (dx * dx + dy * dy).sqrt();
        if dist > 20.0 {
            let steps = ((dist / 32.0).round() as u32).clamp(14, 32);
            // Subtle perpendicular control point for a natural arc instead of a rigid straight line.
            let sign = if (x.wrapping_add(y)) & 1 == 0 { 1.0 } else { -1.0 };
            let arc = (dist * 0.06).clamp(4.0, 26.0) * sign;
            let nx = -dy / dist;
            let ny = dx / dist;
            let cx = start.x as f64 + dx * 0.5 + nx * arc;
            let cy = start.y as f64 + dy * 0.5 + ny * arc;
            for i in 1..=steps {
                let (px, py) = if i == steps {
                    (x, y)
                } else {
                    let t = i as f64 / steps as f64;
                    let e = t * t * (3.0 - 2.0 * t);
                    let u = 1.0 - e;
                    let bx = u * u * start.x as f64 + 2.0 * u * e * cx + e * e * x as f64;
                    let by = u * u * start.y as f64 + 2.0 * u * e * cy + e * e * y as f64;
                    (bx.round() as i32, by.round() as i32)
                };
                move_mouse_abs(px, py)?;
                precise_sleep(Duration::from_millis(2));
            }
            return Ok(());
        }
    }
    move_mouse_abs(x, y)
}

/// RAII guard guaranteeing a pressed mouse button is released even on intermediate error.
struct MouseButtonGuard {
    up_flag: u32,
    active: bool,
}

impl MouseButtonGuard {
    fn press(down_flag: u32, up_flag: u32) -> Result<Self, PlatformError> {
        send_inputs(&[mouse_input(0, 0, 0, down_flag)])?;
        Ok(Self {
            up_flag,
            active: true,
        })
    }

    fn release(mut self) -> Result<(), PlatformError> {
        self.active = false;
        send_inputs(&[mouse_input(0, 0, 0, self.up_flag)])
    }
}

impl Drop for MouseButtonGuard {
    fn drop(&mut self) {
        if self.active {
            let _ = send_inputs(&[mouse_input(0, 0, 0, self.up_flag)]);
        }
    }
}

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn is_safe_url(target: &str) -> bool {
    (target.starts_with("http://") || target.starts_with("https://"))
        && !target
            .chars()
            .any(|c| c.is_control() || c.is_whitespace() || "\"'&|;^%<>`".contains(c))
}

fn is_windows_drive_path(target: &str) -> bool {
    let bytes = target.as_bytes();
    bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && (bytes[2] == b'\\' || bytes[2] == b'/')
}

fn is_safe_app_uri(target: &str) -> bool {
    let lower = target.to_ascii_lowercase();
    SAFE_APP_URIS.iter().any(|prefix| lower == *prefix)
        || (SAFE_APP_URIS.iter().any(|prefix| lower.starts_with(prefix))
            && !target
                .chars()
                .any(|c| c.is_control() || c.is_whitespace() || "\"'&|;^%<>`".contains(c)))
}

fn validate_shell_target(target: &str) -> Result<(), PlatformError> {
    if target.is_empty() || target.contains('\0') || target.chars().any(char::is_control) {
        return Err(PlatformError::InvalidArg("invalid app target".into()));
    }
    if target.starts_with("http://") || target.starts_with("https://") {
        if !is_safe_url(target) {
            return Err(PlatformError::InvalidArg("unsafe URL target".into()));
        }
        return Ok(());
    }
    if target.contains(':') && !is_windows_drive_path(target) && !is_safe_app_uri(target) {
        return Err(PlatformError::InvalidArg(format!(
            "unsupported URI scheme in target '{target}'"
        )));
    }
    Ok(())
}

fn shell_execute_open(target: &str) -> Result<(), PlatformError> {
    validate_shell_target(target)?;
    let verb = to_wide_null("open");
    let file = to_wide_null(target);
    let rc = unsafe {
        ShellExecuteW(
            ptr::null_mut(),
            verb.as_ptr(),
            file.as_ptr(),
            ptr::null(),
            ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    let code = rc as isize;
    if code <= 32 {
        return Err(PlatformError::AppLaunch(format!(
            "ShellExecuteW failed for '{target}' (code={code})"
        )));
    }
    Ok(())
}

fn scan_start_menu_dir(dir: &Path, depth: usize, out: &mut Vec<AppEntry>) {
    if depth > START_MENU_MAX_DEPTH || out.len() >= START_MENU_MAX_ENTRIES {
        return;
    }
    let Ok(read_dir) = fs::read_dir(dir) else {
        return;
    };
    for entry in read_dir.flatten() {
        if out.len() >= START_MENU_MAX_ENTRIES {
            break;
        }
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        if ft.is_symlink() {
            continue;
        }
        let path = entry.path();
        if ft.is_dir() {
            scan_start_menu_dir(&path, depth + 1, out);
        } else if ft.is_file() {
            let is_lnk = path
                .extension()
                .and_then(|e| e.to_str())
                .is_some_and(|e| e.eq_ignore_ascii_case("lnk"));
            if !is_lnk {
                continue;
            }
            let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                continue;
            };
            let trimmed_stem = stem.trim();
            if trimmed_stem.is_empty() {
                continue;
            }
            out.push(AppEntry {
                name: trimmed_stem.to_string(),
                target: path.to_string_lossy().into_owned(),
                source: "start_menu".to_string(),
            });
        }
    }
}

fn cached_windows_apps() -> Vec<AppEntry> {
    {
        let cache = START_MENU_CACHE.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((captured_at, entries)) = cache.as_ref() {
            if captured_at.elapsed() < APP_CACHE_TTL {
                return entries.clone();
            }
        }
    }

    let mut entries = Vec::with_capacity(BUILTIN_APPS.len() + 64);
    for &(name, target) in BUILTIN_APPS {
        entries.push(AppEntry {
            name: name.to_string(),
            target: target.to_string(),
            source: "builtin".to_string(),
        });
    }

    for env_key in ["ProgramData", "APPDATA"] {
        if let Some(base) = std::env::var_os(env_key) {
            let menu_dir = PathBuf::from(base)
                .join("Microsoft")
                .join("Windows")
                .join("Start Menu")
                .join("Programs");
            if menu_dir.is_dir() {
                scan_start_menu_dir(&menu_dir, 0, &mut entries);
            }
        }
    }

    let mut cache = START_MENU_CACHE.lock().unwrap_or_else(|e| e.into_inner());
    *cache = Some((Instant::now(), entries.clone()));
    entries
}

struct EnumCtx {
    fg_hwnd: HWND,
    windows: Vec<(HWND, WindowInfo)>,
}

fn process_name_for_hwnd(hwnd: HWND) -> String {
    let mut pid: u32 = 0;
    unsafe {
        GetWindowThreadProcessId(hwnd, &mut pid);
    }
    if pid == 0 {
        return String::new();
    }
    let hproc: HANDLE = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if hproc.is_null() {
        return String::new();
    }
    let mut buf = vec![0u16; 1024];
    let mut size = buf.len() as u32;
    let ok = unsafe {
        QueryFullProcessImageNameW(hproc, PROCESS_NAME_WIN32, buf.as_mut_ptr(), &mut size)
    };
    unsafe {
        CloseHandle(hproc);
    }
    if ok == 0 || size == 0 {
        return String::new();
    }
    let full = String::from_utf16_lossy(&buf[..(size as usize).min(buf.len())]);
    Path::new(&full)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default()
}

unsafe extern "system" fn enum_windows_proc(hwnd: HWND, lparam: LPARAM) -> BOOL {
    if lparam == 0 {
        return 0;
    }
    let ctx = &mut *(lparam as *mut EnumCtx);
    if IsWindowVisible(hwnd) == 0 {
        return 1;
    }
    let text_len = GetWindowTextLengthW(hwnd);
    if text_len <= 0 {
        return 1;
    }
    let cap = (text_len as usize).saturating_add(1).min(4096);
    let mut buf = vec![0u16; cap];
    let copied = GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32);
    if copied <= 0 {
        return 1;
    }
    let title = String::from_utf16_lossy(&buf[..(copied as usize).min(buf.len() - 1)])
        .trim()
        .to_string();
    if title.is_empty() {
        return 1;
    }
    let app = process_name_for_hwnd(hwnd);
    ctx.windows.push((
        hwnd,
        WindowInfo {
            id: (hwnd as usize).to_string(),
            title,
            app,
            is_foreground: hwnd == ctx.fg_hwnd,
        },
    ));
    1
}

fn enumerate_windows_with_hwnds() -> Result<Vec<(HWND, WindowInfo)>, PlatformError> {
    let fg_hwnd = unsafe { GetForegroundWindow() };
    let mut ctx = EnumCtx {
        fg_hwnd,
        windows: Vec::new(),
    };
    let lparam = (&mut ctx as *mut EnumCtx) as LPARAM;
    let ok = unsafe { EnumWindows(Some(enum_windows_proc), lparam) };
    if ok == 0 && ctx.windows.is_empty() {
        return Err(PlatformError::Input("EnumWindows failed".into()));
    }
    Ok(ctx.windows)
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

        // Plain SRCCOPY avoids DWM layered-window composition stalls caused by CAPTUREBLT on Windows 11.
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
                SRCCOPY,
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
        self.click_fast(x, y, button, double, false)
    }

    fn click_fast(
        &self,
        x: i32,
        y: i32,
        button: MouseButton,
        double: bool,
        fast: bool,
    ) -> Result<(), PlatformError> {
        let (down, up) = mouse_button_flags(button);
        let hover_settle = if fast {
            FAST_CLICK_HOVER_SETTLE
        } else {
            CLICK_HOVER_SETTLE
        };
        let down_settle = if fast {
            FAST_CLICK_DOWN_SETTLE
        } else {
            CLICK_DOWN_SETTLE
        };
        // Smoothly glide cursor so hover hit-testing and visual Skydive tracking work cleanly,
        // and auto-focus the window beneath (x, y) so Click #1 triggers the button immediately.
        glide_mouse_abs(x, y)?;
        ensure_window_focused_at(x, y);
        precise_sleep(hover_settle);
        let guard = MouseButtonGuard::press(down, up)?;
        precise_sleep(down_settle);
        guard.release()?;
        if double {
            precise_sleep(DOUBLE_CLICK_GAP);
            let guard2 = MouseButtonGuard::press(down, up)?;
            precise_sleep(down_settle);
            guard2.release()?;
        }
        Ok(())
    }

    fn move_mouse(&self, x: i32, y: i32) -> Result<(), PlatformError> {
        glide_mouse_abs(x, y)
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
        let mut events = Vec::with_capacity(TYPE_CHUNK_EVENTS);
        let mut chars = text.chars().peekable();
        while let Some(ch) = chars.next() {
            if ch == '\r' {
                if chars.peek() == Some(&'\n') {
                    chars.next();
                }
                events.push(vk_key_input(VK_RETURN, 0));
                events.push(vk_key_input(VK_RETURN, KEYEVENTF_KEYUP));
            } else if ch == '\n' {
                events.push(vk_key_input(VK_RETURN, 0));
                events.push(vk_key_input(VK_RETURN, KEYEVENTF_KEYUP));
            } else if ch == '\t' {
                events.push(vk_key_input(VK_TAB, 0));
                events.push(vk_key_input(VK_TAB, KEYEVENTF_KEYUP));
            } else {
                let mut buf = [0u16; 2];
                for &mut unit in ch.encode_utf16(&mut buf) {
                    events.push(key_input(0, unit, KEYEVENTF_UNICODE));
                    events.push(key_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP));
                }
            }
            if events.len() >= TYPE_CHUNK_EVENTS {
                send_inputs(&events)?;
                events.clear();
                precise_sleep(TYPE_CHUNK_GAP);
            }
        }
        if !events.is_empty() {
            send_inputs(&events)?;
        }
        Ok(())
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
        let is_chord = parts.len() > 1;
        for part in &parts {
            // Inside a chord, lowercase single ASCII letters so `"Ctrl+M"` stays `ctrl+m`
            // instead of `VkKeyScanW('M')` injecting a phantom `VK_SHIFT` (`Ctrl+Shift+M`).
            let owned_low;
            let eff_part = if is_chord && part.len() == 1 && part.as_bytes()[0].is_ascii_uppercase()
            {
                owned_low = part.to_ascii_lowercase();
                owned_low.as_str()
            } else {
                part
            };
            let (vk, needs_shift) = vk_for_name(eff_part)
                .ok_or_else(|| PlatformError::InvalidArg(format!("unknown key '{part}'")))?;
            if needs_shift && !vks.contains(&VK_SHIFT) {
                vks.push(VK_SHIFT);
            }
            if !vks.contains(&vk) {
                vks.push(vk);
            }
        }

        let ext_flag = |vk: VIRTUAL_KEY| -> u32 {
            if matches!(
                vk,
                VK_LEFT
                    | VK_RIGHT
                    | VK_UP
                    | VK_DOWN
                    | VK_HOME
                    | VK_END
                    | VK_PRIOR
                    | VK_NEXT
                    | VK_INSERT
                    | VK_DELETE
                    | VK_LWIN
                    | VK_APPS
                    | VK_NUMLOCK
                    | VK_DIVIDE
            ) {
                KEYEVENTF_EXTENDEDKEY
            } else {
                0
            }
        };

        if vks.len() > 1 {
            // Press modifiers first with scan codes + settle so Electron/Office/Chrome/Search register reliably.
            let mod_downs: Vec<INPUT> = vks[..vks.len() - 1]
                .iter()
                .map(|&vk| vk_key_input(vk, ext_flag(vk)))
                .collect();
            send_inputs(&mod_downs)?;
            precise_sleep(MODIFIER_SETTLE);
            let last_vk = vks[vks.len() - 1];
            send_inputs(&[
                vk_key_input(last_vk, ext_flag(last_vk)),
                vk_key_input(last_vk, ext_flag(last_vk) | KEYEVENTF_KEYUP),
            ])?;
            precise_sleep(MODIFIER_SETTLE);
            let mod_ups: Vec<INPUT> = vks[..vks.len() - 1]
                .iter()
                .rev()
                .map(|&vk| vk_key_input(vk, ext_flag(vk) | KEYEVENTF_KEYUP))
                .collect();
            send_inputs(&mod_ups)
        } else {
            let vk = vks[0];
            send_inputs(&[
                vk_key_input(vk, ext_flag(vk)),
                vk_key_input(vk, ext_flag(vk) | KEYEVENTF_KEYUP),
            ])
        }
    }

    fn open_app(&self, target: &str) -> Result<String, PlatformError> {
        let mut trimmed = target.trim();
        // Strip accidental "App " prefix copied from LLM examples (e.g. "open App Settings").
        if let Some(rest) = trimmed.strip_prefix("App ").or_else(|| trimmed.strip_prefix("app ")) {
            let rest = rest.trim();
            if !rest.is_empty() {
                trimmed = rest;
            }
        }
        let low = trimmed.to_ascii_lowercase();
        let aliased: &str = match low.as_str() {
            "settings" | "setting" | "windows settings" | "system settings" => "ms-settings:",
            "ms paint" | "microsoft paint" | "paint" => "mspaint",
            "ms edge" | "microsoft edge" => "msedge",
            "vs code" | "visual studio code" | "vscode" => "Visual Studio Code",
            "ppt" | "pptx" | "power point" | "ms powerpoint" | "microsoft powerpoint" => {
                "PowerPoint"
            }
            "doc" | "docx" | "ms word" | "microsoft word" => "Word",
            "xls" | "xlsx" | "ms excel" | "microsoft excel" => "Excel",
            "resolve" | "the resolve" | "davinci" | "davinci resolve" => "DaVinci Resolve",
            "antigravity" | "anti-gravity" => "Antigravity",
            "notepad++" => "Notepad++",
            "solitaire" => "Solitaire",
            "linkedin" => "LinkedIn",
            "file explorer" | "explorer" => "explorer.exe",
            "task manager" => "taskmgr.exe",
            _ => trimmed,
        };
        let trimmed = aliased;
        validate_shell_target(trimmed)?;
        match shell_execute_open(trimmed) {
            Ok(()) => Ok(format!("launched {trimmed} via ShellExecuteW")),
            Err(direct_err) => {
                // Only fall back to Start Menu / built-in aliases for non-URL targets.
                if trimmed.contains(':') {
                    return Err(direct_err);
                }
                let candidates = self.list_apps(trimmed)?;
                if let Some(best) = candidates
                    .into_iter()
                    .find(|e| !e.target.eq_ignore_ascii_case(trimmed))
                {
                    shell_execute_open(&best.target)?;
                    return Ok(format!(
                        "launched '{}' ({}) via ShellExecuteW",
                        best.name, best.target
                    ));
                }
                // Fallback for Microsoft Store / UWP apps (e.g. Apple Music, Solitaire, Spotify)
                // that do not place .lnk shortcuts in Start Menu\Programs.
                let safe_q: String = trimmed
                    .chars()
                    .filter(|c| c.is_ascii_alphanumeric() || matches!(c, ' ' | '-' | '_' | '&'))
                    .collect();
                let safe_q = safe_q.trim();
                if safe_q.len() >= 2 && safe_q.len() <= 48 {
                    let ps = format!(
                        "$q = '{safe_q}'; $a = Get-StartApps | Where-Object {{ $_.Name -like \"*$q*\" }} | Select-Object -First 1; if ($a) {{ Start-Process ('shell:AppsFolder\\' + $a.AppID); Write-Output $a.Name }}"
                    );
                    if let Ok(out) = run_shell_command(&ps, 12_000) {
                        let launched_name = out.stdout.trim();
                        if out.exit_code == 0 && !launched_name.is_empty() {
                            return Ok(format!("launched '{launched_name}' via shell:AppsFolder"));
                        }
                    }
                }
                Err(direct_err)
            }
        }
    }

    fn run_command(&self, cmd: &str, timeout_ms: u64) -> Result<CommandOutput, PlatformError> {
        run_shell_command(cmd, timeout_ms)
    }

    fn terminal_exec(
        &self,
        session_id: Option<&str>,
        cmd: &str,
        cwd: Option<&str>,
        shell: Option<&str>,
        timeout_ms: u64,
    ) -> Result<TerminalExecOutput, PlatformError> {
        TerminalManager::global().exec(
            session_id,
            cmd,
            cwd,
            shell,
            timeout_ms,
            self.allowed_roots.as_deref(),
        )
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

    fn drag_mouse(
        &self,
        x1: i32,
        y1: i32,
        x2: i32,
        y2: i32,
        button: MouseButton,
        steps: u32,
    ) -> Result<(), PlatformError> {
        let clamped_steps = steps.clamp(1, 200);
        let (down, up) = mouse_button_flags(button);
        glide_mouse_abs(x1, y1)?;
        precise_sleep(DRAG_PRE_SETTLE);
        let guard = MouseButtonGuard::press(down, up)?;
        precise_sleep(DRAG_DOWN_SETTLE);
        for (px, py) in interpolate_segment(x1, y1, x2, y2, clamped_steps) {
            move_mouse_abs(px, py)?;
            precise_sleep(DRAG_STEP_DELAY);
        }
        precise_sleep(DRAG_UP_SETTLE);
        guard.release()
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
        let clamped_steps = steps_per_segment.clamp(1, 200);
        let (down, up) = mouse_button_flags(button);
        glide_mouse_abs(points[0][0], points[0][1])?;
        precise_sleep(DRAG_PRE_SETTLE);
        let guard = MouseButtonGuard::press(down, up)?;
        precise_sleep(DRAG_DOWN_SETTLE);
        for seg in points.windows(2) {
            for (px, py) in
                interpolate_segment(seg[0][0], seg[0][1], seg[1][0], seg[1][1], clamped_steps)
            {
                move_mouse_abs(px, py)?;
                precise_sleep(DRAG_STEP_DELAY);
            }
        }
        precise_sleep(DRAG_UP_SETTLE);
        guard.release()
    }

    fn list_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        Ok(enumerate_windows_with_hwnds()?
            .into_iter()
            .map(|(_, info)| info)
            .collect())
    }

    fn focus_window(&self, query: &str) -> Result<WindowInfo, PlatformError> {
        let trimmed = query.trim();
        if trimmed.is_empty() || trimmed.contains('\0') {
            return Err(PlatformError::InvalidArg("invalid window query".into()));
        }
        let q = trimmed.to_ascii_lowercase();
        let mut best: Option<(u8, String, HWND, WindowInfo)> = None;
        for (hwnd, info) in enumerate_windows_with_hwnds()? {
            let title_score = match_text_score(&info.title, &q);
            let app_score = match_text_score(&info.app, &q).map(|s| s.saturating_add(1));
            let score = match (title_score, app_score) {
                (Some(a), Some(b)) => Some(a.min(b)),
                (Some(a), None) => Some(a),
                (None, Some(b)) => Some(b),
                (None, None) => None,
            };
            if let Some(score) = score {
                let title_lower = info.title.to_ascii_lowercase();
                let replace = match best.as_ref() {
                    None => true,
                    Some((bs, bt, _, _)) => (score, &title_lower) < (*bs, bt),
                };
                if replace {
                    best = Some((score, title_lower, hwnd, info));
                }
            }
        }

        let Some((_, _, hwnd, mut info)) = best else {
            return Err(PlatformError::InvalidArg(format!(
                "no visible window matching '{trimmed}'"
            )));
        };

        unsafe {
            if IsIconic(hwnd) != 0 {
                ShowWindow(hwnd, SW_RESTORE);
            }
            let cur_tid = GetCurrentThreadId();
            let fg_hwnd = GetForegroundWindow();
            let fg_tid = if !fg_hwnd.is_null() {
                GetWindowThreadProcessId(fg_hwnd, ptr::null_mut())
            } else {
                0
            };
            let attached =
                fg_tid != 0 && fg_tid != cur_tid && AttachThreadInput(cur_tid, fg_tid, 1) != 0;
            BringWindowToTop(hwnd);
            let mut focused = SetForegroundWindow(hwnd);
            if focused == 0 {
                // Retry once after an empty Alt press/release (Win32 foreground-lock idiom).
                let alt_unlock = [key_input(VK_MENU, 0, 0), key_input(VK_MENU, 0, KEYEVENTF_KEYUP)];
                let _ = SendInput(
                    alt_unlock.len() as u32,
                    alt_unlock.as_ptr(),
                    size_of::<INPUT>() as i32,
                );
                BringWindowToTop(hwnd);
                focused = SetForegroundWindow(hwnd);
            }
            if attached {
                AttachThreadInput(cur_tid, fg_tid, 0);
            }
            if focused == 0 && GetForegroundWindow() != hwnd {
                return Err(PlatformError::Input(format!(
                    "SetForegroundWindow failed for '{}'",
                    info.title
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
        Ok(filter_and_sort_apps(cached_windows_apps(), query))
    }

    fn inspect_ui(&self, max_elements: usize) -> Result<Vec<UiElementInfo>, PlatformError> {
        let hwnd = unsafe { GetForegroundWindow() } as usize;
        if hwnd == 0 {
            return Ok(Vec::new());
        }
        let (vx, vy, vw, vh) = virtual_screen_rect();
        let sw = vw.max(1);
        let sh = vh.max(1);
        let limit = max_elements.clamp(1, 80);

        let mut guard = uia_worker().lock().unwrap_or_else(|e| e.into_inner());
        let mut raw_opt: Option<String> = None;
        for attempt in 0..2 {
            if guard.is_none() {
                *guard = UiaWorker::spawn();
            }
            if let Some(worker) = guard.as_mut() {
                match worker.query(hwnd, limit, vx, vy, sw, sh) {
                    UiaQueryOutcome::Line(line) => {
                        raw_opt = Some(line);
                        break;
                    }
                    UiaQueryOutcome::Timeout => {
                        tracing::warn!(hwnd, "UiaWorker timed out; killing hung PowerShell worker");
                        *guard = None;
                        break;
                    }
                    UiaQueryOutcome::BrokenPipe => {
                        *guard = None;
                    }
                }
            } else {
                break;
            }
            if attempt == 1 {
                break;
            }
        }
        let Some(raw_line) = raw_opt else {
            return Ok(Vec::new());
        };
        let raw = raw_line.trim();
        if raw.is_empty() || raw == "null" {
            return Ok(Vec::new());
        }
        if raw.starts_with('[') {
            Ok(serde_json::from_str::<Vec<UiElementInfo>>(raw).unwrap_or_default())
        } else if raw.starts_with('{') {
            Ok(serde_json::from_str::<UiElementInfo>(raw).into_iter().collect())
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
        let elements = self.inspect_ui(80)?;
        let q_low = query.to_ascii_lowercase();
        let best = elements
            .into_iter()
            .filter_map(|el| match_text_score(&el.name, &q_low).map(|score| (score, el)))
            .min_by_key(|(score, _)| *score)
            .map(|(_, el)| el)
            .ok_or_else(|| {
                PlatformError::InvalidArg(format!("no foreground UI control matching '{query}'"))
            })?;
        let (vx, vy, vw, vh) = virtual_screen_rect();
        let cx_norm = (best.norm_rect[0] + best.norm_rect[2]) / 2;
        let cy_norm = (best.norm_rect[1] + best.norm_rect[3]) / 2;
        let px = vx + ((cx_norm as i64 * vw.max(1) as i64) / 1000) as i32;
        let py = vy + ((cy_norm as i64 * vh.max(1) as i64) / 1000) as i32;
        self.click_fast(px, py, button, double, true)?;
        Ok(best)
    }
}
