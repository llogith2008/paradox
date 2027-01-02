//! Loopback-only, token-authenticated HTTP/1.1 control endpoint for `paradox-ui`.
//!
//! Enables local MCP servers (`tools/paradox-mcp/server.py`) to inspect UI state,
//! submit prompts directly through the real `LocalAgent` / offline router pipeline,
//! and trigger instant Stop without blind pixel clicks or exposing any network port.

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use paradox_crypto::DeviceIdentity;
use paradox_node::agent::default_log_dir;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, oneshot};
use zeroize::Zeroizing;

const MAX_REQ_BYTES: usize = 16 * 1024;
const READ_TIMEOUT: Duration = Duration::from_secs(3);
const DEFAULT_PROMPT_TIMEOUT_MS: u64 = 45_000;
const MAX_PROMPT_TIMEOUT_MS: u64 = 120_000;

/// Live runtime state served on `GET /status`.
pub struct ControlShared {
    pub vault_unlocked: AtomicBool,
    pub busy: AtomicBool,
    pub auto_speak: AtomicBool,
}

impl ControlShared {
    pub fn new(auto_speak: bool) -> Self {
        Self {
            vault_unlocked: AtomicBool::new(false),
            busy: AtomicBool::new(false),
            auto_speak: AtomicBool::new(auto_speak),
        }
    }
}

/// Reply returned to `POST /prompt` callers.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ControlPromptReply {
    pub ok: bool,
    pub unlocked: bool,
    pub route: String,
    pub reply: String,
    pub elapsed_ms: u64,
}

/// Internal commands forwarded from `control_api` into the `worker.rs` event loop.
pub enum ControlRequest {
    Prompt {
        message: String,
        reply_tx: oneshot::Sender<ControlPromptReply>,
    },
    Stop,
}

#[derive(Debug, Serialize, Deserialize)]
struct ControlDescriptor {
    host: String,
    port: u16,
    pid: u32,
    token: String,
    version: String,
}

/// Owns the `<paradox_dir>/control.json` lifecycle and removes it on drop if PID matches.
pub struct ControlApiGuard {
    descriptor_path: PathBuf,
    pid: u32,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for ControlApiGuard {
    fn drop(&mut self) {
        self.task.abort();
        remove_descriptor_if_owned(&self.descriptor_path, self.pid);
    }
}

pub fn default_control_path() -> PathBuf {
    match default_log_dir().parent() {
        Some(dir) => dir.join("control.json"),
        None => PathBuf::from("control.json"),
    }
}

fn generate_hex_token() -> Zeroizing<String> {
    let id = DeviceIdentity::generate();
    let seed = Zeroizing::new(id.seed_bytes());
    let mut out = String::with_capacity(64);
    for b in seed.iter() {
        out.push_str(&format!("{b:02x}"));
    }
    Zeroizing::new(out)
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn write_descriptor_atomic(path: &Path, desc: &ControlDescriptor) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let bytes = serde_json::to_vec_pretty(desc)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, &bytes)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
    }
    fs::rename(&tmp, path)?;
    Ok(())
}

fn remove_descriptor_if_owned(path: &Path, expected_pid: u32) {
    let Ok(raw) = fs::read_to_string(path) else {
        return;
    };
    if let Ok(desc) = serde_json::from_str::<ControlDescriptor>(&raw) {
        if desc.pid == expected_pid {
            let _ = fs::remove_file(path);
        }
    }
}

/// Bind `127.0.0.1:0`, write `<descriptor_path>` atomically, and serve requests on Tokio.
pub async fn spawn_control_api(
    descriptor_path: PathBuf,
    shared: Arc<ControlShared>,
    req_tx: mpsc::UnboundedSender<ControlRequest>,
) -> std::io::Result<ControlApiGuard> {
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let port = listener.local_addr()?.port();
    let pid = std::process::id();
    let token = generate_hex_token();
    let desc = ControlDescriptor {
        host: "127.0.0.1".into(),
        port,
        pid,
        token: token.to_string(),
        version: env!("CARGO_PKG_VERSION").into(),
    };
    write_descriptor_atomic(&descriptor_path, &desc)?;
    let expected_header = Zeroizing::new(format!("Bearer {}", token.as_str()));

    let task = tokio::spawn(async move {
        loop {
            let Ok((stream, peer)) = listener.accept().await else {
                break;
            };
            if !peer.ip().is_loopback() {
                continue;
            }
            let shared_c = Arc::clone(&shared);
            let tx_c = req_tx.clone();
            let auth_c = expected_header.clone();
            tokio::spawn(async move {
                let _ = handle_conn(stream, shared_c, tx_c, auth_c).await;
            });
        }
    });

    Ok(ControlApiGuard {
        descriptor_path,
        pid,
        task,
    })
}

async fn write_json(stream: &mut TcpStream, status: &str, body: &Value) -> std::io::Result<()> {
    let payload = serde_json::to_vec(body).unwrap_or_else(|_| b"{}".to_vec());
    let header = format!(
        "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        payload.len()
    );
    stream.write_all(header.as_bytes()).await?;
    stream.write_all(&payload).await?;
    stream.flush().await
}

async fn read_http_request(stream: &mut TcpStream) -> Option<(String, String, String, Vec<u8>)> {
    let mut buf = Vec::with_capacity(2048);
    let mut tmp = [0u8; 2048];
    let header_end = loop {
        if buf.len() >= MAX_REQ_BYTES {
            return None;
        }
        let n = tokio::time::timeout(READ_TIMEOUT, stream.read(&mut tmp))
            .await
            .ok()?
            .ok()?;
        if n == 0 {
            return None;
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos;
        }
    };

    let head = String::from_utf8_lossy(&buf[..header_end]);
    let mut lines = head.lines();
    let req_line = lines.next()?;
    let mut parts = req_line.split_whitespace();
    let method = parts.next()?.to_ascii_uppercase();
    let path = parts.next()?.to_string();

    let mut auth = String::new();
    let mut content_len = 0usize;
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            let kl = k.trim().to_ascii_lowercase();
            if kl == "authorization" {
                auth = v.trim().to_string();
            } else if kl == "content-length" {
                content_len = v.trim().parse::<usize>().unwrap_or(0);
            }
        }
    }
    if content_len > MAX_REQ_BYTES {
        return None;
    }

    let mut body = buf[header_end + 4..].to_vec();
    while body.len() < content_len {
        let n = tokio::time::timeout(READ_TIMEOUT, stream.read(&mut tmp))
            .await
            .ok()?
            .ok()?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&tmp[..n]);
        if body.len() > MAX_REQ_BYTES {
            return None;
        }
    }
    body.truncate(content_len);
    Some((method, path, auth, body))
}

async fn handle_conn(
    mut stream: TcpStream,
    shared: Arc<ControlShared>,
    req_tx: mpsc::UnboundedSender<ControlRequest>,
    expected_auth: Zeroizing<String>,
) -> std::io::Result<()> {
    let Some((method, path, auth, body)) = read_http_request(&mut stream).await else {
        return write_json(&mut stream, "400 Bad Request", &json!({"ok": false, "error": "invalid request"})).await;
    };
    if !constant_time_eq(auth.as_bytes(), expected_auth.as_bytes()) {
        return write_json(&mut stream, "401 Unauthorized", &json!({"ok": false, "error": "unauthorized"})).await;
    }

    match (method.as_str(), path.as_str()) {
        ("GET", "/status") => {
            write_json(
                &mut stream,
                "200 OK",
                &json!({
                    "ok": true,
                    "vault_unlocked": shared.vault_unlocked.load(Ordering::Acquire),
                    "busy": shared.busy.load(Ordering::Acquire),
                    "auto_speak": shared.auto_speak.load(Ordering::Acquire),
                    "pid": std::process::id(),
                    "version": env!("CARGO_PKG_VERSION"),
                }),
            )
            .await
        }
        ("POST", "/stop") => {
            let _ = req_tx.send(ControlRequest::Stop);
            write_json(&mut stream, "200 OK", &json!({"ok": true, "stopped": true})).await
        }
        ("POST", "/prompt") => {
            let parsed: Value = match serde_json::from_slice(&body) {
                Ok(v) => v,
                Err(_) => {
                    return write_json(
                        &mut stream,
                        "400 Bad Request",
                        &json!({"ok": false, "error": "invalid JSON body"}),
                    )
                    .await;
                }
            };
            let message = parsed
                .get("prompt")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            if message.is_empty() {
                return write_json(
                    &mut stream,
                    "400 Bad Request",
                    &json!({"ok": false, "error": "prompt is required"}),
                )
                .await;
            }
            let timeout_ms = parsed
                .get("timeout_ms")
                .and_then(Value::as_u64)
                .unwrap_or(DEFAULT_PROMPT_TIMEOUT_MS)
                .clamp(1_000, MAX_PROMPT_TIMEOUT_MS);

            let (reply_tx, reply_rx) = oneshot::channel();
            let t0 = Instant::now();
            if req_tx
                .send(ControlRequest::Prompt { message, reply_tx })
                .is_err()
            {
                return write_json(
                    &mut stream,
                    "503 Service Unavailable",
                    &json!({"ok": false, "error": "worker unavailable"}),
                )
                .await;
            }
            match tokio::time::timeout(Duration::from_millis(timeout_ms), reply_rx).await {
                Ok(Ok(mut rep)) => {
                    if rep.elapsed_ms == 0 {
                        rep.elapsed_ms = t0.elapsed().as_millis() as u64;
                    }
                    let val = serde_json::to_value(rep).unwrap_or_else(|_| json!({"ok": false}));
                    write_json(&mut stream, "200 OK", &val).await
                }
                Ok(Err(_)) => {
                    write_json(
                        &mut stream,
                        "500 Internal Server Error",
                        &json!({"ok": false, "error": "prompt worker dropped reply"}),
                    )
                    .await
                }
                Err(_) => {
                    write_json(
                        &mut stream,
                        "504 Gateway Timeout",
                        &json!({"ok": false, "error": format!("prompt timed out after {timeout_ms} ms")}),
                    )
                    .await
                }
            }
        }
        _ => write_json(&mut stream, "404 Not Found", &json!({"ok": false, "error": "not found"})).await,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn send_raw(port: u16, req: &str) -> String {
        let mut s = TcpStream::connect(("127.0.0.1", port)).await.unwrap();
        s.write_all(req.as_bytes()).await.unwrap();
        let mut out = String::new();
        s.read_to_string(&mut out).await.unwrap();
        out
    }

    #[tokio::test]
    async fn control_api_enforces_bearer_auth_and_routes_prompt_and_stop() {
        let dir = std::env::temp_dir().join(format!("paradox-ctrl-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let path = dir.join("control.json");
        let shared = Arc::new(ControlShared::new(true));
        let (tx, mut rx) = mpsc::unbounded_channel();
        let guard = spawn_control_api(path.clone(), Arc::clone(&shared), tx)
            .await
            .unwrap();

        let raw_desc = fs::read_to_string(&path).unwrap();
        let desc: ControlDescriptor = serde_json::from_str(&raw_desc).unwrap();
        assert_eq!(desc.host, "127.0.0.1");
        assert_eq!(desc.token.len(), 64);

        // Unauthorized request rejected with 401.
        let unauth = send_raw(
            desc.port,
            "GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer wrong\r\n\r\n",
        )
        .await;
        assert!(unauth.starts_with("HTTP/1.1 401"), "unexpected: {unauth}");

        // Authenticated /status works.
        shared.vault_unlocked.store(true, Ordering::Release);
        let ok_status = send_raw(
            desc.port,
            &format!(
                "GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\n\r\n",
                desc.token
            ),
        )
        .await;
        assert!(ok_status.starts_with("HTTP/1.1 200"));
        assert!(ok_status.contains("\"vault_unlocked\":true"));

        // Authenticated /prompt round-trips reply.
        let responder = tokio::spawn(async move {
            if let Some(ControlRequest::Prompt { message, reply_tx }) = rx.recv().await {
                let _ = reply_tx.send(ControlPromptReply {
                    ok: true,
                    unlocked: true,
                    route: "Test".into(),
                    reply: format!("echo:{message}"),
                    elapsed_ms: 5,
                });
            }
            matches!(rx.recv().await, Some(ControlRequest::Stop))
        });

        let body = "{\"prompt\":\"check battery\"}";
        let ok_prompt = send_raw(
            desc.port,
            &format!(
                "POST /prompt HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                desc.token,
                body.len(),
                body
            ),
        )
        .await;
        assert!(ok_prompt.starts_with("HTTP/1.1 200"));
        assert!(ok_prompt.contains("echo:check battery"));

        let ok_stop = send_raw(
            desc.port,
            &format!(
                "POST /stop HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\nContent-Length: 0\r\n\r\n",
                desc.token
            ),
        )
        .await;
        assert!(ok_stop.starts_with("HTTP/1.1 200"));
        assert!(responder.await.unwrap());

        drop(guard);
        assert!(!path.exists(), "control.json must be deleted on drop");
        let _ = fs::remove_dir_all(&dir);
    }
}
