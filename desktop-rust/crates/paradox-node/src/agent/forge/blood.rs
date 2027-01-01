//! Blood (`anomalyco/blood`) language adapter: static `needs { ... }` capability audit & toolchain detection.

use std::path::Path;
use std::process::Command;

use paradox_platform::command::run_command_with_timeout;
use serde::{Deserialize, Serialize};

use crate::error::NodeError;

/// Explicit capability required by a forged tool (mirroring Blood's `needs { ... }` system).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolCapability {
    FsRead,
    FsWrite,
    Net,
    Clock,
    Process,
    Env,
}

impl ToolCapability {
    pub fn from_blood_name(name: &str) -> Option<Self> {
        match name.trim() {
            "FsRead" | "Fs" | "Read" | "fs_read" => Some(ToolCapability::FsRead),
            "FsWrite" | "Write" | "fs_write" => Some(ToolCapability::FsWrite),
            "Net" | "Http" | "Network" | "net" => Some(ToolCapability::Net),
            "Clock" | "Time" | "clock" => Some(ToolCapability::Clock),
            "Process" | "Exec" | "Proc" | "process" => Some(ToolCapability::Process),
            "Env" | "Environment" | "env" => Some(ToolCapability::Env),
            _ => None,
        }
    }

    pub fn badge(self) -> &'static str {
        match self {
            ToolCapability::FsRead => "FsRead",
            ToolCapability::FsWrite => "FsWrite",
            ToolCapability::Net => "Net",
            ToolCapability::Clock => "Clock",
            ToolCapability::Process => "Process",
            ToolCapability::Env => "Env",
        }
    }
}

/// Detected Blood CLI execution environment.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BloodToolchain {
    pub mode: String, // "native" | "wsl"
    pub version: String,
}

/// Statically parse every `needs { CapA, CapB }` clause in a Blood source file.
/// Fails closed if an unrecognized capability identifier appears inside `needs { ... }`.
pub fn parse_blood_capabilities(source: &str) -> Result<Vec<ToolCapability>, NodeError> {
    let mut caps = Vec::new();
    let mut rest = source;
    while let Some(idx) = rest.find("needs") {
        let after = &rest[idx + "needs".len()..];
        let trimmed = after.trim_start();
        if let Some(body_start) = trimmed.strip_prefix('{') {
            let close = body_start
                .find('}')
                .ok_or_else(|| NodeError::Config("unclosed Blood `needs { ... }` block".into()))?;
            let inside = &body_start[..close];
            for item in inside.split(',') {
                let tok = item.trim();
                if tok.is_empty() {
                    continue;
                }
                let cap = ToolCapability::from_blood_name(tok).ok_or_else(|| {
                    NodeError::Config(format!("unknown or disallowed Blood capability '{tok}'"))
                })?;
                if !caps.contains(&cap) {
                    caps.push(cap);
                }
            }
            rest = &body_start[close + 1..];
        } else {
            rest = after;
        }
    }
    Ok(caps)
}

/// Detect `blood` CLI natively on PATH, or inside WSL on Windows.
pub fn detect_blood_cli() -> Option<BloodToolchain> {
    if let Ok(out) = Command::new("blood").arg("--version").output() {
        if out.status.success() {
            let ver = String::from_utf8_lossy(&out.stdout).trim().to_string();
            return Some(BloodToolchain {
                mode: "native".into(),
                version: if ver.is_empty() { "blood".into() } else { ver },
            });
        }
    }
    #[cfg(windows)]
    {
        if let Ok(out) = Command::new("wsl")
            .args([
                "-e",
                "bash",
                "-lc",
                "export PATH=\"$HOME/.blood/bin:$PATH\"; blood --version",
            ])
            .output()
        {
            if out.status.success() {
                let ver = String::from_utf8_lossy(&out.stdout).trim().to_string();
                return Some(BloodToolchain {
                    mode: "wsl".into(),
                    version: if ver.is_empty() { "blood (wsl)".into() } else { ver },
                });
            }
        }
    }
    None
}

/// Run `blood check` and `blood test` in a generated Blood tool directory with a hard timeout.
pub fn verify_blood_project(dir: &Path, tc: &BloodToolchain, timeout_ms: u64) -> Result<(), NodeError> {
    let dir_s = dir.to_string_lossy();
    let res = if tc.mode == "wsl" {
        let cmd = format!(
            "export PATH=\"$HOME/.blood/bin:$PATH\"; cd '{}' && blood check && blood test",
            dir_s.replace('\'', "'\\''")
        );
        run_command_with_timeout("wsl", &["-e", "bash", "-lc", &cmd], timeout_ms)
    } else {
        run_command_with_timeout("blood", &["check", "--manifest-path", &dir_s], timeout_ms)
    };
    let out = res.map_err(|e| NodeError::Config(format!("blood verify failed: {e}")))?;
    if out.timed_out {
        return Err(NodeError::Config("blood check/test timed out".into()));
    }
    if out.exit_code != 0 {
        return Err(NodeError::Config(format!(
            "blood check failed (exit {}): {}",
            out.exit_code,
            out.stderr.chars().take(300).collect::<String>()
        )));
    }
    Ok(())
}
