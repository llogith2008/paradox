use std::env;
use std::fs;
use std::path::PathBuf;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use paradox_crypto::{
    c2s_transcript, derive_session_keys, fingerprint_hex, s2c_transcript, ClientHandshake,
    CryptoError, DeviceIdentity, EncryptedVault, ServerHandshake, SessionCipher,
};
use paradox_proto::{
    FrameHeader, ProtoError, DIR_C2S, DIR_S2C, DOMAIN_C2S, DOMAIN_S2C, FRAME_VERSION, MSG_DELTA,
    MSG_JSON,
};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

fn temp_vault_path(name: &str) -> PathBuf {
    env::temp_dir().join(format!("paradox-crypto-test-{name}-{}.json", Uuid::new_v4()))
}

#[test]
fn identity_keygen_seed_sign_verify_and_fingerprint() {
    let id = DeviceIdentity::generate();
    let seed = id.seed_bytes();
    let restored = DeviceIdentity::from_seed_bytes(seed);

    assert_eq!(id.public_bytes(), restored.public_bytes());
    assert_eq!(id.public_b64(), STANDARD.encode(id.public_bytes()));
    assert_eq!(id.fingerprint(), fingerprint_hex(&id.public_bytes()));
    assert_eq!(id.fingerprint().len(), 64);
    assert!(id
        .fingerprint()
        .bytes()
        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));

    let msg = b"hello paradox";
    let sig = id.sign(msg);
    assert!(DeviceIdentity::verify_raw(&id.public_bytes(), msg, &sig).is_ok());
    assert!(matches!(
        DeviceIdentity::verify_raw(&id.public_bytes(), b"tampered", &sig),
        Err(CryptoError::InvalidSignature)
    ));

    let other = DeviceIdentity::generate();
    assert!(matches!(
        DeviceIdentity::verify_raw(&other.public_bytes(), msg, &sig),
        Err(CryptoError::InvalidSignature)
    ));
}

#[test]
fn transcript_and_kdf_properties() {
    let c_pub = [0x11u8; 32];
    let s_pub = [0x22u8; 32];
    let c_nonce = [0x33u8; 32];
    let s_nonce = [0x44u8; 32];
    let ts: u64 = 1_700_000_000_123;

    let tr_c2s = c2s_transcript("dev-a", &c_pub, &c_nonce, ts);
    let mut expected_c2s = Vec::new();
    expected_c2s.extend_from_slice(DOMAIN_C2S);
    expected_c2s.extend_from_slice(b"dev-a\0");
    expected_c2s.extend_from_slice(&c_pub);
    expected_c2s.extend_from_slice(&c_nonce);
    expected_c2s.extend_from_slice(&ts.to_be_bytes());
    assert_eq!(tr_c2s, expected_c2s);

    let tr_s2c = s2c_transcript("sess-1", "dev-a", &c_pub, &s_pub, &c_nonce, &s_nonce);
    let mut expected_s2c = Vec::new();
    expected_s2c.extend_from_slice(DOMAIN_S2C);
    expected_s2c.extend_from_slice(b"sess-1\0dev-a\0");
    expected_s2c.extend_from_slice(&c_pub);
    expected_s2c.extend_from_slice(&s_pub);
    expected_s2c.extend_from_slice(&c_nonce);
    expected_s2c.extend_from_slice(&s_nonce);
    assert_eq!(tr_s2c, expected_s2c);

    // All-zero X25519 shared secret MUST be rejected.
    assert!(matches!(
        derive_session_keys(&[0u8; 32], &c_nonce, &s_nonce, "dev-a", "sess-1"),
        Err(CryptoError::WeakSharedSecret)
    ));

    let shared = [0x55u8; 32];
    let (k1_c2s, k1_s2c) =
        derive_session_keys(&shared, &c_nonce, &s_nonce, "dev-a", "sess-1").unwrap();
    assert_ne!(k1_c2s, k1_s2c);

    let (k2_c2s, _) = derive_session_keys(&shared, &c_nonce, &s_nonce, "dev-b", "sess-1").unwrap();
    assert_ne!(k1_c2s, k2_c2s);
    let (k3_c2s, _) = derive_session_keys(&shared, &c_nonce, &s_nonce, "dev-a", "sess-2").unwrap();
    assert_ne!(k1_c2s, k3_c2s);
}

#[test]
fn full_handshake_roundtrip_and_security_checks() {
    let device = DeviceIdentity::generate();
    let server = DeviceIdentity::generate();
    let now_ms: u64 = 1_750_000_000_000;

    let (client_hs, client_hello) = ClientHandshake::start(&device, "dev-123", now_ms);
    let (server_hello, mut server_cipher) = ServerHandshake::accept(
        &server,
        &client_hello,
        &device.public_bytes(),
        now_ms as i64,
        "sess-xyz",
    )
    .unwrap();
    let mut client_cipher = client_hs
        .finish(&server_hello, &server.public_bytes())
        .unwrap();

    // C2S JSON round-trip.
    let c2s_pt1 = br#"{"type":"ping","timestamp_ms":1}"#;
    let pkt1 = client_cipher.encrypt(MSG_JSON, c2s_pt1).unwrap();
    assert_eq!(client_cipher.tx_seq(), 1);

    // Tampered ciphertext rejected without advancing last_rx_seq.
    let mut bad_ct = pkt1.clone();
    *bad_ct.last_mut().unwrap() ^= 0x01;
    assert!(matches!(
        server_cipher.decrypt(&bad_ct),
        Err(CryptoError::Aead)
    ));
    assert_eq!(server_cipher.last_rx_seq(), 0);

    // Tampered header AAD (flags byte) rejected without advancing last_rx_seq.
    let mut bad_aad = pkt1.clone();
    bad_aad[12] ^= 0x01;
    assert!(matches!(
        server_cipher.decrypt(&bad_aad),
        Err(CryptoError::Aead)
    ));
    assert_eq!(server_cipher.last_rx_seq(), 0);

    // Legitimate packet 1 still decrypts cleanly.
    let (kind, seq, pt) = server_cipher.decrypt(&pkt1).unwrap();
    assert_eq!((kind, seq, pt.as_slice()), (MSG_JSON, 1, c2s_pt1.as_slice()));
    assert_eq!(server_cipher.last_rx_seq(), 1);

    // Replay rejected.
    assert!(matches!(
        server_cipher.decrypt(&pkt1),
        Err(CryptoError::Replay {
            seq: 1,
            last_rx_seq: 1
        })
    ));

    // S2C Delta round-trip and seq skipping forward + backward replay rejection.
    let pkt_s1 = server_cipher.encrypt(MSG_DELTA, b"delta-1").unwrap();
    let pkt_s2 = server_cipher.encrypt(MSG_DELTA, b"delta-2").unwrap();
    assert_eq!(
        client_cipher.decrypt(&pkt_s2).unwrap(),
        (MSG_DELTA, 2, b"delta-2".to_vec())
    );
    assert!(matches!(
        client_cipher.decrypt(&pkt_s1),
        Err(CryptoError::Replay {
            seq: 1,
            last_rx_seq: 2
        })
    ));

    // Wrong direction rejected.
    assert!(matches!(
        server_cipher.decrypt(&pkt_s1),
        Err(CryptoError::InvalidDirection {
            expected: DIR_C2S,
            actual: DIR_S2C
        })
    ));

    // Wrong version rejected.
    let mut bad_ver = pkt1.clone();
    bad_ver[0] = 0x02;
    assert!(matches!(
        server_cipher.decrypt(&bad_ver),
        Err(CryptoError::InvalidVersion(0x02))
    ));

    // Truncated packet rejected.
    assert!(matches!(
        server_cipher.decrypt(&[FRAME_VERSION; 4]),
        Err(CryptoError::Proto(ProtoError::TruncatedHeader { .. }))
    ));

    // Invalid msg_kind rejected by encrypt.
    assert!(matches!(
        client_cipher.encrypt(0x09, b"x"),
        Err(CryptoError::Proto(ProtoError::InvalidMsgKind(0x09)))
    ));

    // Sanity check raw header bytes on pkt_s1.
    let hdr = FrameHeader::decode(&pkt_s1).unwrap();
    assert_eq!(hdr.direction, DIR_S2C);
    assert_eq!(hdr.seq, 1);
}

#[test]
fn handshake_rejects_mitm_wrong_pin_skew_and_protocol() {
    let device = DeviceIdentity::generate();
    let server = DeviceIdentity::generate();
    let attacker = DeviceIdentity::generate();
    let now_ms: u64 = 1_750_000_000_000;

    // Wrong pinned server key -> ServerKeyMismatch.
    let (client_hs, client_hello) = ClientHandshake::start(&device, "dev-1", now_ms);
    let (server_hello, _) = ServerHandshake::accept(
        &server,
        &client_hello,
        &device.public_bytes(),
        now_ms as i64,
        "s1",
    )
    .unwrap();
    assert!(matches!(
        client_hs.finish(&server_hello, &attacker.public_bytes()),
        Err(CryptoError::ServerKeyMismatch)
    ));

    // Expired timestamp (+61s and -61s) -> TimestampOutOfRange.
    assert!(matches!(
        ServerHandshake::accept(
            &server,
            &client_hello,
            &device.public_bytes(),
            (now_ms + 61_000) as i64,
            "s2",
        ),
        Err(CryptoError::TimestampOutOfRange { .. })
    ));
    assert!(matches!(
        ServerHandshake::accept(
            &server,
            &client_hello,
            &device.public_bytes(),
            (now_ms - 61_000) as i64,
            "s3",
        ),
        Err(CryptoError::TimestampOutOfRange { .. })
    ));

    // Wrong device key -> InvalidSignature.
    assert!(matches!(
        ServerHandshake::accept(
            &server,
            &client_hello,
            &attacker.public_bytes(),
            now_ms as i64,
            "s4",
        ),
        Err(CryptoError::InvalidSignature)
    ));

    // Protocol mismatch.
    let mut bad_proto = client_hello.clone();
    bad_proto.protocol = "pnp/99".to_string();
    assert!(matches!(
        ServerHandshake::accept(
            &server,
            &bad_proto,
            &device.public_bytes(),
            now_ms as i64,
            "s5",
        ),
        Err(CryptoError::ProtocolMismatch { .. })
    ));

    let (client_hs2, ch2) = ClientHandshake::start(&device, "dev-1", now_ms);
    let (mut bad_sh, _) =
        ServerHandshake::accept(&server, &ch2, &device.public_bytes(), now_ms as i64, "s6")
            .unwrap();
    bad_sh.protocol = "pnp/2".to_string();
    assert!(matches!(
        client_hs2.finish(&bad_sh, &server.public_bytes()),
        Err(CryptoError::ProtocolMismatch { .. })
    ));

    // SessionCipher direct construction sanity check with zero key rejected via KDF only, valid works.
    let mut a = SessionCipher::new([0xAA; 32], [0xBB; 32], DIR_C2S, DIR_S2C);
    let mut b = SessionCipher::new([0xBB; 32], [0xAA; 32], DIR_S2C, DIR_C2S);
    let p = a.encrypt(MSG_JSON, b"{}").unwrap();
    assert_eq!(b.decrypt(&p).unwrap().2, b"{}");
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
struct TestSecret {
    device_id: String,
    token_seed_hex: String,
}

#[test]
fn vault_save_load_wrong_passphrase_tamper_and_unix_mode() {
    let path = temp_vault_path("basic");
    let secret = TestSecret {
        device_id: "dev-vault".to_string(),
        token_seed_hex: "01020304".to_string(),
    };

    EncryptedVault::save_json(&path, "correct-horse-battery-staple", &secret).unwrap();

    // Check JSON envelope schema.
    let env_raw = fs::read_to_string(&path).unwrap();
    assert!(!env_raw.contains("dev-vault"));
    assert!(!env_raw.contains("01020304"));
    let env_json: serde_json::Value = serde_json::from_str(&env_raw).unwrap();
    assert_eq!(env_json["v"], 1);
    assert!(env_json["salt_b64"].is_string());
    assert!(env_json["nonce_b64"].is_string());
    assert!(env_json["ct_b64"].is_string());

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "vault file must be 0600, got {mode:o}");
    }

    let loaded: TestSecret =
        EncryptedVault::load_json(&path, "correct-horse-battery-staple").unwrap();
    assert_eq!(loaded, secret);

    assert!(matches!(
        EncryptedVault::load_json::<TestSecret>(&path, "wrong-passphrase"),
        Err(CryptoError::Aead)
    ));

    // Tamper ciphertext.
    let mut tampered = env_json.clone();
    let mut ct = STANDARD
        .decode(tampered["ct_b64"].as_str().unwrap())
        .unwrap();
    ct[0] ^= 0xFF;
    tampered["ct_b64"] = serde_json::Value::String(STANDARD.encode(ct));
    fs::write(&path, serde_json::to_vec(&tampered).unwrap()).unwrap();
    assert!(matches!(
        EncryptedVault::load_json::<TestSecret>(&path, "correct-horse-battery-staple"),
        Err(CryptoError::Aead)
    ));

    // Unsupported vault version.
    let mut bad_ver = env_json;
    bad_ver["v"] = serde_json::json!(2);
    fs::write(&path, serde_json::to_vec(&bad_ver).unwrap()).unwrap();
    assert!(matches!(
        EncryptedVault::load_json::<TestSecret>(&path, "correct-horse-battery-staple"),
        Err(CryptoError::VaultFormat(_))
    ));

    // Atomic overwrite.
    let updated = TestSecret {
        device_id: "dev-vault-2".to_string(),
        token_seed_hex: "deadbeef".to_string(),
    };
    EncryptedVault::save_json(&path, "new-pass", &updated).unwrap();
    let reloaded: TestSecret = EncryptedVault::load_json(&path, "new-pass").unwrap();
    assert_eq!(reloaded, updated);

    let _ = fs::remove_file(&path);
}
