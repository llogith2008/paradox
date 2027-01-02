//! Cross-platform OS control, tile-delta screen capture, and safe local execution.

pub mod audio;
pub mod command;
pub mod delta;
pub mod dispatch;
pub mod fs_safe;
pub mod mock;
pub mod terminal;

#[cfg(target_os = "linux")]
pub mod linux;
#[cfg(target_os = "windows")]
pub mod windows;

pub use audio::{
    compute_rms_dbfs, decode_wav_pcm16, encode_wav_pcm16, has_speech, trim_silence_pcm16,
    AudioPlayer, AudioRecorder, VadTracker, DEFAULT_VAD_MIN_SPEECH_MS, DEFAULT_VAD_SPEECH_DBFS,
    DEFAULT_VAD_TRAILING_SILENCE_MS, DEFAULT_VAD_TRIM_DBFS, SAMPLE_RATE,
};

pub use delta::{
    compute_action_diff_rgb, compute_dhash_rgb, encode_jpeg_rgb, hamming_distance,
    prepare_vlm_frame_rgb, prepare_vlm_frame_with_diff_rgb, ActionDiffReport, DeltaResult,
    DeltaStats, TileDeltaTracker,
};
pub use dispatch::dispatch_action;
pub use fs_safe::{default_allowed_roots, is_sensitive_path, validate_safe_path};
pub use mock::{MockPlatform, RecordedAction};
pub use terminal::{TerminalExecOutput, TerminalManager, TerminalSessionInfo};

#[cfg(target_os = "linux")]
pub use linux::LinuxPlatform;
#[cfg(target_os = "windows")]
pub use windows::WindowsPlatform;

use serde::{Deserialize, Serialize};
use thiserror::Error;

/// Mouse button identifiers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum MouseButton {
    Left,
    Right,
    Middle,
}

/// Scroll direction identifiers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ScrollDir {
    Up,
    Down,
    Left,
    Right,
}

/// Host platform metadata and active display capabilities.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlatformInfo {
    pub os: String,
    pub arch: String,
    pub screen_width: u32,
    pub screen_height: u32,
    pub display_backend: String,
    pub capabilities: Vec<String>,
}

/// Captured screen frame holding both JPEG-encoded bytes and raw RGB pixels.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CapturedFrame {
    pub width: u32,
    pub height: u32,
    pub jpeg_bytes: Vec<u8>,
    pub raw_rgb: Vec<u8>,
    pub source: String,
}

/// Output returned by shell command execution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CommandOutput {
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
}

/// Directory listing entry.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DirEntryInfo {
    pub name: String,
    pub is_dir: bool,
    pub size_bytes: u64,
}

/// Visible top-level window metadata.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WindowInfo {
    pub id: String,
    pub title: String,
    pub app: String,
    pub is_foreground: bool,
}

/// Launchable application entry discovered from menus or built-in aliases.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AppEntry {
    pub name: String,
    pub target: String,
    pub source: String,
}

/// Interactive UI element discovered via OS accessibility / UI Automation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiElementInfo {
    pub name: String,
    pub control_type: String,
    /// Normalized 0..1000 bounding box `[x0, y0, x1, y1]`.
    pub norm_rect: [i32; 4],
}

/// Unified error type for platform backends, validation, and RPC dispatch.
#[derive(Debug, Error)]
pub enum PlatformError {
    #[error("unsupported operation: {0}")]
    Unsupported(String),

    #[error("wayland portal required: {0}")]
    WaylandPortalRequired(String),

    #[error("screen capture failed: {0}")]
    Capture(String),

    #[error("input injection failed: {0}")]
    Input(String),

    #[error("clipboard operation failed: {0}")]
    Clipboard(String),

    #[error("app launch failed: {0}")]
    AppLaunch(String),

    #[error("command execution failed: {0}")]
    Command(String),

    #[error("audio operation failed: {0}")]
    Audio(String),

    #[error("invalid path: {0}")]
    InvalidPath(String),

    #[error("sensitive path blocked: {0}")]
    SensitivePathBlocked(String),

    #[error("invalid argument: {0}")]
    InvalidArg(String),

    #[error("unknown action: {0}")]
    UnknownAction(String),

    #[error("io error: {0}")]
    Io(#[from] std::io::Error),

    #[error("image error: {0}")]
    Image(String),

    #[error("serialization error: {0}")]
    Serialization(#[from] serde_json::Error),
}

/// Cross-platform OS control abstraction implemented by Linux, Windows, and Mock backends.
pub trait PlatformBackend: Send + Sync {
    fn info(&self) -> PlatformInfo;
    fn capture_screen(&self) -> Result<CapturedFrame, PlatformError>;
    fn click(&self, x: i32, y: i32, button: MouseButton, double: bool) -> Result<(), PlatformError>;
    fn move_mouse(&self, x: i32, y: i32) -> Result<(), PlatformError>;
    fn scroll(&self, dir: ScrollDir, amount: i32) -> Result<(), PlatformError>;
    fn type_text(&self, text: &str) -> Result<(), PlatformError>;
    fn press_key(&self, chord: &str) -> Result<(), PlatformError>;
    fn open_app(&self, target: &str) -> Result<String, PlatformError>;
    fn run_command(&self, cmd: &str, timeout_ms: u64) -> Result<CommandOutput, PlatformError>;
    fn read_file(&self, path: &str, max_bytes: usize) -> Result<String, PlatformError>;
    fn write_file(&self, path: &str, content: &str) -> Result<(), PlatformError>;
    fn list_dir(&self, path: &str) -> Result<Vec<DirEntryInfo>, PlatformError>;
    fn clipboard_get(&self) -> Result<String, PlatformError>;
    fn clipboard_set(&self, text: &str) -> Result<(), PlatformError>;

    fn drag_mouse(
        &self,
        _x1: i32,
        _y1: i32,
        _x2: i32,
        _y2: i32,
        _button: MouseButton,
        _steps: u32,
    ) -> Result<(), PlatformError> {
        Err(PlatformError::Unsupported(
            "drag_mouse is not supported on this backend".into(),
        ))
    }

    fn draw_path(
        &self,
        _points: &[[i32; 2]],
        _button: MouseButton,
        _steps_per_segment: u32,
    ) -> Result<(), PlatformError> {
        Err(PlatformError::Unsupported(
            "draw_path is not supported on this backend".into(),
        ))
    }

    fn list_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        Err(PlatformError::Unsupported(
            "list_windows is not supported on this backend".into(),
        ))
    }

    fn focus_window(&self, _query: &str) -> Result<WindowInfo, PlatformError> {
        Err(PlatformError::Unsupported(
            "focus_window is not supported on this backend".into(),
        ))
    }

    fn list_apps(&self, _query: &str) -> Result<Vec<AppEntry>, PlatformError> {
        Err(PlatformError::Unsupported(
            "list_apps is not supported on this backend".into(),
        ))
    }

    /// Inspect interactive UI controls of the foreground window (Windows UIA / AT-SPI).
    fn inspect_ui(&self, _max_elements: usize) -> Result<Vec<UiElementInfo>, PlatformError> {
        Ok(Vec::new())
    }

    /// Resolve a UI control by name in the foreground window via OS UIA, glide to its center, and click.
    fn click_ui(
        &self,
        _name: &str,
        _button: MouseButton,
        _double: bool,
    ) -> Result<UiElementInfo, PlatformError> {
        Err(PlatformError::Unsupported(
            "click_ui is not supported on this backend".into(),
        ))
    }

    /// Low-latency click (skips redundant hover/down settle sleeps when `fast=true`).
    fn click_fast(
        &self,
        x: i32,
        y: i32,
        button: MouseButton,
        double: bool,
        _fast: bool,
    ) -> Result<(), PlatformError> {
        self.click(x, y, button, double)
    }

    /// Type text with optional clipboard-paste fast path for long/multi-line input.
    fn type_text_opts(&self, text: &str, paste_fast: bool) -> Result<(), PlatformError> {
        if paste_fast && text.len() >= 32 {
            let prev = self.clipboard_get().ok();
            if self.clipboard_set(text).is_ok() {
                let pasted = self.press_key("ctrl+v");
                if let Some(old) = prev {
                    std::thread::sleep(std::time::Duration::from_millis(25));
                    let _ = self.clipboard_set(&old);
                }
                if pasted.is_ok() {
                    return Ok(());
                }
            }
        }
        self.type_text(text)
    }

    /// Execute a command inside a persistent working-directory-aware terminal session.
    fn terminal_exec(
        &self,
        session_id: Option<&str>,
        cmd: &str,
        cwd: Option<&str>,
        shell: Option<&str>,
        timeout_ms: u64,
    ) -> Result<TerminalExecOutput, PlatformError> {
        TerminalManager::global().exec(session_id, cmd, cwd, shell, timeout_ms, None)
    }

    fn terminal_list(&self) -> Result<Vec<TerminalSessionInfo>, PlatformError> {
        Ok(TerminalManager::global().list())
    }

    fn terminal_close(&self, session_id: Option<&str>) -> Result<bool, PlatformError> {
        TerminalManager::global().close(session_id)
    }
}

/// Case-insensitive ranking: `0` = exact, `1` = prefix, `2` = contains.
pub(crate) fn match_text_score(candidate: &str, query_lower: &str) -> Option<u8> {
    let cand_lower = candidate.to_ascii_lowercase();
    if cand_lower == query_lower {
        Some(0)
    } else if cand_lower.starts_with(query_lower) {
        Some(1)
    } else if cand_lower.contains(query_lower) {
        Some(2)
    } else {
        None
    }
}

/// Filter, rank (exact -> prefix -> contains), and deduplicate application entries.
pub(crate) fn filter_and_sort_apps(entries: Vec<AppEntry>, query: &str) -> Vec<AppEntry> {
    let q = query.trim().to_ascii_lowercase();
    let mut seen = std::collections::HashSet::new();
    let mut scored: Vec<(u8, String, AppEntry)> = Vec::new();

    for entry in entries {
        let dedup_key = (
            entry.name.to_ascii_lowercase(),
            entry.target.to_ascii_lowercase(),
        );
        if !seen.insert(dedup_key) {
            continue;
        }
        let name_lower = entry.name.to_ascii_lowercase();
        if q.is_empty() {
            scored.push((0, name_lower, entry));
            continue;
        }
        let target_stem = std::path::Path::new(&entry.target)
            .file_stem()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| entry.target.clone());
        let name_score = match_text_score(&entry.name, &q);
        let stem_score = match_text_score(&target_stem, &q);
        let target_score = match_text_score(&entry.target, &q).map(|s| s.max(2));
        if let Some(best) = [name_score, stem_score, target_score]
            .into_iter()
            .flatten()
            .min()
        {
            scored.push((best, name_lower, entry));
        }
    }

    scored.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    scored.into_iter().map(|(_, _, entry)| entry).collect()
}

/// Linearly interpolate `(x1, y1) -> (x2, y2)` into `steps` destination points (excluding start).
pub(crate) fn interpolate_segment(x1: i32, y1: i32, x2: i32, y2: i32, steps: u32) -> Vec<(i32, i32)> {
    let n = steps.clamp(1, 200);
    let mut out = Vec::with_capacity(n as usize);
    for i in 1..=n {
        let t = (i as f64) / (n as f64);
        let x = (x1 as f64 + (x2 - x1) as f64 * t).round() as i32;
        let y = (y1 as f64 + (y2 - y1) as f64 * t).round() as i32;
        out.push((x, y));
    }
    out
}

/// Construct the native backend for the current operating system.
pub fn native_platform() -> Box<dyn PlatformBackend> {
    #[cfg(target_os = "linux")]
    {
        Box::new(linux::LinuxPlatform::new())
    }
    #[cfg(target_os = "windows")]
    {
        Box::new(windows::WindowsPlatform::new())
    }
    #[cfg(not(any(target_os = "linux", target_os = "windows")))]
    {
        Box::new(mock::MockPlatform::new(1280, 720))
    }
}
