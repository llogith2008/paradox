use std::fs;
use std::path::Path;

use paradox_crypto::{
    c2s_transcript, derive_session_keys, fingerprint_hex, s2c_transcript, DeviceIdentity,
    SessionCipher,
};
use paradox_proto::{
    decode_delta_payload, encode_delta_payload, FrameDeltaMeta, FrameHeader, DIR_C2S, DIR_S2C,
    FRAME_VERSION, MSG_DELTA, MSG_JSON,
};
use x25519_dalek::{PublicKey as X25519PublicKey, StaticSecret};

fn hex32(val: &str) -> [u8; 32] {
    let bytes = hex::decode(val).expect("valid hex");
    assert_eq!(bytes.len(), 32);
    let mut arr = [0u8; 32];
    arr.copy_from_slice(&bytes);
    arr
}

fn hex64(val: &str) -> [u8; 64] {
    let bytes = hex::decode(val).expect("valid hex");
    assert_eq!(bytes.len(), 64);
    let mut arr = [0u8; 64];
    arr.copy_from_slice(&bytes);
    arr
}

#[test]
fn cross_language_python_pnp1_vectors() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../test_vectors/pnp1_vectors.json");
    if !path.exists() {
        eprintln!(
            "NOTE: cross-language test vectors not found yet at {}; re-run after Python vector generation.",
            path.display()
        );
        return;
    }

    let raw = fs::read_to_string(&path).expect("read vectors json");
    let v: serde_json::Value = serde_json::from_str(&raw).expect("parse vectors json");

    let device_id = v["device_id"].as_str().unwrap();
    let session_id = v["session_id"].as_str().unwrap();
    let timestamp_ms = v["timestamp_ms"].as_u64().unwrap();

    let device_id_obj = DeviceIdentity::from_seed_bytes(hex32(v["device_ed25519_seed_hex"].as_str().unwrap()));
    let server_id_obj = DeviceIdentity::from_seed_bytes(hex32(v["server_ed25519_seed_hex"].as_str().unwrap()));

    let device_pub = hex32(v["device_ed25519_pub_hex"].as_str().unwrap());
    let server_pub = hex32(v["server_ed25519_pub_hex"].as_str().unwrap());
    assert_eq!(device_id_obj.public_bytes(), device_pub);
    assert_eq!(server_id_obj.public_bytes(), server_pub);
    assert_eq!(
        device_id_obj.public_b64(),
        v["device_ed25519_pub_b64"].as_str().unwrap()
    );
    assert_eq!(
        server_id_obj.public_b64(),
        v["server_ed25519_pub_b64"].as_str().unwrap()
    );
    assert_eq!(
        fingerprint_hex(&server_pub),
        v["server_fingerprint"].as_str().unwrap()
    );

    let client_x_priv = StaticSecret::from(hex32(v["client_x25519_priv_hex"].as_str().unwrap()));
    let server_x_priv = StaticSecret::from(hex32(v["server_x25519_priv_hex"].as_str().unwrap()));
    let client_x_pub = hex32(v["client_x25519_pub_hex"].as_str().unwrap());
    let server_x_pub = hex32(v["server_x25519_pub_hex"].as_str().unwrap());
    assert_eq!(X25519PublicKey::from(&client_x_priv).to_bytes(), client_x_pub);
    assert_eq!(X25519PublicKey::from(&server_x_priv).to_bytes(), server_x_pub);

    let client_nonce = hex32(v["client_nonce_hex"].as_str().unwrap());
    let server_nonce = hex32(v["server_nonce_hex"].as_str().unwrap());

    let c2s_tr = c2s_transcript(device_id, &client_x_pub, &client_nonce, timestamp_ms);
    assert_eq!(hex::encode(&c2s_tr), v["c2s_transcript_hex"].as_str().unwrap());
    let c2s_sig = hex64(v["c2s_sig_hex"].as_str().unwrap());
    assert_eq!(device_id_obj.sign(&c2s_tr), c2s_sig);
    DeviceIdentity::verify_raw(&device_pub, &c2s_tr, &c2s_sig).unwrap();

    let s2c_tr = s2c_transcript(
        session_id,
        device_id,
        &client_x_pub,
        &server_x_pub,
        &client_nonce,
        &server_nonce,
    );
    assert_eq!(hex::encode(&s2c_tr), v["s2c_transcript_hex"].as_str().unwrap());
    let s2c_sig = hex64(v["s2c_sig_hex"].as_str().unwrap());
    assert_eq!(server_id_obj.sign(&s2c_tr), s2c_sig);
    DeviceIdentity::verify_raw(&server_pub, &s2c_tr, &s2c_sig).unwrap();

    let shared = client_x_priv
        .diffie_hellman(&X25519PublicKey::from(server_x_pub))
        .to_bytes();
    assert_eq!(hex::encode(shared), v["shared_secret_hex"].as_str().unwrap());

    let (c2s_key, s2c_key) =
        derive_session_keys(&shared, &client_nonce, &server_nonce, device_id, session_id).unwrap();
    assert_eq!(hex::encode(c2s_key), v["c2s_key_hex"].as_str().unwrap());
    assert_eq!(hex::encode(s2c_key), v["s2c_key_hex"].as_str().unwrap());

    // Sample C2S JSON frame byte-for-byte decrypt and re-encrypt.
    let jf = &v["json_frame"];
    let j_hdr = FrameHeader {
        version: FRAME_VERSION,
        direction: DIR_C2S,
        msg_kind: MSG_JSON,
        seq: jf["seq"].as_u64().unwrap(),
        flags: jf["flags"].as_u64().unwrap() as u16,
    };
    assert_eq!(hex::encode(j_hdr.encode()), jf["header_hex"].as_str().unwrap());
    assert_eq!(hex::encode(j_hdr.nonce()), jf["nonce_hex"].as_str().unwrap());

    let mut client_cipher = SessionCipher::new(c2s_key, s2c_key, DIR_C2S, DIR_S2C);
    let mut server_cipher = SessionCipher::new(s2c_key, c2s_key, DIR_S2C, DIR_C2S);

    let j_pkt_expected = hex::decode(jf["packet_hex"].as_str().unwrap()).unwrap();
    let j_pt_expected = jf["plaintext_utf8"].as_str().unwrap().as_bytes();
    assert_eq!(
        client_cipher.encrypt(MSG_JSON, j_pt_expected).unwrap(),
        j_pkt_expected
    );
    assert_eq!(
        server_cipher.decrypt(&j_pkt_expected).unwrap(),
        (MSG_JSON, 1, j_pt_expected.to_vec())
    );

    // Sample S2C Delta frame byte-for-byte decrypt and payload parse.
    let df = &v["delta_frame"];
    let d_hdr = FrameHeader {
        version: FRAME_VERSION,
        direction: DIR_S2C,
        msg_kind: MSG_DELTA,
        seq: df["seq"].as_u64().unwrap(),
        flags: df["flags"].as_u64().unwrap() as u16,
    };
    assert_eq!(hex::encode(d_hdr.encode()), df["header_hex"].as_str().unwrap());
    assert_eq!(hex::encode(d_hdr.nonce()), df["nonce_hex"].as_str().unwrap());

    let d_pkt_expected = hex::decode(df["packet_hex"].as_str().unwrap()).unwrap();
    let d_payload_expected = hex::decode(df["payload_hex"].as_str().unwrap()).unwrap();
    let d_img_expected = hex::decode(df["image_bytes_hex"].as_str().unwrap()).unwrap();
    let d_meta_expected: FrameDeltaMeta = serde_json::from_value(df["meta"].clone()).unwrap();

    assert_eq!(
        server_cipher.encrypt(MSG_DELTA, &d_payload_expected).unwrap(),
        d_pkt_expected
    );
    let (kind, seq, pt) = client_cipher.decrypt(&d_pkt_expected).unwrap();
    assert_eq!((kind, seq), (MSG_DELTA, 1));
    assert_eq!(pt, d_payload_expected);

    let (decoded_meta, decoded_img) = decode_delta_payload(&pt).unwrap();
    assert_eq!(decoded_meta, d_meta_expected);
    assert_eq!(decoded_img, d_img_expected);

    // Verify encode_delta_payload round-trips cleanly (JSON key ordering may differ from Python).
    let reencoded = encode_delta_payload(&decoded_meta, &decoded_img).unwrap();
    let (re_meta, re_img) = decode_delta_payload(&reencoded).unwrap();
    assert_eq!(re_meta, d_meta_expected);
    assert_eq!(re_img, d_img_expected);
}
