//! Deterministic in-memory [`PlatformBackend`] for unit, integration, and Wine tests.

use std::collections::BTreeMap;
use std::sync::Mutex;

use serde::{Deserialize, Serialize};

use crate::delta::encode_jpeg_rgb;
use crate::fs_safe::validate_virtual_path;
use crate::{
    filter_and_sort_apps, match_text_score, AppEntry, CapturedFrame, CommandOutput, DirEntryInfo,
    MouseButton, PlatformBackend, PlatformError, PlatformInfo, ScrollDir, WindowInfo,
};

/// Recorded invocation performed on [`MockPlatform`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum RecordedAction {
    CaptureScreen,
    Click {
        x: i32,
        y: i32,
        button: MouseButton,
        double: bool,
    },
    MoveMouse {
        x: i32,
        y: i32,
    },
    Scroll {
        dir: ScrollDir,
        amount: i32,
    },
    TypeText {
        text: String,
    },
    PressKey {
        chord: String,
    },
    OpenApp {
        target: String,
    },
    RunCommand {
        cmd: String,
        timeout_ms: u64,
    },
    ReadFile {
        path: String,
        max_bytes: usize,
    },
    WriteFile {
        path: String,
        bytes: usize,
    },
    ListDir {
        path: String,
    },
    ClipboardGet,
    ClipboardSet {
        text: String,
    },
    DragMouse {
        x1: i32,
        y1: i32,
        x2: i32,
        y2: i32,
        button: MouseButton,
        steps: u32,
    },
    DrawPath {
        points: Vec<[i32; 2]>,
        button: MouseButton,
        steps_per_segment: u32,
    },
    ListWindows,
    FocusWindow {
        query: String,
    },
    ListApps {
        query: String,
    },
}

struct MockState {
    width: u32,
    height: u32,
    rgb_frame: Vec<u8>,
    clipboard: String,
    files: BTreeMap<String, String>,
    windows: Vec<WindowInfo>,
    apps: Vec<AppEntry>,
    command_output: CommandOutput,
    recorded: Vec<RecordedAction>,
}

/// Thread-safe deterministic mock backend requiring no display server or GPU.
pub struct MockPlatform {
    state: Mutex<MockState>,
}

impl MockPlatform {
    pub fn new(width: u32, height: u32) -> Self {
        let w = width.max(1);
        let h = height.max(1);
        let rgb_frame = synthetic_rgb(w, h, 0);
        Self {
            state: Mutex::new(MockState {
                width: w,
                height: h,
                rgb_frame,
                clipboard: String::new(),
                files: BTreeMap::new(),
                windows: Vec::new(),
                apps: Vec::new(),
                command_output: CommandOutput {
                    exit_code: 0,
                    stdout: "mock-ok".into(),
                    stderr: String::new(),
                    timed_out: false,
                },
                recorded: Vec::new(),
            }),
        }
    }

    /// Configure the window list returned by `list_windows` and searched by `focus_window`.
    pub fn set_windows(&self, windows: Vec<WindowInfo>) {
        self.lock_state().windows = windows;
    }

    /// Configure the app entries returned and filtered by `list_apps`.
    pub fn set_apps(&self, apps: Vec<AppEntry>) {
        self.lock_state().apps = apps;
    }

    /// Replace the synthetic RGB frame returned by `capture_screen`.
    pub fn set_frame_rgb(
        &self,
        width: u32,
        height: u32,
        rgb: Vec<u8>,
    ) -> Result<(), PlatformError> {
        let expected = (width as usize)
            .checked_mul(height as usize)
            .and_then(|px| px.checked_mul(3))
            .ok_or_else(|| PlatformError::InvalidArg("frame dimensions overflow".into()))?;
        if rgb.len() < expected {
            return Err(PlatformError::InvalidArg(format!(
                "rgb buffer too small: got {}, need {expected}",
                rgb.len()
            )));
        }
        let mut st = self.lock_state();
        st.width = width;
        st.height = height;
        st.rgb_frame = rgb[..expected].to_vec();
        Ok(())
    }

    /// Configure the command output returned by `run_command`.
    pub fn set_command_output(&self, output: CommandOutput) {
        self.lock_state().command_output = output;
    }

    /// Seed an in-memory file.
    pub fn seed_file(&self, path: impl Into<String>, content: impl Into<String>) {
        let norm = normalize_virtual_key(&path.into());
        self.lock_state().files.insert(norm, content.into());
    }

    /// Return a snapshot of all actions recorded so far.
    pub fn recorded_actions(&self) -> Vec<RecordedAction> {
        self.lock_state().recorded.clone()
    }

    /// Clear the recorded action history.
    pub fn clear_recorded(&self) {
        self.lock_state().recorded.clear();
    }

    fn lock_state(&self) -> std::sync::MutexGuard<'_, MockState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }
}

fn synthetic_rgb(width: u32, height: u32, seed: u8) -> Vec<u8> {
    let mut out = Vec::with_capacity((width * height * 3) as usize);
    for y in 0..height {
        for x in 0..width {
            let r = ((x.wrapping_add(seed as u32)) % 256) as u8;
            let g = ((y.wrapping_add(seed as u32)) % 256) as u8;
            let b = ((x ^ y) % 256) as u8;
            out.extend_from_slice(&[r, g, b]);
        }
    }
    out
}

fn normalize_virtual_key(path: &str) -> String {
    let trimmed = path.replace('\\', "/");
    if trimmed.len() > 1 {
        trimmed.trim_end_matches('/').to_string()
    } else {
        trimmed
    }
}

impl PlatformBackend for MockPlatform {
    fn info(&self) -> PlatformInfo {
        let st = self.lock_state();
        PlatformInfo {
            os: std::env::consts::OS.to_string(),
            arch: std::env::consts::ARCH.to_string(),
            screen_width: st.width,
            screen_height: st.height,
            display_backend: "mock".to_string(),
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
        let (width, height, raw_rgb) = {
            let mut st = self.lock_state();
            st.recorded.push(RecordedAction::CaptureScreen);
            (st.width, st.height, st.rgb_frame.clone())
        };
        let jpeg_bytes = encode_jpeg_rgb(width, height, &raw_rgb, 80)?;
        Ok(CapturedFrame {
            width,
            height,
            jpeg_bytes,
            raw_rgb,
            source: "mock".to_string(),
        })
    }

    fn click(&self, x: i32, y: i32, button: MouseButton, double: bool) -> Result<(), PlatformError> {
        self.lock_state().recorded.push(RecordedAction::Click {
            x,
            y,
            button,
            double,
        });
        Ok(())
    }

    fn move_mouse(&self, x: i32, y: i32) -> Result<(), PlatformError> {
        self.lock_state()
            .recorded
            .push(RecordedAction::MoveMouse { x, y });
        Ok(())
    }

    fn scroll(&self, dir: ScrollDir, amount: i32) -> Result<(), PlatformError> {
        self.lock_state()
            .recorded
            .push(RecordedAction::Scroll { dir, amount });
        Ok(())
    }

    fn type_text(&self, text: &str) -> Result<(), PlatformError> {
        self.lock_state().recorded.push(RecordedAction::TypeText {
            text: text.to_string(),
        });
        Ok(())
    }

    fn press_key(&self, chord: &str) -> Result<(), PlatformError> {
        self.lock_state().recorded.push(RecordedAction::PressKey {
            chord: chord.to_string(),
        });
        Ok(())
    }

    fn open_app(&self, target: &str) -> Result<String, PlatformError> {
        self.lock_state().recorded.push(RecordedAction::OpenApp {
            target: target.to_string(),
        });
        Ok(format!("mock launched {target}"))
    }

    fn run_command(&self, cmd: &str, timeout_ms: u64) -> Result<CommandOutput, PlatformError> {
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::RunCommand {
            cmd: cmd.to_string(),
            timeout_ms,
        });
        Ok(st.command_output.clone())
    }

    fn read_file(&self, path: &str, max_bytes: usize) -> Result<String, PlatformError> {
        validate_virtual_path(path)?;
        let key = normalize_virtual_key(path);
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::ReadFile {
            path: key.clone(),
            max_bytes,
        });
        let content = st
            .files
            .get(&key)
            .ok_or_else(|| PlatformError::InvalidPath(format!("mock file not found: {path}")))?;
        let limit = if max_bytes == 0 {
            content.len()
        } else {
            max_bytes.min(content.len())
        };
        Ok(String::from_utf8_lossy(&content.as_bytes()[..limit]).into_owned())
    }

    fn write_file(&self, path: &str, content: &str) -> Result<(), PlatformError> {
        validate_virtual_path(path)?;
        let key = normalize_virtual_key(path);
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::WriteFile {
            path: key.clone(),
            bytes: content.len(),
        });
        st.files.insert(key, content.to_string());
        Ok(())
    }

    fn list_dir(&self, path: &str) -> Result<Vec<DirEntryInfo>, PlatformError> {
        validate_virtual_path(path)?;
        let dir_key = normalize_virtual_key(path);
        let prefix = if dir_key == "/" {
            "/".to_string()
        } else {
            format!("{dir_key}/")
        };

        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::ListDir {
            path: dir_key.clone(),
        });

        let mut entries_map: BTreeMap<String, DirEntryInfo> = BTreeMap::new();
        for (k, v) in &st.files {
            if let Some(rest) = k.strip_prefix(&prefix) {
                if rest.is_empty() {
                    continue;
                }
                if let Some((subdir, _)) = rest.split_once('/') {
                    entries_map
                        .entry(subdir.to_string())
                        .or_insert(DirEntryInfo {
                            name: subdir.to_string(),
                            is_dir: true,
                            size_bytes: 0,
                        });
                } else {
                    entries_map.insert(
                        rest.to_string(),
                        DirEntryInfo {
                            name: rest.to_string(),
                            is_dir: false,
                            size_bytes: v.len() as u64,
                        },
                    );
                }
            }
        }
        Ok(entries_map.into_values().collect())
    }

    fn clipboard_get(&self) -> Result<String, PlatformError> {
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::ClipboardGet);
        Ok(st.clipboard.clone())
    }

    fn clipboard_set(&self, text: &str) -> Result<(), PlatformError> {
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::ClipboardSet {
            text: text.to_string(),
        });
        st.clipboard = text.to_string();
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
        self.lock_state().recorded.push(RecordedAction::DragMouse {
            x1,
            y1,
            x2,
            y2,
            button,
            steps: steps.clamp(1, 200),
        });
        Ok(())
    }

    fn draw_path(
        &self,
        points: &[[i32; 2]],
        button: MouseButton,
        steps_per_segment: u32,
    ) -> Result<(), PlatformError> {
        if points.len() < 2 || points.len() > 500 {
            return Err(PlatformError::InvalidArg(format!(
                "draw_path requires 2..=500 points, got {}",
                points.len()
            )));
        }
        self.lock_state().recorded.push(RecordedAction::DrawPath {
            points: points.to_vec(),
            button,
            steps_per_segment: steps_per_segment.clamp(1, 200),
        });
        Ok(())
    }

    fn list_windows(&self) -> Result<Vec<WindowInfo>, PlatformError> {
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::ListWindows);
        Ok(st.windows.clone())
    }

    fn focus_window(&self, query: &str) -> Result<WindowInfo, PlatformError> {
        let trimmed = query.trim();
        if trimmed.is_empty() || trimmed.contains('\0') {
            return Err(PlatformError::InvalidArg("invalid window query".into()));
        }
        let q = trimmed.to_ascii_lowercase();
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::FocusWindow {
            query: trimmed.to_string(),
        });
        let mut best: Option<(u8, String, usize)> = None;
        for (idx, win) in st.windows.iter().enumerate() {
            if let Some(score) = match_text_score(&win.title, &q) {
                let lower = win.title.to_ascii_lowercase();
                let replace = match best.as_ref() {
                    None => true,
                    Some((bs, bt, _)) => (score, &lower) < (*bs, bt),
                };
                if replace {
                    best = Some((score, lower, idx));
                }
            }
        }
        let Some((_, _, target_idx)) = best else {
            return Err(PlatformError::InvalidArg(format!(
                "no visible window matching '{trimmed}'"
            )));
        };
        for (idx, win) in st.windows.iter_mut().enumerate() {
            win.is_foreground = idx == target_idx;
        }
        Ok(st.windows[target_idx].clone())
    }

    fn list_apps(&self, query: &str) -> Result<Vec<AppEntry>, PlatformError> {
        let mut st = self.lock_state();
        st.recorded.push(RecordedAction::ListApps {
            query: query.to_string(),
        });
        Ok(filter_and_sort_apps(st.apps.clone(), query))
    }
}
