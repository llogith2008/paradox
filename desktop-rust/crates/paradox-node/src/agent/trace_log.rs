//! Secret-redacted rotating JSONL trace logger for post-mortem PARADOX diagnostics.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use chrono::Utc;
use serde_json::{json, Value};

use crate::config::default_vault_path;

const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;
const MAX_LOG_FILES: usize = 5;

/// Default persistent log directory alongside the encrypted vault (`%APPDATA%\paradox\logs`).
pub fn default_log_dir() -> PathBuf {
    match default_vault_path().parent() {
        Some(dir) => dir.join("logs"),
        None => PathBuf::from("logs"),
    }
}

/// Redact common API keys, Bearer tokens, Modal tokens, and query-param secrets before writing to disk.
pub fn redact_secrets(raw: &str) -> String {
    let mut s = raw.to_string();

    // Redact Bearer <token>
    while let Some(idx) = s.to_ascii_lowercase().find("bearer ") {
        let start = idx + "bearer ".len();
        let tail = &s[start..];
        if tail.starts_with("[REDACTED]") {
            break;
        }
        let end_rel = tail
            .find(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | ',' | '}' | ';'))
            .unwrap_or(tail.len());
        if end_rel == 0 {
            break;
        }
        s.replace_range(start..start + end_rel, "[REDACTED]");
    }

    // Redact known secret prefixes (`AIza...`, `sk-...`, `mk-...`, `wk-...`, `ws-...`).
    for prefix in ["AIza", "sk-", "mk-", "wk-", "ws-"] {
        let mut cursor = 0usize;
        while cursor < s.len() {
            let Some(rel) = s[cursor..].find(prefix) else {
                break;
            };
            let start = cursor + rel;
            let after = &s[start..];
            let end_rel = after
                .find(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | ',' | '}' | ';' | '&' | ')'))
                .unwrap_or(after.len());
            if end_rel >= prefix.len() + 6 {
                s.replace_range(start..start + end_rel, "[REDACTED]");
                cursor = start + "[REDACTED]".len();
            } else {
                cursor = start + prefix.len();
            }
        }
    }

    // Redact `key=<val>` query params.
    let mut cursor = 0usize;
    while cursor < s.len() {
        let low = s[cursor..].to_ascii_lowercase();
        let Some(rel) = low.find("key=") else {
            break;
        };
        let start = cursor + rel + "key=".len();
        let tail = &s[start..];
        if tail.starts_with("[REDACTED]") {
            cursor = start + "[REDACTED]".len();
            continue;
        }
        let end_rel = tail
            .find(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | ',' | '}' | '&' | ')'))
            .unwrap_or(tail.len());
        if end_rel > 0 {
            s.replace_range(start..start + end_rel, "[REDACTED]");
            cursor = start + "[REDACTED]".len();
        } else {
            cursor = start;
        }
    }

    s
}

fn redact_json_value(v: Value) -> Value {
    match v {
        Value::String(s) => Value::String(redact_secrets(&s)),
        Value::Array(arr) => Value::Array(arr.into_iter().map(redact_json_value).collect()),
        Value::Object(map) => Value::Object(
            map.into_iter()
                .map(|(k, val)| {
                    let k_low = k.to_ascii_lowercase();
                    if k_low.contains("api_key")
                        || k_low.contains("secret")
                        || k_low.contains("passphrase")
                        || k_low.contains("token")
                    {
                        (k, Value::String("[REDACTED]".into()))
                    } else {
                        (k, redact_json_value(val))
                    }
                })
                .collect(),
        ),
        other => other,
    }
}

/// Thread-safe rotating JSONL logger (silently ignores disk errors so automation never crashes).
pub struct TraceLogger {
    dir: PathBuf,
    lock: Mutex<()>,
}

impl TraceLogger {
    pub fn new(dir: PathBuf) -> Self {
        let _ = fs::create_dir_all(&dir);
        Self {
            dir,
            lock: Mutex::new(()),
        }
    }

    pub fn log_dir(&self) -> &Path {
        &self.dir
    }

    fn active_file_path(&self) -> PathBuf {
        let date = Utc::now().format("%Y-%m-%d");
        self.dir.join(format!("paradox-{date}.jsonl"))
    }

    fn rotate_and_prune(&self, path: &Path) {
        if let Ok(meta) = fs::metadata(path) {
            if meta.len() >= MAX_LOG_BYTES {
                let ts = Utc::now().format("%H%M%S");
                let rotated = self
                    .dir
                    .join(format!("paradox-{}-{ts}.jsonl", Utc::now().format("%Y-%m-%d")));
                let _ = fs::rename(path, rotated);
            }
        }
        if let Ok(rd) = fs::read_dir(&self.dir) {
            let mut files: Vec<(std::time::SystemTime, PathBuf)> = rd
                .flatten()
                .filter_map(|e| {
                    let p = e.path();
                    if p.extension().and_then(|x| x.to_str()) != Some("jsonl") {
                        return None;
                    }
                    let m = e.metadata().ok()?.modified().ok()?;
                    Some((m, p))
                })
                .collect();
            if files.len() > MAX_LOG_FILES {
                files.sort_by_key(|(t, _)| *t);
                let remove_n = files.len() - MAX_LOG_FILES;
                for (_, old_path) in files.into_iter().take(remove_n) {
                    let _ = fs::remove_file(old_path);
                }
            }
        }
    }

    pub fn record(&self, event: &str, data: Value) {
        let Ok(_guard) = self.lock.lock() else {
            return;
        };
        let _ = fs::create_dir_all(&self.dir);
        let path = self.active_file_path();
        self.rotate_and_prune(&path);

        let line_obj = json!({
            "ts": Utc::now().to_rfc3339(),
            "event": event,
            "data": redact_json_value(data),
        });
        let Ok(mut line) = serde_json::to_string(&line_obj) else {
            return;
        };
        line.push('\n');

        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
            let _ = f.write_all(line.as_bytes());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redact_secrets_strips_api_keys_and_bearer_tokens() {
        let raw = "Authorization: Bearer sk-abc123456 url=https://x?key=AIzaSySecret123456 mk-secret999 ws-secret888";
        let out = redact_secrets(raw);
        assert!(!out.contains("sk-abc123456"));
        assert!(!out.contains("AIzaSySecret123456"));
        assert!(!out.contains("mk-secret999"));
        assert!(!out.contains("ws-secret888"));
        assert!(out.contains("[REDACTED]"));
    }

    #[test]
    fn trace_logger_writes_valid_jsonl_and_redacts() {
        let dir = std::env::temp_dir().join(format!("paradox-trace-{}", uuid::Uuid::new_v4()));
        let logger = TraceLogger::new(dir.clone());
        logger.record(
            "chat_turn",
            json!({"msg": "send hi", "api_key": "should-hide", "note": "Bearer sk-xyz999999"}),
        );
        logger.record("action_verdict", json!({"verdict": "VERIFIED_LOCAL"}));

        let files: Vec<PathBuf> = fs::read_dir(&dir)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .collect();
        assert_eq!(files.len(), 1);
        let raw = fs::read_to_string(&files[0]).unwrap();
        let lines: Vec<&str> = raw.lines().collect();
        assert_eq!(lines.len(), 2);

        let v0: Value = serde_json::from_str(lines[0]).unwrap();
        assert_eq!(v0["event"], "chat_turn");
        assert!(v0["ts"].as_str().is_some());
        assert_eq!(v0["data"]["api_key"], "[REDACTED]");
        assert!(!v0["data"]["note"].as_str().unwrap().contains("sk-xyz999999"));

        let v1: Value = serde_json::from_str(lines[1]).unwrap();
        assert_eq!(v1["event"], "action_verdict");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn default_log_dir_ends_with_logs() {
        assert_eq!(
            default_log_dir().file_name().and_then(|s| s.to_str()),
            Some("logs")
        );
    }
}
