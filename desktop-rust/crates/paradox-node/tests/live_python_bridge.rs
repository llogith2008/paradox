//! Live end-to-end integration test: Rust `paradox-node` <-> real Python FastAPI `/ws/node`.

use std::net::TcpListener;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use paradox_crypto::{fingerprint_hex, DeviceIdentity};
use paradox_node::{
    decode_ed25519_pub_b64, validate_transport_url, ws_url_from_http, AuthClient,
    AutoDenyApproval, DeviceInfo, NodeClient, NodeConfig, NodeError, NodeEvent,
};
use paradox_platform::{MockPlatform, RecordedAction};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::mpsc;
use uuid::Uuid;

fn paradox_repo() -> PathBuf {
    if let Ok(explicit) = std::env::var("PARADOX_REPO") {
        let p = PathBuf::from(explicit);
        if p.is_dir() {
            return p;
        }
    }
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .expect("resolve PARADOX repo root")
}

fn python_bin(repo: &std::path::Path) -> PathBuf {
    if let Ok(explicit) = std::env::var("PARADOX_PYTHON") {
        let p = PathBuf::from(explicit);
        if p.is_file() {
            return p;
        }
    }
    for rel in [".venv/bin/python", ".venv/Scripts/python.exe"] {
        let cand = repo.join(rel);
        if cand.is_file() {
            return cand;
        }
    }
    if cfg!(windows) {
        PathBuf::from("python")
    } else {
        PathBuf::from("python3")
    }
}

struct ServerGuard {
    child: Child,
    data_dir: PathBuf,
    port: u16,
}

impl ServerGuard {
    fn base_url(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    fn spawn() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind ephemeral port");
        let port = listener.local_addr().expect("local addr").port();
        drop(listener);

        let data_dir = std::env::temp_dir().join(format!("paradox-rust-it-{}", Uuid::new_v4()));
        std::fs::create_dir_all(&data_dir).expect("create temp data dir");

        // Boot the real PARADOX FastAPI app with a temp DATA_DIR and mount a single
        // test-only wrapper route to invoke node_bridge.call_tool without editing repo code.
        let py_script = r#"
import os, sys
from pathlib import Path
from fastapi import Request
import uvicorn

repo = Path(sys.argv[1])
data_dir = Path(sys.argv[2])
port = int(sys.argv[3])
sys.path.insert(0, str(repo))

from paradox.server.app import create_app

app = create_app(
    db_path=data_dir / "memory.db",
    settings_path=data_dir / "settings.json",
    env_path=data_dir / ".env",
    plugins_dir=data_dir / "plugins",
    blender_dir=data_dir / "blender",
    calendar_ics_path=data_dir / "calendar.ics",
    screenshots_dir=data_dir / "screenshots",
    camera_dir=data_dir / "camera",
    phone_dir=data_dir / "phone",
    whatsapp_profile_dir=data_dir / "whatsapp_profile",
    mcp_config_path=data_dir / "mcp.json",
    enable_telemetry_loop=False,
)

@app.post("/__test/call_tool")
async def _test_call_tool(req: Request):
    body = await req.json()
    bridge = app.state.paradox["node_bridge"]
    return await bridge.call_tool(
        body.get("device_id"),
        body["action"],
        body.get("args") or {},
        timeout_s=float(body.get("timeout_s", 10.0)),
        confirmed=bool(body.get("confirmed", False)),
    )

uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
"#;

        let repo = paradox_repo();
        let py_bin = python_bin(&repo);
        let child = Command::new(&py_bin)
            .arg("-c")
            .arg(py_script)
            .arg(&repo)
            .arg(&data_dir)
            .arg(port.to_string())
            .env("PARADOX_DATA_DIR", &data_dir)
            .env("PARADOX_AUTH_ALLOW_LOCALHOST", "0")
            .stdout(Stdio::null())
            .stderr(Stdio::inherit())
            .spawn()
            .expect("spawn python paradox uvicorn server");

        Self {
            child,
            data_dir,
            port,
        }
    }

    async fn wait_ready(&self) {
        let client = AuthClient::new(&self.base_url()).expect("auth client");
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            if client.server_key().await.is_ok() {
                return;
            }
            if Instant::now() > deadline {
                panic!("Python PARADOX server failed to become ready on port {}", self.port);
            }
            tokio::time::sleep(Duration::from_millis(150)).await;
        }
    }
}

impl Drop for ServerGuard {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.data_dir);
    }
}

/// Minimal HTTP/1.1 loopback helper for calling the test-only `/__test/call_tool` route.
async fn test_call_tool(port: u16, access_token: &str, body: Value) -> Value {
    let payload = serde_json::to_vec(&body).expect("serialize body");
    let req = format!(
        "POST /__test/call_tool HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {access_token}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        payload.len()
    );
    let mut stream = TcpStream::connect(("127.0.0.1", port))
        .await
        .expect("connect test route");
    stream.write_all(req.as_bytes()).await.expect("write headers");
    stream.write_all(&payload).await.expect("write body");
    let mut resp = Vec::new();
    stream.read_to_end(&mut resp).await.expect("read response");
    let text = String::from_utf8_lossy(&resp);
    let (head, json_body) = text.split_once("\r\n\r\n").expect("HTTP separator");
    assert!(head.contains("200"), "unexpected test route status: {head}");
    serde_json::from_str(json_body).expect("parse JSON response")
}

#[tokio::test]
async fn full_e2ee_rust_to_python_lifecycle() {
    // Verify strict URL guard refuses non-loopback plaintext.
    assert!(validate_transport_url("http://example.com").is_err());
    assert!(ws_url_from_http("ws://198.51.100.1:8787/ws/node").is_err());

    let server = ServerGuard::spawn();
    server.wait_ready().await;

    let api = AuthClient::new(&server.base_url()).expect("auth client");

    // 1. Fetch server Ed25519 key & verify fingerprint matches raw bytes.
    let key_info = api.server_key().await.expect("server_key");
    assert_eq!(key_info.protocol, "pnp/1");
    assert!(!key_info.bootstrapped);
    let server_pub = decode_ed25519_pub_b64(&key_info.server_ed25519_pub_b64).expect("decode pub");
    assert_eq!(fingerprint_hex(&server_pub), key_info.fingerprint);

    // 2. Bootstrap owner account; second attempt MUST return 409.
    let password = "ParadoxTest!StrongPassword2026";
    let boot = api.bootstrap("owner", password).await.expect("bootstrap");
    assert!(boot.bootstrapped);
    let boot_again = api.bootstrap("attacker", "AnotherStrong!Pass2026").await;
    assert!(matches!(boot_again, Err(NodeError::Api { status: 409, .. })));

    // 3. Login + refresh token rotation.
    let login = api
        .login("owner", password, None, Some("rust-it"))
        .await
        .expect("login");
    assert_eq!(login.username, "owner");
    let refreshed = api.refresh(&login.refresh_token).await.expect("refresh");
    assert_ne!(refreshed.refresh_token, login.refresh_token);
    let access_token = refreshed.access_token.clone();

    // 4. Pair Rust device identity.
    let identity = DeviceIdentity::generate();
    let identity_seed = identity.seed_bytes();
    let info = DeviceInfo::current_host(vec!["capture".into(), "input".into(), "command".into()]);
    let pair = api
        .pair_device(&access_token, "rust-it-pc", &info, &identity.public_b64())
        .await
        .expect("pair_device");
    assert_eq!(pair.fingerprint, key_info.fingerprint);

    let devices = api.list_devices(&access_token).await.expect("list_devices");
    assert_eq!(devices.len(), 1);
    assert_eq!(devices[0].device_id, pair.device_id);
    assert!(!devices[0].revoked);

    // 5. Verify MITM wrong pinned key HARD ABORTS without retrying.
    let wrong_pub = DeviceIdentity::generate().public_bytes();
    let bad_cfg = NodeConfig {
        server_url: server.base_url(),
        device_id: pair.device_id.clone(),
        device_name: "rust-it-pc".into(),
        identity: DeviceIdentity::from_seed_bytes(identity_seed),
        pinned_server_pub: wrong_pub,
        stream_fps: 1.0,
        enable_stream: false,
        auto_reconnect: true,
    };
    let (_bad_handle, bad_cancel, bad_rx) = NodeClient::channel();
    let (bad_ev_tx, _bad_ev_rx) = mpsc::unbounded_channel();
    let bad_res = NodeClient::run_loop(
        bad_cfg,
        Arc::new(MockPlatform::new(320, 240)),
        Arc::new(AutoDenyApproval),
        bad_ev_tx,
        bad_cancel,
        bad_rx,
    )
    .await;
    assert!(
        matches!(bad_res, Err(NodeError::ServerKeyMismatch)),
        "expected ServerKeyMismatch, got {bad_res:?}"
    );

    // 6. Connect real E2EE NodeClient session backed by MockPlatform.
    let mock = Arc::new(MockPlatform::new(640, 480));
    let cfg = NodeConfig {
        server_url: server.base_url(),
        device_id: pair.device_id.clone(),
        device_name: "rust-it-pc".into(),
        identity,
        pinned_server_pub: server_pub,
        stream_fps: 1.0,
        enable_stream: false,
        auto_reconnect: true,
    };
    let (handle, cancel, control_rx) = NodeClient::channel();
    let (ev_tx, mut ev_rx) = mpsc::unbounded_channel();
    let platform_dyn: Arc<dyn paradox_platform::PlatformBackend> = mock.clone();
    let approval = Arc::new(AutoDenyApproval);

    let client_task = tokio::spawn(NodeClient::run_loop(
        cfg,
        platform_dyn,
        approval,
        ev_tx,
        cancel.clone(),
        control_rx,
    ));

    // Wait for NodeEvent::Connected.
    let connected = tokio::time::timeout(Duration::from_secs(10), async {
        while let Some(ev) = ev_rx.recv().await {
            if let NodeEvent::Connected {
                session_id,
                server_fingerprint,
                heartbeat_ms,
            } = ev
            {
                return (session_id, server_fingerprint, heartbeat_ms);
            }
        }
        panic!("event channel closed before Connected");
    })
    .await
    .expect("timed out waiting for NodeEvent::Connected");
    assert_eq!(connected.1, key_info.fingerprint);
    assert!(connected.2 >= 1000);

    // 7. Verify GET /api/nodes shows the device online & set target.
    let nodes = api.list_nodes(&access_token).await.expect("list_nodes");
    assert!(
        nodes.nodes.iter().any(|n| n.device_id == pair.device_id),
        "device not listed online in /api/nodes: {nodes:?}"
    );
    let tgt = api
        .set_target(&access_token, &pair.device_id)
        .await
        .expect("set_target");
    assert!(tgt.ok && tgt.connected);

    // 8. Remote click (tests "click" -> "click_screen" normalization).
    let click_res = test_call_tool(
        server.port,
        &access_token,
        json!({
            "device_id": pair.device_id,
            "action": "click",
            "args": { "x": 111, "y": 222, "button": "left", "double": false },
        }),
    )
    .await;
    assert_eq!(click_res["ok"], true, "click failed: {click_res}");
    assert!(mock.recorded_actions().contains(&RecordedAction::Click {
        x: 111,
        y: 222,
        button: paradox_platform::MouseButton::Left,
        double: false,
    }));

    // 9. Remote screenshot.
    let shot_res = test_call_tool(
        server.port,
        &access_token,
        json!({
            "device_id": pair.device_id,
            "action": "screenshot",
            "args": {},
        }),
    )
    .await;
    assert_eq!(shot_res["ok"], true, "screenshot failed: {shot_res}");
    assert!(shot_res["data"]["jpeg_len"].as_u64().unwrap_or(0) > 0);

    // 10. High-impact run_command triggers SafetyProbe requires_approval -> AutoDenyApproval.
    let cmd_res = test_call_tool(
        server.port,
        &access_token,
        json!({
            "device_id": pair.device_id,
            "action": "run_command",
            "args": { "command": "sudo ls /root" },
        }),
    )
    .await;
    assert_eq!(cmd_res["ok"], false);
    assert_eq!(cmd_res["requires_approval"], true);
    assert_eq!(cmd_res["denied_by_user"], true, "expected denied_by_user: {cmd_res}");

    // 11. Barge-in latency < 150 ms and event delivered to Rust client.
    let barge = api
        .barge_in(&access_token, &pair.device_id, "esc_x2_test")
        .await
        .expect("barge_in");
    let barge_ms = barge["latency_ms"].as_f64().unwrap_or(9999.0);
    assert!(barge_ms < 150.0, "barge_in latency too high: {barge_ms} ms");

    let saw_barge = tokio::time::timeout(Duration::from_secs(5), async {
        while let Some(ev) = ev_rx.recv().await {
            if let NodeEvent::BargeIn { reason } = ev {
                return reason;
            }
        }
        panic!("event channel closed before BargeIn");
    })
    .await
    .expect("timed out waiting for NodeEvent::BargeIn");
    assert_eq!(saw_barge, "esc_x2_test");

    // 12. Revoke device -> WS closes with 4401 and run_loop exits cleanly without retrying!
    let rev = api
        .revoke_device(&access_token, &pair.device_id)
        .await
        .expect("revoke_device");
    assert!(rev.revoked && rev.disconnected);

    let loop_res = tokio::time::timeout(Duration::from_secs(5), client_task)
        .await
        .expect("run_loop did not stop promptly after revocation")
        .expect("join client task");
    assert!(
        matches!(loop_res, Err(NodeError::Revoked { code: 4401, .. })),
        "expected Revoked(4401), got {loop_res:?}"
    );
    handle.disconnect();
}
