//! Shared subprocess execution with timeout/process-group termination and safe FS helpers.

use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use crate::fs_safe::{is_sensitive_path, validate_safe_path};
use crate::{CommandOutput, DirEntryInfo, PlatformError};

pub const DEFAULT_CMD_TIMEOUT_MS: u64 = 15_000;
pub const MAX_CMD_TIMEOUT_MS: u64 = 60_000;
pub const MAX_TERMINAL_TIMEOUT_MS: u64 = 180_000;
const MAX_CMD_OUTPUT_BYTES: usize = 2 * 1024 * 1024;
const DEFAULT_READ_MAX_BYTES: usize = 262_144;
const MAX_READ_BYTES: usize = 10 * 1024 * 1024;
const MAX_WRITE_BYTES: usize = 16 * 1024 * 1024;

/// Execute a command directly (no implicit shell) with bounded output capture and prompt timeout kill.
pub fn run_command_with_timeout(
    program: &str,
    args: &[&str],
    timeout_ms: u64,
) -> Result<CommandOutput, PlatformError> {
    run_command_with_stdin_and_timeout(program, args, None, timeout_ms)
}

/// Execute a command with optional stdin bytes, bounded output capture, and prompt timeout kill.
pub fn run_command_with_stdin_and_timeout(
    program: &str,
    args: &[&str],
    stdin_bytes: Option<&[u8]>,
    timeout_ms: u64,
) -> Result<CommandOutput, PlatformError> {
    let effective_ms = if timeout_ms == 0 {
        DEFAULT_CMD_TIMEOUT_MS
    } else {
        timeout_ms.min(MAX_CMD_TIMEOUT_MS)
    };
    let deadline = Instant::now() + Duration::from_millis(effective_ms);

    let mut cmd = Command::new(program);
    cmd.args(args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    if stdin_bytes.is_some() {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }

    let mut child = cmd
        .spawn()
        .map_err(|err| PlatformError::Command(format!("failed to spawn '{program}': {err}")))?;

    if let (Some(bytes), Some(mut child_stdin)) = (stdin_bytes, child.stdin.take()) {
        let data = bytes.to_vec();
        let _ = thread::spawn(move || {
            let _ = child_stdin.write_all(&data);
            let _ = child_stdin.flush();
        });
    }

    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();

    let stdout_handle = thread::spawn(move || read_bounded(stdout_pipe, MAX_CMD_OUTPUT_BYTES));
    let stderr_handle = thread::spawn(move || read_bounded(stderr_pipe, MAX_CMD_OUTPUT_BYTES));

    let pid = child.id();
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    timed_out = true;
                    kill_process_tree(pid);
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(err) => {
                kill_process_tree(pid);
                let _ = child.kill();
                let _ = child.wait();
                return Err(PlatformError::Command(format!("wait failed: {err}")));
            }
        }
    };

    let stdout = stdout_handle.join().unwrap_or_default();
    let stderr = stderr_handle.join().unwrap_or_default();

    let exit_code = match status {
        Some(st) => st.code().unwrap_or(-1),
        None => -1,
    };

    Ok(CommandOutput {
        exit_code,
        stdout,
        stderr,
        timed_out,
    })
}

fn read_bounded<R: Read>(reader: Option<R>, limit: usize) -> String {
    let Some(mut r) = reader else {
        return String::new();
    };
    let mut buf = Vec::new();
    let mut limited = (&mut r).take(limit as u64);
    let _ = limited.read_to_end(&mut buf);
    // Drain excess output so the child never stalls on a full pipe.
    let _ = io::copy(&mut r, &mut io::sink());
    String::from_utf8_lossy(&buf).into_owned()
}

pub fn kill_process_tree(pid: u32) {
    #[cfg(unix)]
    {
        let _ = Command::new("kill")
            .args(["-KILL", &format!("-{pid}")])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

/// Run a shell command via the platform shell (`sh -c` on Unix, PowerShell/`cmd.exe` on Windows).
pub fn run_shell_command(cmd: &str, timeout_ms: u64) -> Result<CommandOutput, PlatformError> {
    if cmd.trim().is_empty() {
        return Err(PlatformError::InvalidArg("command is empty".into()));
    }
    if cmd.contains('\0') {
        return Err(PlatformError::InvalidArg(
            "command contains null byte".into(),
        ));
    }

    #[cfg(unix)]
    {
        run_command_with_timeout("sh", &["-c", cmd], timeout_ms)
    }

    #[cfg(windows)]
    {
        let ps_cmd = format!("$ProgressPreference='SilentlyContinue'; {cmd}");
        let res = run_command_with_timeout(
            "powershell.exe",
            &["-NoProfile", "-NonInteractive", "-Command", &ps_cmd],
            timeout_ms,
        );
        match res {
            Ok(output) => Ok(output),
            Err(PlatformError::Command(msg)) if msg.contains("not found") || msg.contains("os error 2") => {
                run_command_with_timeout("cmd.exe", &["/C", cmd], timeout_ms)
            }
            Err(other) => Err(other),
        }
    }
}

/// Read up to `max_bytes` from a validated regular file.
pub fn safe_read_file(
    path: &str,
    allowed_roots: Option<&[PathBuf]>,
    max_bytes: usize,
) -> Result<String, PlatformError> {
    let resolved = validate_safe_path(path, allowed_roots, false)?;
    let meta = fs::metadata(&resolved)?;
    if !meta.is_file() {
        return Err(PlatformError::InvalidPath(format!(
            "target is not a regular file: {path}"
        )));
    }
    let limit = if max_bytes == 0 {
        DEFAULT_READ_MAX_BYTES
    } else {
        max_bytes.min(MAX_READ_BYTES)
    };
    let file = fs::File::open(&resolved)?;
    let mut buf = Vec::new();
    file.take(limit as u64).read_to_end(&mut buf)?;
    Ok(String::from_utf8_lossy(&buf).into_owned())
}

/// Write UTF-8 content to a validated path, creating parent directories if needed.
pub fn safe_write_file(
    path: &str,
    allowed_roots: Option<&[PathBuf]>,
    content: &str,
) -> Result<(), PlatformError> {
    if content.len() > MAX_WRITE_BYTES {
        return Err(PlatformError::InvalidArg(format!(
            "content exceeds maximum write size ({MAX_WRITE_BYTES} bytes)"
        )));
    }
    let resolved = validate_safe_path(path, allowed_roots, true)?;
    if let Some(parent) = resolved.parent() {
        fs::create_dir_all(parent)?;
    }
    if let Ok(meta) = fs::symlink_metadata(&resolved) {
        if meta.file_type().is_symlink() {
            return Err(PlatformError::InvalidPath(format!(
                "refusing to write through symlink: {path}"
            )));
        }
    }
    let mut file = OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(&resolved)?;
    file.write_all(content.as_bytes())?;
    file.flush()?;
    Ok(())
}

/// List entries in a validated directory, omitting sensitive filenames and sorting by name.
pub fn safe_list_dir(
    path: &str,
    allowed_roots: Option<&[PathBuf]>,
) -> Result<Vec<DirEntryInfo>, PlatformError> {
    let resolved = validate_safe_path(path, allowed_roots, false)?;
    let meta = fs::metadata(&resolved)?;
    if !meta.is_dir() {
        return Err(PlatformError::InvalidPath(format!(
            "target is not a directory: {path}"
        )));
    }
    let mut entries = Vec::new();
    for entry in fs::read_dir(&resolved)? {
        let entry = entry?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if is_sensitive_path(std::path::Path::new(&name)) {
            continue;
        }
        let info = entry.metadata()?;
        entries.push(DirEntryInfo {
            name,
            is_dir: info.is_dir(),
            size_bytes: if info.is_file() { info.len() } else { 0 },
        });
    }
    entries.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(entries)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn run_command_captures_stdout_and_exit_code() {
        let out = run_shell_command("printf 'hello-paradox'", 15_000).unwrap();
        assert!(!out.timed_out);
        assert_eq!(out.exit_code, 0);
        assert_eq!(out.stdout, "hello-paradox");
    }

    #[test]
    fn run_command_kills_timed_out_process_promptly() {
        let start = Instant::now();
        let out = run_shell_command("sleep 30", 200).unwrap();
        let elapsed = start.elapsed();
        assert!(out.timed_out, "expected command to time out");
        assert_eq!(out.exit_code, -1);
        assert!(
            elapsed < Duration::from_secs(5),
            "timeout took too long: {elapsed:?}"
        );
    }

    #[test]
    fn safe_file_roundtrip_and_list_dir() {
        let root = std::env::temp_dir().join(format!("paradox_cmd_fs_{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();

        let target = root.join("hello.txt");
        let roots = vec![root.clone()];
        safe_write_file(target.to_str().unwrap(), Some(&roots), "alpha beta gamma").unwrap();
        // Write a sensitive file directly via std::fs to verify list_dir hides it.
        fs::write(root.join(".env"), "SECRET=1").unwrap();

        let content = safe_read_file(target.to_str().unwrap(), Some(&roots), 1024).unwrap();
        assert_eq!(content, "alpha beta gamma");

        let truncated = safe_read_file(target.to_str().unwrap(), Some(&roots), 5).unwrap();
        assert_eq!(truncated, "alpha");

        let listed = safe_list_dir(root.to_str().unwrap(), Some(&roots)).unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].name, "hello.txt");
        assert!(!listed[0].is_dir);

        let _ = fs::remove_dir_all(&root);
    }
}
