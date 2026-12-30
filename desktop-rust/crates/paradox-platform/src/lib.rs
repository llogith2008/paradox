//! Cross-platform OS control, tile-delta screen capture, and safe local execution.

pub mod command;
pub mod delta;
pub mod dispatch;
pub mod fs_safe;
pub mod mock;

#[cfg(target_os = "linux")]
pub mod linux;
#[cfg(target_os = "windows")]
pub mod windows;

pub use delta::{
    compute_dhash_rgb, encode_jpeg_rgb, hamming_distance, DeltaResult, DeltaStats, TileDeltaTracker,
};
pub use dispatch::dispatch_action;
pub use fs_safe::{default_allowed_roots, is_sensitive_path, validate_safe_path};
pub use mock::{MockPlatform, RecordedAction};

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
