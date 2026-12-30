"""Tests for pnp/1 cryptography, framing, replay/tamper resistance, and cross-language test vectors."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from paradox.server.node_crypto import (
    DIR_C2S,
    DIR_S2C,
    HEADER_LEN,
    MSG_DELTA,
    MSG_JSON,
    PROTO_VERSION,
    ClientHandshake,
    HostIdentity,
    NonceReplayCache,
    PnpProtocolError,
    ServerHandshake,
    SessionCipher,
    b64_encode,
    decode_delta_payload,
    decode_header,
    derive_session_keys,
    encode_delta_payload,
    encode_header,
    generate_test_vectors,
    make_nonce,
)

VECTORS_PATH = Path(__file__).resolve().parent.parent / "desktop-rust" / "test_vectors" / "pnp1_vectors.json"


def _new_device():
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return priv, b64_encode(pub)


def test_handshake_round_trip_and_encrypted_frames(tmp_path: Path) -> None:
    host = HostIdentity(tmp_path)
    dev_priv, dev_pub_b64 = _new_device()
    c_hs = ClientHandshake("dev-1", dev_priv, host.public_b64())
    s_hs = ServerHandshake(host, NonceReplayCache())

    c_hello = c_hs.create_client_hello()
    s_hello, s_cipher, sid = s_hs.process_client_hello(c_hello, dev_pub_b64)
    c_cipher, c_sid = c_hs.process_server_hello(s_hello)
    assert sid == c_sid

    # Client -> Server JSON (seq 1)
    pkt1 = c_cipher.encrypt(MSG_JSON, b'{"type":"ping","timestamp_ms":1}')
    kind, seq, pt = s_cipher.decrypt(pkt1)
    assert kind == MSG_JSON and seq == 1 and pt == b'{"type":"ping","timestamp_ms":1}'

    # Server -> Client DELTA (seq 1)
    meta = {"seq": 1, "width": 640, "height": 360, "roi_box": [0, 0, 100, 100], "full_frame": True}
    img = b"\xff\xd8\xff\xe0testjpeg\xff\xd9"
    pkt2 = s_cipher.encrypt(MSG_DELTA, encode_delta_payload(meta, img))
    kind2, seq2, pt2 = c_cipher.decrypt(pkt2)
    assert kind2 == MSG_DELTA and seq2 == 1
    out_meta, out_img = decode_delta_payload(pt2)
    assert out_meta == meta and out_img == img


def test_handshake_rejections_tamper_mitm_skew_and_replay(tmp_path: Path) -> None:
    host = HostIdentity(tmp_path)
    mitm_host = HostIdentity(tmp_path / "mitm")
    dev_priv, dev_pub_b64 = _new_device()
    _other_priv, other_pub_b64 = _new_device()
    cache = NonceReplayCache(ttl_sec=120.0)
    s_hs = ServerHandshake(host, cache)

    # Wrong device Ed25519 key fails AND does not poison nonce cache
    c_hs = ClientHandshake("dev-1", dev_priv, host.public_b64())
    hello = c_hs.create_client_hello()
    with pytest.raises(PnpProtocolError, match="signature"):
        s_hs.process_client_hello(hello, other_pub_b64)
    # Same valid ClientHello still succeeds with the right key
    s_hello, _s_cipher, _sid = s_hs.process_client_hello(hello, dev_pub_b64)

    # Replaying identical ClientHello is rejected
    with pytest.raises(PnpProtocolError, match="Replayed"):
        s_hs.process_client_hello(hello, dev_pub_b64)

    # Transcript tamper (timestamp_ms modified) rejected
    c_hs2 = ClientHandshake("dev-1", dev_priv, host.public_b64())
    hello2 = c_hs2.create_client_hello()
    tampered = dict(hello2, timestamp_ms=hello2["timestamp_ms"] + 1)
    with pytest.raises(PnpProtocolError, match="signature"):
        s_hs.process_client_hello(tampered, dev_pub_b64)

    # Expired timestamp (> 60s skew) rejected
    c_hs3 = ClientHandshake("dev-1", dev_priv, host.public_b64())
    old_ts = int(time.time() * 1000) - 65_000
    old_hello = c_hs3.create_client_hello(timestamp_ms=old_ts)
    with pytest.raises(PnpProtocolError, match="clock skew"):
        s_hs.process_client_hello(old_hello, dev_pub_b64)

    # MITM server key swap rejected by client
    c_hs_mitm = ClientHandshake("dev-1", dev_priv, mitm_host.public_b64())
    hello_m = c_hs_mitm.create_client_hello()
    s_hello_real, _sc, _sid = s_hs.process_client_hello(hello_m, dev_pub_b64)
    with pytest.raises(PnpProtocolError, match="signature"):
        c_hs_mitm.process_server_hello(s_hello_real)

    # ServerHello session_id tamper rejected
    tampered_sh = dict(s_hello, session_id="tampered-sid")
    with pytest.raises(PnpProtocolError, match="signature"):
        c_hs.process_server_hello(tampered_sh)

    # Nonce cache TTL expiry
    ttl_cache = NonceReplayCache(ttl_sec=10.0)
    assert ttl_cache.check_and_add(b"a" * 32, now=1.0) is True
    assert ttl_cache.check_and_add(b"a" * 32, now=5.0) is False
    assert ttl_cache.check_and_add(b"a" * 32, now=12.0) is True


def test_aead_tamper_replay_direction_version_and_all_zero_secret() -> None:
    with pytest.raises(PnpProtocolError, match="all-zero"):
        derive_session_keys(b"\x00" * 32, b"\x01" * 32, b"\x02" * 32, "dev", "sid")

    c_key, s_key = derive_session_keys(b"\x11" * 32, b"\x01" * 32, b"\x02" * 32, "dev", "sid")
    assert c_key != s_key and len(c_key) == 32 and len(s_key) == 32

    tx = SessionCipher(c_key, s_key, DIR_C2S, DIR_S2C)
    rx = SessionCipher(s_key, c_key, DIR_S2C, DIR_C2S)

    pkt1 = bytearray(tx.encrypt(MSG_JSON, b'{"ok":true}'))
    pkt2 = tx.encrypt(MSG_JSON, b'{"seq":2}')
    assert len(make_nonce(DIR_C2S, 1)) == 12
    assert decode_header(bytes(pkt1[:HEADER_LEN])) == (1, DIR_C2S, MSG_JSON, 1, 0)

    # Flip AAD flags byte -> tag failure, last_rx_seq MUST stay 0!
    bad_aad = bytearray(pkt1)
    bad_aad[12] ^= 0x01
    with pytest.raises(PnpProtocolError, match="tag"):
        rx.decrypt(bytes(bad_aad))
    assert rx.last_rx_seq == 0

    # Flip ciphertext byte -> tag failure, last_rx_seq stays 0!
    bad_ct = bytearray(pkt1)
    bad_ct[-1] ^= 0x80
    with pytest.raises(PnpProtocolError, match="tag"):
        rx.decrypt(bytes(bad_ct))
    assert rx.last_rx_seq == 0

    # Wrong version byte rejected
    bad_ver = bytearray(pkt1)
    bad_ver[0] = 0x02
    with pytest.raises(PnpProtocolError, match="version"):
        rx.decrypt(bytes(bad_ver))

    # Wrong direction byte rejected
    bad_dir = bytearray(pkt1)
    bad_dir[1] = DIR_S2C
    with pytest.raises(PnpProtocolError, match="direction"):
        rx.decrypt(bytes(bad_dir))

    # Valid pkt1 accepted, then pkt1 replay rejected
    assert rx.decrypt(bytes(pkt1))[1] == 1
    with pytest.raises(PnpProtocolError, match="Replayed"):
        rx.decrypt(bytes(pkt1))

    # Valid pkt2 accepted; out-of-order pkt1 still rejected
    assert rx.decrypt(pkt2)[1] == 2
    with pytest.raises(PnpProtocolError, match="Replayed"):
        rx.decrypt(bytes(pkt1))

    # Malformed delta payload rejected
    with pytest.raises(PnpProtocolError):
        decode_delta_payload(b"\x00\x00\x00\xff{}")


def test_generate_cross_language_test_vectors() -> None:
    vec = generate_test_vectors(VECTORS_PATH)
    assert VECTORS_PATH.is_file()
    loaded = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
    assert loaded == vec
    assert loaded["protocol"] == PROTO_VERSION

    # Self-verify decryption of generated vectors
    c2s_key = bytes.fromhex(loaded["c2s_key_hex"])
    s2c_key = bytes.fromhex(loaded["s2c_key_hex"])
    srv_rx = SessionCipher(s2c_key, c2s_key, DIR_S2C, DIR_C2S)
    cli_rx = SessionCipher(c2s_key, s2c_key, DIR_C2S, DIR_S2C)

    k1, seq1, pt1 = srv_rx.decrypt(bytes.fromhex(loaded["json_frame"]["packet_hex"]))
    assert k1 == MSG_JSON and seq1 == 1
    assert pt1.decode("utf-8") == loaded["json_frame"]["plaintext_utf8"]

    k2, seq2, pt2 = cli_rx.decrypt(bytes.fromhex(loaded["delta_frame"]["packet_hex"]))
    assert k2 == MSG_DELTA and seq2 == 1
    assert pt2 == bytes.fromhex(loaded["delta_frame"]["payload_hex"])
    meta, img = decode_delta_payload(pt2)
    assert meta == loaded["delta_frame"]["meta"]
    assert img == bytes.fromhex(loaded["delta_frame"]["image_bytes_hex"])
