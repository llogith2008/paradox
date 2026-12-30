"""Tests for AuthStore, LoginRateLimiter, TOTP 2FA, token rotation, device pairing, and dual-auth middleware."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import stat
from pathlib import Path

import pyotp
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from paradox.server.app import create_app
from paradox.server.auth import AuthStore, LoginRateLimiter
from paradox.server.node_crypto import b64url_decode_no_pad, b64url_encode_no_pad

STRONG_PW = "CorrectHorseBatteryStaple!2026"


def _gen_ed25519_pub_b64() -> str:
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(pub).decode("ascii")


def _new_app(tmp_path: Path):
    return create_app(
        db_path=tmp_path / "memory.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )


def test_key_files_permissions_and_shared_host_identity(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    store = AuthStore(db_path=data_dir / "memory.db", data_dir=data_dir)
    master = data_dir / "auth_master.key"
    host_key = data_dir / "node_host_ed25519.key"
    assert master.exists() and len(master.read_bytes()) == 32
    assert host_key.exists() and len(host_key.read_bytes()) == 32
    assert stat.S_IMODE(os.stat(master).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(host_key).st_mode) == 0o600

    # Reload reuses identical keys and fingerprint
    store2 = AuthStore(db_path=data_dir / "memory.db", data_dir=data_dir)
    assert store2.host_identity.public_b64() == store.host_identity.public_b64()
    assert store2.host_identity.fingerprint() == store.host_identity.fingerprint()


def test_rate_limiter_sliding_window() -> None:
    rl = LoginRateLimiter(max_attempts=5, window_sec=60.0)
    for i in range(5):
        allowed, retry = rl.check("10.0.0.1", "/api/auth/login", now=100.0 + i)
        assert allowed is True and retry == 0
    allowed, retry = rl.check("10.0.0.1", "/api/auth/login", now=110.0)
    assert allowed is False and 1 <= retry <= 60
    # Different IP is unaffected
    allowed_other, _ = rl.check("10.0.0.2", "/api/auth/login", now=110.0)
    assert allowed_other is True
    # After oldest attempt expires (> 160.0)
    allowed_after, _ = rl.check("10.0.0.1", "/api/auth/login", now=161.0)
    assert allowed_after is True


def test_bootstrap_login_token_verify_refresh_reuse_and_logout(tmp_path: Path) -> None:
    store = AuthStore(db_path=tmp_path / "memory.db", data_dir=tmp_path)

    with pytest.raises(ValueError, match="12"):
        store.bootstrap_owner("logith", "short")

    boot = store.bootstrap_owner("logith", STRONG_PW, client_ip="127.0.0.1")
    assert boot["bootstrapped"] is True
    with pytest.raises(ValueError, match="already bootstrapped"):
        store.bootstrap_owner("logith", STRONG_PW)

    with pytest.raises(PermissionError):
        store.login("logith", "WrongPassword123!")
    with pytest.raises(PermissionError):
        store.login("otheruser", STRONG_PW)

    login = store.login("logith", STRONG_PW, device_label="laptop", client_ip="127.0.0.1")
    tok = login["access_token"]
    ref1 = login["refresh_token"]
    assert tok.startswith("p1.") and len(tok.split(".")) == 3
    assert login["expires_in"] == 900

    claims = store.verify_access_token(tok)
    assert claims is not None and claims["sub"] == "logith" and claims["typ"] == "access"

    # Tampered signature rejected
    parts = tok.split(".")
    bad_sig_tok = f"{parts[0]}.{parts[1]}.{parts[2][:-2]}AA"
    assert store.verify_access_token(bad_sig_tok) is None

    # Wrong typ rejected even with valid signature
    bad_claims = dict(claims, typ="refresh")
    bad_payload = b64url_encode_no_pad(json.dumps(bad_claims, separators=(",", ":")).encode())
    bad_sig = b64url_encode_no_pad(store.host_identity.sign(f"p1.{bad_payload}".encode()))
    assert store.verify_access_token(f"p1.{bad_payload}.{bad_sig}") is None

    # Expired token rejected
    assert store.verify_access_token(tok, now=claims["exp"] + 1) is None

    # Rotate refresh token
    rot = store.refresh(ref1, client_ip="127.0.0.1")
    ref2 = rot["refresh_token"]
    assert ref2 != ref1
    assert store.verify_access_token(rot["access_token"]) is not None

    # Reusing already-rotated ref1 revokes ENTIRE session (including ref2 and access tokens!)
    with pytest.raises(PermissionError, match="reuse"):
        store.refresh(ref1, client_ip="127.0.0.1")
    assert store.verify_access_token(rot["access_token"]) is None
    with pytest.raises(PermissionError):
        store.refresh(ref2, client_ip="127.0.0.1")

    audit = store.list_audit_log()
    assert any(e["event"] == "refresh_reuse_detected" for e in audit)
    # Secrets never present in audit log or DB
    dump = json.dumps(audit)
    assert STRONG_PW not in dump and ref1 not in dump and ref2 not in dump and tok not in dump

    # Logout revokes new session immediately
    login2 = store.login("logith", STRONG_PW)
    assert store.verify_access_token(login2["access_token"]) is not None
    assert store.logout(login2["session_id"]) is True
    assert store.verify_access_token(login2["access_token"]) is None


def test_totp_lifecycle_and_encrypted_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_now = [1_767_000_010.0]
    monkeypatch.setattr("paradox.server.auth.time.time", lambda: fake_now[0])

    db_path = tmp_path / "memory.db"
    store = AuthStore(db_path=db_path, data_dir=tmp_path)
    store.bootstrap_owner("logith", STRONG_PW)

    setup = store.setup_totp("logith")
    secret = setup["secret"]
    assert setup["otpauth_uri"].startswith("otpauth://totp/")
    assert setup["totp_enabled"] is False

    # Plaintext TOTP secret MUST NOT appear in SQLite
    raw_db = db_path.read_bytes()
    assert secret.encode("utf-8") not in raw_db
    assert STRONG_PW.encode("utf-8") not in raw_db

    # Bad code fails enable
    with pytest.raises(PermissionError):
        store.enable_totp("logith", "000000")

    totp = pyotp.TOTP(secret)
    code_enable = totp.at(int(fake_now[0]))
    en = store.enable_totp("logith", code_enable)
    assert en["totp_enabled"] is True

    # Replaying the exact same step code on login MUST be rejected
    with pytest.raises(PermissionError):
        store.login("logith", STRONG_PW, totp_code=code_enable)

    # Missing or wrong TOTP rejected on login
    with pytest.raises(PermissionError):
        store.login("logith", STRONG_PW)
    with pytest.raises(PermissionError):
        store.login("logith", STRONG_PW, totp_code="000000")

    # Advance to next 30s step for login
    fake_now[0] += 30.0
    code_login = totp.at(int(fake_now[0]))
    ok = store.login("logith", STRONG_PW, totp_code=code_login)
    assert ok["totp_enabled"] is True

    # Advance to next 30s step for disable
    fake_now[0] += 30.0
    code_disable = totp.at(int(fake_now[0]))
    # Disable requires valid password + code
    with pytest.raises(PermissionError):
        store.disable_totp("logith", "wrong-password-123", code_disable)
    with pytest.raises(PermissionError):
        store.disable_totp("logith", STRONG_PW, "000000")
    dis = store.disable_totp("logith", STRONG_PW, code_disable)
    assert dis["totp_enabled"] is False

    # Can log in without TOTP again
    assert store.login("logith", STRONG_PW)["totp_enabled"] is False


def test_rest_auth_endpoints_rate_limit_pairing_and_dual_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARADOX_API_TOKEN", raising=False)
    monkeypatch.setenv("PARADOX_AUTH_ALLOW_LOCALHOST", "1")
    app = _new_app(tmp_path)

    with TestClient(app) as client:
        # Unbootstrapped: health + server-key public + general API works for localhost compat
        assert client.get("/api/health").status_code == 200
        sk = client.get("/api/auth/server-key")
        assert sk.status_code == 200
        assert sk.json()["protocol"] == "pnp/1"
        assert sk.json()["bootstrapped"] is False
        assert client.get("/api/nodes").status_code == 200  # backward compat when unbootstrapped

        # Bootstrap from loopback works once, second returns 409
        r_boot = client.post("/api/auth/bootstrap", json={"username": "owner", "password": STRONG_PW})
        assert r_boot.status_code == 200
        r_boot2 = client.post("/api/auth/bootstrap", json={"username": "owner", "password": STRONG_PW})
        assert r_boot2.status_code == 409

    # Fresh client (no cookie): strict auth paths reject silent localhost bypass!
    with TestClient(app) as anon:
        for path in ("/api/devices", "/api/nodes", "/api/auth/audit"):
            assert anon.get(path).status_code == 401
        assert anon.post("/api/auth/totp/setup").status_code == 401
        assert anon.post("/api/auth/logout").status_code == 401
        # General endpoint still works on localhost when PARADOX_AUTH_ALLOW_LOCALHOST=1
        assert anon.get("/api/models").status_code == 200

        # Rate limiting on /api/auth/login: 5 attempts allowed, 6th returns 429 with Retry-After
        for _ in range(5):
            resp = anon.post("/api/auth/login", json={"username": "owner", "password": "BadPassword123!"})
            assert resp.status_code == 401
        rl_resp = anon.post("/api/auth/login", json={"username": "owner", "password": STRONG_PW})
        assert rl_resp.status_code == 429
        assert int(rl_resp.headers["Retry-After"]) >= 1

    # Remote unauth bootstrap blocked with 403; with PARADOX_API_TOKEN allowed
    app2 = _new_app(tmp_path / "remote")
    monkeypatch.setenv("PARADOX_API_TOKEN", "test-static-api-token-999")
    with TestClient(app2, client=("203.0.113.10", 54321)) as remote:
        assert remote.post("/api/auth/bootstrap", json={"username": "owner", "password": STRONG_PW}).status_code == 403
        ok_boot = remote.post(
            "/api/auth/bootstrap",
            json={"username": "owner", "password": STRONG_PW},
            headers={"Authorization": "Bearer test-static-api-token-999"},
        )
        assert ok_boot.status_code == 200

    # Pair device + invalid key + duplicate key + list + revoke + logout
    with TestClient(app2) as authed:
        login_r = authed.post("/api/auth/login", json={"username": "owner", "password": STRONG_PW})
        assert login_r.status_code == 200
        access = login_r.json()["access_token"]
        hdrs = {"Authorization": f"Bearer {access}"}

        # Invalid base64 / wrong length rejected
        assert authed.post(
            "/api/devices/pair",
            json={"device_name": "Bad", "os": "linux", "arch": "x86_64", "ed25519_pub_b64": base64.b64encode(b"short").decode()},
            headers=hdrs,
        ).status_code == 400

        pub_b64 = _gen_ed25519_pub_b64()
        pair_r = authed.post(
            "/api/devices/pair",
            json={
                "device_name": "Workstation",
                "os": "linux",
                "arch": "x86_64",
                "ed25519_pub_b64": pub_b64,
                "capabilities": ["screen", "input"],
            },
            headers=hdrs,
        )
        assert pair_r.status_code == 200
        dev = pair_r.json()
        assert dev["ws_path"] == "/ws/node"
        assert dev["server_ed25519_pub_b64"] == authed.get("/api/auth/server-key").json()["server_ed25519_pub_b64"]

        # Duplicate public key rejected
        assert authed.post(
            "/api/devices/pair",
            json={"device_name": "Dup", "os": "linux", "arch": "x86_64", "ed25519_pub_b64": pub_b64},
            headers=hdrs,
        ).status_code == 400

        devs = authed.get("/api/devices", headers=hdrs).json()["devices"]
        assert len(devs) == 1 and devs[0]["device_id"] == dev["device_id"] and devs[0]["revoked"] is False

        rev = authed.post(f"/api/devices/{dev['device_id']}/revoke", headers=hdrs)
        assert rev.status_code == 200 and rev.json()["revoked"] is True

        audit_entries = authed.get("/api/auth/audit", headers=hdrs).json()["entries"]
        assert len(audit_entries) >= 3
        audit_text = json.dumps(audit_entries)
        assert STRONG_PW not in audit_text and access not in audit_text

        # PARADOX_API_TOKEN also accepted on strict paths
        assert authed.get("/api/nodes", headers={"Authorization": "Bearer test-static-api-token-999"}).status_code == 200

        # Logout revokes token
        assert authed.post("/api/auth/logout", headers=hdrs).status_code == 200
        assert authed.get("/api/devices", headers=hdrs).status_code == 401
