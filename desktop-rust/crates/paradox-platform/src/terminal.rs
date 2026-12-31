//! Persistent, working-directory-aware shell sessions for low-latency remote terminal control.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};

use crate::command::{kill_process_tree, DEFAULT_CMD_TIMEOUT_MS, MAX_TERMINAL_TIMEOUT_MS};
use crate::fs_safe::validate_safe_path;
use crate::PlatformError;

pub const MAX_TERMINAL_SESSIONS: usize = 4;
const MAX_SESSION_OUTPUT_BYTES: usize = 512 * 1024;
static SENTINEL_SEQ: AtomicU64 = AtomicU64::new(1);

/// Metadata for an active persistent terminal session.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TerminalSessionInfo {
    pub session_id: String,
    pub shell: String,
    pub cwd: String,
    pub pid: u32,
    pub alive: bool,
}

/// Output from executing a command inside a persistent terminal session.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TerminalExecOutput {
    pub session_id: String,
    pub shell: String,
    pub cwd: String,
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
    pub timed_out: bool,
    pub elapsed_ms: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(dead_code)]
enum ShellKind {
    PowerShell,
    Bash,
    Sh,
}

impl ShellKind {
    fn as_str(self) -> &'static str {
        match self {
            ShellKind::PowerShell => "powershell",
            ShellKind::Bash => "bash",
            ShellKind::Sh => "sh",
        }
    }
}

struct PersistentShell {
    session_id: String,
    kind: ShellKind,
    cwd: String,
    child: Child,
    stdin: ChildStdin,
    stdout_rx: Receiver<String>,
    stderr_buf: Arc<Mutex<String>>,
}

impl PersistentShell {
    fn spawn(
        session_id: &str,
        preferred_shell: Option<&str>,
        initial_cwd: Option<&PathBuf>,
    ) -> Result<Self, PlatformError> {
        let (kind, program, args): (ShellKind, &str, Vec<&str>) = select_shell(preferred_shell);

        let mut cmd = Command::new(program);
        cmd.args(&args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        if let Some(dir) = initial_cwd {
            cmd.current_dir(dir);
        }

        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            cmd.process_group(0);
        }

        let mut child = cmd.spawn().map_err(|err| {
            PlatformError::Command(format!("failed to spawn persistent shell '{program}': {err}"))
        })?;

        let mut stdin = child
            .stdin
            .take()
            .ok_or_else(|| PlatformError::Command("shell stdin unavailable".into()))?;
        if kind == ShellKind::PowerShell {
            let _ = stdin.write_all(
                b"[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); $OutputEncoding = [System.Text.UTF8Encoding]::new($false); $wa = Join-Path $env:LOCALAPPDATA 'Microsoft\\WindowsApps'; if ((Test-Path $wa) -and ($env:PATH -notlike \"*$wa*\")) { $env:PATH = \"$env:PATH;$wa\" }\n",
            );
            let _ = stdin.flush();
        }
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| PlatformError::Command("shell stdout unavailable".into()))?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| PlatformError::Command("shell stderr unavailable".into()))?;

        let (stdout_tx, stdout_rx) = mpsc::channel::<String>();
        thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => break,
                    Ok(_) => {
                        if stdout_tx.send(line.clone()).is_err() {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
        });

        let stderr_buf = Arc::new(Mutex::new(String::new()));
        let stderr_clone = Arc::clone(&stderr_buf);
        thread::spawn(move || {
            let mut reader = BufReader::new(stderr);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) => break,
                    Ok(_) => {
                        if let Ok(mut buf) = stderr_clone.lock() {
                            if buf.len() < MAX_SESSION_OUTPUT_BYTES {
                                buf.push_str(&line);
                            }
                        }
                    }
                    Err(_) => break,
                }
            }
        });

        let start_cwd = initial_cwd
            .map(|p| p.to_string_lossy().into_owned())
            .or_else(|| {
                std::env::current_dir()
                    .ok()
                    .map(|p| p.to_string_lossy().into_owned())
            })
            .unwrap_or_default();

        Ok(Self {
            session_id: session_id.to_string(),
            kind,
            cwd: start_cwd,
            child,
            stdin,
            stdout_rx,
            stderr_buf,
        })
    }

    fn is_alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    fn info(&mut self) -> TerminalSessionInfo {
        TerminalSessionInfo {
            session_id: self.session_id.clone(),
            shell: self.kind.as_str().to_string(),
            cwd: self.cwd.clone(),
            pid: self.child.id(),
            alive: self.is_alive(),
        }
    }

    fn kill(&mut self) {
        let pid = self.child.id();
        kill_process_tree(pid);
        let _ = self.child.kill();
        let _ = self.child.wait();
    }

    fn exec(
        &mut self,
        command: &str,
        cwd_override: Option<&PathBuf>,
        timeout_ms: u64,
    ) -> Result<TerminalExecOutput, PlatformError> {
        let started = Instant::now();
        let effective_ms = if timeout_ms == 0 {
            DEFAULT_CMD_TIMEOUT_MS
        } else {
            timeout_ms.min(MAX_TERMINAL_TIMEOUT_MS)
        };
        let deadline = started + Duration::from_millis(effective_ms);

        // Drain any stale stderr/stdout from prior commands.
        if let Ok(mut err) = self.stderr_buf.lock() {
            err.clear();
        }
        while self.stdout_rx.try_recv().is_ok() {}

        let seq = SENTINEL_SEQ.fetch_add(1, Ordering::Relaxed);
        let marker = format!("__PARADOX_DONE_{}_{}__", std::process::id(), seq);
        let payload = build_framed_command(self.kind, command, cwd_override, &marker);

        self.stdin
            .write_all(payload.as_bytes())
            .and_then(|_| self.stdin.flush())
            .map_err(|err| {
                PlatformError::Command(format!("failed writing to persistent shell: {err}"))
            })?;

        let mut stdout_acc = String::new();
        let mut exit_code: i32 = 0;
        let mut timed_out = false;
        let marker_prefix = format!("{marker}:");

        loop {
            let now = Instant::now();
            if now >= deadline {
                timed_out = true;
                exit_code = -1;
                break;
            }
            let remaining = deadline.saturating_duration_since(now);
            match self.stdout_rx.recv_timeout(remaining.min(Duration::from_millis(100))) {
                Ok(line) => {
                    let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                    if let Some(rest) = trimmed.strip_prefix(&marker_prefix) {
                        let mut parts = rest.splitn(2, ':');
                        if let Some(rc_str) = parts.next() {
                            exit_code = rc_str.trim().parse::<i32>().unwrap_or(0);
                        }
                        if let Some(new_cwd) = parts.next() {
                            let clean_cwd = new_cwd.trim();
                            if !clean_cwd.is_empty() {
                                self.cwd = clean_cwd.to_string();
                            }
                        }
                        break;
                    }
                    if stdout_acc.len() < MAX_SESSION_OUTPUT_BYTES {
                        stdout_acc.push_str(&line);
                    }
                }
                Err(RecvTimeoutError::Timeout) => {
                    if !self.is_alive() {
                        exit_code = -1;
                        break;
                    }
                }
                Err(RecvTimeoutError::Disconnected) => {
                    exit_code = -1;
                    break;
                }
            }
        }

        if timed_out {
            self.kill();
        }

        let stderr_acc = self
            .stderr_buf
            .lock()
            .map(|mut buf| {
                let out = buf.clone();
                buf.clear();
                out
            })
            .unwrap_or_default();

        Ok(TerminalExecOutput {
            session_id: self.session_id.clone(),
            shell: self.kind.as_str().to_string(),
            cwd: self.cwd.clone(),
            exit_code,
            stdout: stdout_acc,
            stderr: stderr_acc,
            timed_out,
            elapsed_ms: started.elapsed().as_millis() as u64,
        })
    }
}

impl Drop for PersistentShell {
    fn drop(&mut self) {
        self.kill();
    }
}

fn select_shell(preferred: Option<&str>) -> (ShellKind, &'static str, Vec<&'static str>) {
    let pref = preferred.unwrap_or("").trim().to_ascii_lowercase();
    #[cfg(windows)]
    {
        if pref == "bash" {
            return (ShellKind::Bash, "bash", vec!["--norc", "--noprofile"]);
        }
        (
            ShellKind::PowerShell,
            "powershell.exe",
            vec!["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
        )
    }
    #[cfg(not(windows))]
    {
        if pref == "sh" {
            return (ShellKind::Sh, "sh", vec![]);
        }
        (ShellKind::Bash, "bash", vec!["--norc", "--noprofile"])
    }
}

fn build_framed_command(
    kind: ShellKind,
    command: &str,
    cwd_override: Option<&PathBuf>,
    marker: &str,
) -> String {
    match kind {
        ShellKind::PowerShell => {
            let mut script = String::new();
            if let Some(dir) = cwd_override {
                let escaped = dir.to_string_lossy().replace('\'', "''");
                script.push_str(&format!("Set-Location -LiteralPath '{escaped}'\n"));
            }
            script.push_str("$global:LASTEXITCODE = 0\n");
            script.push_str("$__px_ok = $true\n");
            script.push_str("try {\n");
            script.push_str(command);
            script.push_str("\n} catch {\n");
            script.push_str("  [Console]::Error.WriteLine($_.Exception.Message)\n");
            script.push_str("  $__px_ok = $false\n");
            script.push_str("}\n\n");
            script.push_str(
                "$__px_ok = $__px_ok -and $?; $__px_rc = if ($__px_ok) { if ($global:LASTEXITCODE -is [int]) { $global:LASTEXITCODE } else { 0 } } else { if ($global:LASTEXITCODE -is [int] -and $global:LASTEXITCODE -ne 0) { $global:LASTEXITCODE } else { 1 } }\n",
            );
            script.push_str(&format!(
                "Write-Output (\"`n{marker}:\" + $__px_rc + \":\" + (Get-Location).Path)\n"
            ));
            script
        }
        ShellKind::Bash | ShellKind::Sh => {
            let mut script = String::new();
            if let Some(dir) = cwd_override {
                let escaped = dir.to_string_lossy().replace('\'', "'\\''");
                script.push_str(&format!("cd -- '{escaped}'\n"));
            }
            script.push_str(command);
            script.push('\n');
            script.push_str(&format!(
                "__px_rc=$?; printf '\\n%s:%s:%s\\n' '{marker}' \"$__px_rc\" \"$(pwd)\"\n"
            ));
            script
        }
    }
}

/// Thread-safe manager of persistent shell sessions.
pub struct TerminalManager {
    sessions: Mutex<HashMap<String, PersistentShell>>,
}

impl TerminalManager {
    pub fn new() -> Self {
        Self {
            sessions: Mutex::new(HashMap::new()),
        }
    }

    pub fn global() -> &'static TerminalManager {
        static GLOBAL: OnceLock<TerminalManager> = OnceLock::new();
        GLOBAL.get_or_init(TerminalManager::new)
    }

    fn normalize_session_id(raw: Option<&str>) -> Result<String, PlatformError> {
        let id = raw.unwrap_or("default").trim();
        let effective = if id.is_empty() { "default" } else { id };
        if effective.len() > 64
            || !effective
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
        {
            return Err(PlatformError::InvalidArg(
                "session_id must be 1..=64 ASCII alphanumeric/dash/underscore chars".into(),
            ));
        }
        Ok(effective.to_string())
    }

    pub fn exec(
        &self,
        session_id: Option<&str>,
        command: &str,
        cwd: Option<&str>,
        shell: Option<&str>,
        timeout_ms: u64,
        allowed_roots: Option<&[PathBuf]>,
    ) -> Result<TerminalExecOutput, PlatformError> {
        if command.trim().is_empty() {
            return Err(PlatformError::InvalidArg("command is empty".into()));
        }
        if command.contains('\0') {
            return Err(PlatformError::InvalidArg(
                "command contains null byte".into(),
            ));
        }
        let sid = Self::normalize_session_id(session_id)?;
        let resolved_cwd = match cwd.map(str::trim).filter(|s| !s.is_empty()) {
            Some(raw_dir) => Some(validate_safe_path(raw_dir, allowed_roots, false)?),
            None => None,
        };

        let mut map = self.sessions.lock().unwrap_or_else(|e| e.into_inner());
        let needs_spawn = match map.get_mut(&sid) {
            Some(existing) => !existing.is_alive(),
            None => true,
        };
        if needs_spawn {
            map.remove(&sid);
            // Reap any dead sessions before enforcing MAX_TERMINAL_SESSIONS.
            map.retain(|_, sess| sess.is_alive());
            if map.len() >= MAX_TERMINAL_SESSIONS {
                return Err(PlatformError::Command(format!(
                    "maximum persistent terminal sessions ({MAX_TERMINAL_SESSIONS}) reached; close one first"
                )));
            }
            let spawned = PersistentShell::spawn(&sid, shell, resolved_cwd.as_ref())?;
            map.insert(sid.clone(), spawned);
        }

        let session = map
            .get_mut(&sid)
            .ok_or_else(|| PlatformError::Command("terminal session missing".into()))?;
        let res = session.exec(command, resolved_cwd.as_ref(), timeout_ms);
        if matches!(&res, Ok(out) if out.timed_out) || res.is_err() || !session.is_alive() {
            map.remove(&sid);
        }
        res
    }

    pub fn list(&self) -> Vec<TerminalSessionInfo> {
        let mut map = self.sessions.lock().unwrap_or_else(|e| e.into_inner());
        let mut out: Vec<TerminalSessionInfo> = map.values_mut().map(|s| s.info()).collect();
        out.sort_by(|a, b| a.session_id.cmp(&b.session_id));
        out
    }

    pub fn close(&self, session_id: Option<&str>) -> Result<bool, PlatformError> {
        let sid = Self::normalize_session_id(session_id)?;
        let mut map = self.sessions.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(mut sess) = map.remove(&sid) {
            sess.kill();
            Ok(true)
        } else {
            Ok(false)
        }
    }

    pub fn close_all(&self) {
        let mut map = self.sessions.lock().unwrap_or_else(|e| e.into_inner());
        for (_, mut sess) in map.drain() {
            sess.kill();
        }
    }
}

impl Default for TerminalManager {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn persistent_terminal_preserves_cwd_and_exit_code() {
        let mgr = TerminalManager::new();
        let tmp = std::env::temp_dir();
        let roots = vec![tmp.clone()];
        let r1 = mgr
            .exec(
                Some("t1"),
                "echo hello-term",
                Some(&tmp.to_string_lossy()),
                None,
                10_000,
                Some(&roots),
            )
            .unwrap();
        assert!(!r1.timed_out);
        assert_eq!(r1.exit_code, 0);
        assert!(r1.stdout.contains("hello-term"));

        // Second command in same session should run quickly and keep cwd.
        let r2 = mgr.exec(Some("t1"), "echo second-step", None, None, 10_000, None).unwrap();
        assert_eq!(r2.exit_code, 0);
        assert!(r2.stdout.contains("second-step"));
        assert!(!r2.cwd.is_empty());

        let listed = mgr.list();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].session_id, "t1");
        assert!(mgr.close(Some("t1")).unwrap());
        assert!(mgr.list().is_empty());
    }
}
