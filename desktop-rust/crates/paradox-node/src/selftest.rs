//! Deterministic self-test suite runnable on Linux and Wine 10.0 without a display server.

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use paradox_crypto::{
    ClientHandshake, CryptoError, DeviceIdentity, EncryptedVault, ServerHandshake,
};
use paradox_platform::{
    dispatch_action, is_sensitive_path, MockPlatform, PlatformBackend, TileDeltaTracker,
};
use paradox_proto::{
    decode_delta_payload, encode_delta_payload, parse_ril_plan, FrameDeltaMeta, FrameHeader,
    DIR_C2S, FRAME_VERSION, MSG_JSON,
};
use serde::Serialize;
use serde_json::json;
use uuid::Uuid;

use crate::url_guard::{validate_transport_url, ws_url_from_http};

#[derive(Debug, Clone, Serialize)]
pub struct CheckResult {
    pub name: String,
    pub ok: bool,
    pub detail: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct SelfTestReport {
    pub ok: bool,
    pub os: String,
    pub arch: String,
    pub version: String,
    pub checks: Vec<CheckResult>,
}

/// Run deterministic crypto, proto, vault, platform, delta, fs_safe, and URL guard self-tests.
pub fn run_self_test() -> SelfTestReport {
    let checks = vec![
        run_check("proto", check_proto),
        run_check("crypto_pnp1", check_crypto_pnp1),
        run_check("crypto_vault", check_crypto_vault),
        run_check("platform_dispatch", check_platform_dispatch),
        run_check("platform_delta", check_platform_delta),
        run_check("fs_safe", check_fs_safe),
        run_check("url_guard", check_url_guard),
    ];
    let ok = checks.iter().all(|c| c.ok);
    SelfTestReport {
        ok,
        os: std::env::consts::OS.to_string(),
        arch: std::env::consts::ARCH.to_string(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        checks,
    }
}

fn run_check(name: &str, f: fn() -> Result<String, String>) -> CheckResult {
    match f() {
        Ok(detail) => CheckResult {
            name: name.to_string(),
            ok: true,
            detail,
        },
        Err(detail) => CheckResult {
            name: name.to_string(),
            ok: false,
            detail,
        },
    }
}

fn check_proto() -> Result<String, String> {
    let header = FrameHeader {
        version: FRAME_VERSION,
        direction: DIR_C2S,
        msg_kind: MSG_JSON,
        seq: 42,
        flags: 0,
    };
    let enc = header.encode();
    let dec = FrameHeader::decode(&enc).map_err(|e| e.to_string())?;
    if dec != header {
        return Err("header round-trip mismatch".into());
    }

    let meta = FrameDeltaMeta {
        seq: 7,
        width: 320,
        height: 240,
        roi_box: Some([10, 20, 110, 120]),
        dhash: "0123456789abcdef".into(),
        change_ratio: 0.25,
        delta_t_ms: 12.5,
        full_frame: false,
    };
    let img = vec![0xFFu8, 0xD8, 0xFF, 0xE0, 0x00, 0x10];
    let delta_buf = encode_delta_payload(&meta, &img).map_err(|e| e.to_string())?;
    let (dec_meta, dec_img) = decode_delta_payload(&delta_buf).map_err(|e| e.to_string())?;
    if dec_meta != meta || dec_img != img {
        return Err("delta payload round-trip mismatch".into());
    }

    let plan = parse_ril_plan("«click 100,200» «type \"hello\"»")
        .ok_or_else(|| "failed to parse RIL plan".to_string())?;
    if plan.steps.len() != 2 || plan.steps[0].tool != "CLICK_SCREEN" {
        return Err("unexpected RIL plan output".into());
    }
    Ok("header, delta, and RIL checks passed".into())
}

fn check_crypto_pnp1() -> Result<String, String> {
    let dev = DeviceIdentity::generate();
    let srv = DeviceIdentity::generate();
    let rogue = DeviceIdentity::generate();
    let now_ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0);

    let (hs_ok, ch) = ClientHandshake::start(&dev, "dev-selftest", now_ms as u64);
    let (sh, mut srv_cipher) = ServerHandshake::accept(
        &srv,
        &ch,
        &dev.public_bytes(),
        now_ms,
        "sess-selftest",
    )
    .map_err(|e| e.to_string())?;

    // Wrong pinned key MUST abort with ServerKeyMismatch.
    let (hs_bad, ch_bad) = ClientHandshake::start(&dev, "dev-selftest", now_ms as u64);
    let (sh_bad, _) = ServerHandshake::accept(
        &srv,
        &ch_bad,
        &dev.public_bytes(),
        now_ms,
        "sess-selftest-bad",
    )
    .map_err(|e| e.to_string())?;
    if !matches!(
        hs_bad.finish(&sh_bad, &rogue.public_bytes()),
        Err(CryptoError::ServerKeyMismatch)
    ) {
        return Err("MITM server key mismatch was not rejected".into());
    }

    let mut cli_cipher = hs_ok
        .finish(&sh, &srv.public_bytes())
        .map_err(|e| e.to_string())?;

    let msg = b"{\"type\":\"ping\",\"timestamp_ms\":1}";
    let pkt = cli_cipher
        .encrypt(MSG_JSON, msg)
        .map_err(|e| e.to_string())?;
    let (kind, seq, pt) = srv_cipher.decrypt(&pkt).map_err(|e| e.to_string())?;
    if kind != MSG_JSON || seq != 1 || pt != msg {
        return Err("AEAD round-trip mismatch".into());
    }
    // Replay MUST fail.
    if !matches!(srv_cipher.decrypt(&pkt), Err(CryptoError::Replay { .. })) {
        return Err("replayed packet was not rejected".into());
    }
    Ok("Ed25519/X25519/HKDF/ChaCha20-Poly1305 + replay + MITM guards passed".into())
}

fn check_crypto_vault() -> Result<String, String> {
    let tmp_path =
        std::env::temp_dir().join(format!("paradox-selftest-{}.vault", Uuid::new_v4()));
    let secret_payload = json!({
        "seed": STANDARD.encode([0x42u8; 32]),
        "token": "selftest-token",
    });
    let res = (|| -> Result<String, String> {
        EncryptedVault::save_json(&tmp_path, "selftest-pass-123!", &secret_payload)
            .map_err(|e| e.to_string())?;
        let raw = std::fs::read_to_string(&tmp_path).map_err(|e| e.to_string())?;
        if raw.contains("selftest-token") {
            return Err("plaintext token leaked into vault file".into());
        }
        let loaded: serde_json::Value =
            EncryptedVault::load_json(&tmp_path, "selftest-pass-123!").map_err(|e| e.to_string())?;
        if loaded != secret_payload {
            return Err("vault decrypted payload mismatch".into());
        }
        if EncryptedVault::load_json::<serde_json::Value>(&tmp_path, "wrong-pass").is_ok() {
            return Err("vault accepted wrong passphrase".into());
        }
        Ok("Argon2id + ChaCha20-Poly1305 vault round-trip passed".into())
    })();
    let _ = std::fs::remove_file(&tmp_path);
    res
}

fn check_platform_dispatch() -> Result<String, String> {
    let mock = MockPlatform::new(320, 240);
    let info = dispatch_action(&mock, "platform_info", &json!({})).map_err(|e| e.to_string())?;
    if info["screen_width"] != 320 {
        return Err("unexpected mock screen width".into());
    }
    let shot = dispatch_action(&mock, "screenshot", &json!({})).map_err(|e| e.to_string())?;
    if shot["jpeg_len"].as_u64().unwrap_or(0) == 0 {
        return Err("mock screenshot returned 0 bytes".into());
    }
    dispatch_action(&mock, "click_screen", &json!({"x": 10, "y": 20}))
        .map_err(|e| e.to_string())?;
    dispatch_action(&mock, "clipboard_set", &json!({"text": "ok"}))
        .map_err(|e| e.to_string())?;
    let clip = dispatch_action(&mock, "clipboard_get", &json!({})).map_err(|e| e.to_string())?;
    if clip["text"] != "ok" {
        return Err("clipboard mismatch".into());
    }
    Ok("MockPlatform dispatch passed".into())
}

fn check_platform_delta() -> Result<String, String> {
    let mock = MockPlatform::new(320, 240);
    let f1 = mock.capture_screen().map_err(|e| e.to_string())?;
    let mut tracker = TileDeltaTracker::new();
    let t0 = Instant::now();
    let r1 = tracker
        .ingest_at(f1.width, f1.height, &f1.raw_rgb, t0)
        .map_err(|e| e.to_string())?;
    if !r1.full_frame || r1.skipped {
        return Err("first frame must be a full keyframe".into());
    }
    let r2 = tracker
        .ingest_at(f1.width, f1.height, &f1.raw_rgb, t0 + Duration::from_secs(1))
        .map_err(|e| e.to_string())?;
    if !r2.skipped {
        return Err("identical frame must be skipped".into());
    }
    Ok("TileDeltaTracker keyframe + static skip passed".into())
}

fn check_fs_safe() -> Result<String, String> {
    let mock = MockPlatform::new(320, 240);
    if !is_sensitive_path(std::path::Path::new("/tmp/.env")) {
        return Err(".env was not flagged as sensitive".into());
    }
    if dispatch_action(&mock, "read_file", &json!({"path": "/virtual/.env"})).is_ok() {
        return Err("read_file allowed .env access".into());
    }
    Ok("fs_safe sensitive-path blocking passed".into())
}

fn check_url_guard() -> Result<String, String> {
    if validate_transport_url("http://example.com").is_ok() {
        return Err("non-loopback http:// was allowed".into());
    }
    if validate_transport_url("ws://192.168.1.1/ws/node").is_ok() {
        return Err("non-loopback ws:// was allowed".into());
    }
    if ws_url_from_http("https://paradox.example.com").map_err(|e| e.to_string())?
        != "wss://paradox.example.com/ws/node"
    {
        return Err("https->wss rewrite mismatch".into());
    }
    if ws_url_from_http("http://127.0.0.1:8787").map_err(|e| e.to_string())?
        != "ws://127.0.0.1:8787/ws/node"
    {
        return Err("loopback http->ws rewrite mismatch".into());
    }
    Ok("TLS enforcement & loopback guard passed".into())
}
