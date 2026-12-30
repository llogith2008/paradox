"""Owner authentication, TOTP 2FA, Ed25519 access tokens, and device pairing store."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from paradox.server.node_crypto import (
    PROTO_VERSION,
    HostIdentity,
    PnpProtocolError,
    b64_decode_exact,
    b64_encode,
    b64url_decode_no_pad,
    b64url_encode_no_pad,
    key_fingerprint,
    write_secret_file,
)

MASTER_KEY_FILENAME = "auth_master.key"
ACCESS_TOKEN_TTL_SEC = 900  # 15 minutes
REFRESH_TOKEN_TTL_SEC = 7 * 86_400  # 7 days
MIN_PASSWORD_LEN = 12
_TOTP_AAD = b"paradox-totp-secret-v1"
_TOKEN_PREFIX = "p1"
_B64URL_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ROTATED_RETENTION_SEC = 14 * 86_400
_RATE_LIMIT_PRUNE_THRESHOLD = 1024
_RATE_LIMIT_MAX_KEYS = 4096


def _hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _now_s() -> int:
    return int(time.time())


class LoginRateLimiter:
    """In-memory sliding-window rate limiter keyed by (client_ip, route)."""

    def __init__(self, max_attempts: int = 5, window_sec: float = 60.0) -> None:
        self.max_attempts = int(max_attempts)
        self.window_sec = float(window_sec)
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], list[float]] = {}

    def check(
        self,
        client_ip: str,
        route: str = "/api/auth/login",
        *,
        consume: bool = True,
        now: float | None = None,
    ) -> tuple[bool, int]:
        """Return (allowed, retry_after_s) using a sliding window."""
        ts = time.monotonic() if now is None else float(now)
        key = (client_ip or "unknown", route)
        cutoff = ts - self.window_sec
        with self._lock:
            if len(self._buckets) > _RATE_LIMIT_PRUNE_THRESHOLD:
                for bkey in list(self._buckets):
                    kept = [t for t in self._buckets[bkey] if t > cutoff]
                    if kept:
                        self._buckets[bkey] = kept
                    else:
                        del self._buckets[bkey]
            if key not in self._buckets and len(self._buckets) >= _RATE_LIMIT_MAX_KEYS:
                overflow = (len(self._buckets) - _RATE_LIMIT_MAX_KEYS) + 1
                oldest_keys = sorted(
                    self._buckets.items(),
                    key=lambda kv: kv[1][-1] if kv[1] else 0.0,
                )[:overflow]
                for old_key, _ in oldest_keys:
                    self._buckets.pop(old_key, None)

            hits = [t for t in self._buckets.get(key, []) if t > cutoff]
            if len(hits) >= self.max_attempts:
                retry_after = max(1, math.ceil(self.window_sec - (ts - hits[0])))
                self._buckets[key] = hits
                return False, retry_after
            if consume:
                hits.append(ts)
            if hits:
                self._buckets[key] = hits
            else:
                self._buckets.pop(key, None)
            return True, 0

    def reset(self, client_ip: str | None = None, route: str | None = None) -> None:
        with self._lock:
            if client_ip is None and route is None:
                self._buckets.clear()
                return
            for key in list(self._buckets):
                if (client_ip is None or key[0] == client_ip) and (route is None or key[1] == route):
                    del self._buckets[key]


class AuthStore:
    """SQLite-backed single-owner auth, session rotation, TOTP, and paired-device store."""

    def __init__(self, db_path: Path, data_dir: Path) -> None:
        self.db_path = Path(db_path)
        self.data_dir = Path(data_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._chmod_db_files()
        self._lock = threading.RLock()
        self._ph = PasswordHasher()
        self._master_key = self._load_or_create_master_key()
        self._master_aead = ChaCha20Poly1305(self._master_key)
        self.host_identity = HostIdentity(self.data_dir)
        self._init_schema()
        self._chmod_db_files()

    def _chmod_db_files(self) -> None:
        if os.name != "posix":
            return
        for candidate in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            if candidate.exists():
                try:
                    if (os.stat(candidate).st_mode & 0o777) != 0o600:
                        os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _load_or_create_master_key(self) -> bytes:
        path = self.data_dir / MASTER_KEY_FILENAME
        if path.exists():
            try:
                if (os.stat(path).st_mode & 0o777) != 0o600:
                    os.chmod(path, 0o600)
            except OSError:
                pass
            key = path.read_bytes()
            if len(key) != 32:
                raise ValueError(f"Auth master key at {path} has invalid length ({len(key)}).")
            return key
        key = os.urandom(32)
        write_secret_file(path, key)
        return key

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS owner_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    totp_secret_enc TEXT,
                    totp_enabled INTEGER NOT NULL DEFAULT 0,
                    totp_last_used_step INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    refresh_hash TEXT NOT NULL UNIQUE,
                    device_label TEXT NOT NULL DEFAULT '',
                    client_ip TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS auth_sessions_rotated (
                    refresh_hash TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    rotated_at INTEGER NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES auth_sessions(session_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS paired_devices (
                    device_id TEXT PRIMARY KEY,
                    device_name TEXT NOT NULL,
                    os TEXT NOT NULL,
                    arch TEXT NOT NULL,
                    ed25519_pub_b64 TEXT NOT NULL UNIQUE,
                    capabilities_json TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL,
                    last_seen_at INTEGER,
                    revoked_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS auth_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    client_ip TEXT NOT NULL DEFAULT '',
                    timestamp INTEGER NOT NULL
                );
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(owner_account)").fetchall()}
            if "totp_last_used_step" not in cols:
                conn.execute(
                    "ALTER TABLE owner_account ADD COLUMN totp_last_used_step INTEGER NOT NULL DEFAULT 0"
                )
            conn.commit()

    def _audit(
        self,
        conn: sqlite3.Connection,
        event: str,
        actor: str,
        detail: str = "",
        client_ip: str = "",
    ) -> None:
        conn.execute(
            "INSERT INTO auth_audit_log (event, actor, detail, client_ip, timestamp) VALUES (?, ?, ?, ?, ?)",
            (str(event)[:64], str(actor)[:128], str(detail)[:240], str(client_ip)[:64], _now_s()),
        )

    def _encrypt_secret(self, plaintext: str) -> str:
        nonce = os.urandom(12)
        ct = self._master_aead.encrypt(nonce, plaintext.encode("utf-8"), _TOTP_AAD)
        return b64_encode(nonce + ct)

    def _decrypt_secret(self, encoded: str) -> str:
        try:
            blob = base64.b64decode(encoded.encode("ascii"), validate=True)
        except Exception as exc:
            raise ValueError("Corrupt encrypted TOTP secret.") from exc
        if len(blob) < 12 + 16:
            raise ValueError("Corrupt encrypted TOTP secret.")
        try:
            pt = self._master_aead.decrypt(blob[:12], blob[12:], _TOTP_AAD)
        except InvalidTag as exc:
            raise ValueError("Failed to decrypt TOTP secret.") from exc
        return pt.decode("utf-8")

    def _issue_access_token(self, username: str, session_id: str, *, now: int | None = None) -> str:
        iat = _now_s() if now is None else int(now)
        claims = {
            "sub": username,
            "sid": session_id,
            "typ": "access",
            "iat": iat,
            "exp": iat + ACCESS_TOKEN_TTL_SEC,
        }
        payload_b64 = b64url_encode_no_pad(
            json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signing_input = f"{_TOKEN_PREFIX}.{payload_b64}".encode("ascii")
        sig_b64 = b64url_encode_no_pad(self.host_identity.sign(signing_input))
        return f"{_TOKEN_PREFIX}.{payload_b64}.{sig_b64}"

    def is_bootstrapped(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM owner_account WHERE id = 1").fetchone()
            return row is not None

    def get_owner_summary(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT username, totp_enabled, created_at, updated_at FROM owner_account WHERE id = 1"
            ).fetchone()
            if row is None:
                return None
            return {
                "username": row["username"],
                "totp_enabled": bool(row["totp_enabled"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def server_key_info(self) -> dict[str, Any]:
        owner = self.get_owner_summary()
        return {
            "protocol": PROTO_VERSION,
            "server_ed25519_pub_b64": self.host_identity.public_b64(),
            "fingerprint": self.host_identity.fingerprint(),
            "bootstrapped": owner is not None,
            "totp_enabled": bool(owner["totp_enabled"]) if owner else False,
        }

    def bootstrap_owner(self, username: str, password: str, client_ip: str = "") -> dict[str, Any]:
        clean_user = (username or "").strip()
        if not clean_user or len(clean_user) > 64:
            raise ValueError("Username must be between 1 and 64 characters.")
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
            raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters long.")

        pw_hash = self._ph.hash(password)
        now = _now_s()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT 1 FROM owner_account WHERE id = 1").fetchone()
            if existing is not None:
                raise ValueError("Owner account is already bootstrapped.")
            conn.execute(
                """
                INSERT INTO owner_account (id, username, password_hash, totp_secret_enc, totp_enabled, created_at, updated_at)
                VALUES (1, ?, ?, NULL, 0, ?, ?)
                """,
                (clean_user, pw_hash, now, now),
            )
            self._audit(conn, "owner_bootstrapped", clean_user, "Initial owner account created", client_ip)
            conn.commit()

        return {
            "username": clean_user,
            "bootstrapped": True,
            "totp_enabled": False,
            "server_ed25519_pub_b64": self.host_identity.public_b64(),
            "fingerprint": self.host_identity.fingerprint(),
        }

    def _verify_password_row(self, conn: sqlite3.Connection, row: sqlite3.Row, password: str) -> bool:
        try:
            ok = self._ph.verify(row["password_hash"], password)
        except (VerifyMismatchError, InvalidHashError, VerificationError):
            return False
        if ok and self._ph.check_needs_rehash(row["password_hash"]):
            conn.execute(
                "UPDATE owner_account SET password_hash = ?, updated_at = ? WHERE id = 1",
                (self._ph.hash(password), _now_s()),
            )
        return ok

    def _verify_totp_step(self, secret: str, code: str, last_used_step: int) -> tuple[int | None, bool]:
        """Verify TOTP code across [-1, 0, +1] steps with constant-time compare and replay rejection.

        Returns (matched_step, was_replayed).
        """
        clean = (code or "").strip()
        if not clean or not clean.isascii() or not clean.isdigit():
            return None, False
        totp = pyotp.TOTP(secret)
        current_step = int(time.time() // 30)
        matched_step: int | None = None
        for offset in (-1, 0, 1):
            cand_step = current_step + offset
            expected = totp.at(cand_step * 30)
            if hmac.compare_digest(clean, expected):
                matched_step = cand_step
        if matched_step is None:
            return None, False
        if matched_step <= int(last_used_step or 0):
            return None, True
        return matched_step, False

    def login(
        self,
        username: str,
        password: str,
        totp_code: str = "",
        device_label: str = "",
        client_ip: str = "",
    ) -> dict[str, Any]:
        clean_user = (username or "").strip()
        if not clean_user or not isinstance(password, str) or not password:
            raise PermissionError("Invalid credentials.")

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM owner_account WHERE id = 1").fetchone()
            if row is None:
                self._audit(conn, "login_failed", clean_user, "Not bootstrapped", client_ip)
                conn.commit()
                raise PermissionError("Owner account is not bootstrapped.")

            user_ok = hmac.compare_digest(clean_user, str(row["username"]))
            pw_ok = self._verify_password_row(conn, row, password)
            if not (user_ok and pw_ok):
                self._audit(conn, "login_failed", clean_user, "Bad username or password", client_ip)
                conn.commit()
                raise PermissionError("Invalid credentials.")

            totp_enabled = bool(row["totp_enabled"])
            if totp_enabled:
                enc = row["totp_secret_enc"]
                clean_code = (totp_code or "").strip()
                if not enc or not clean_code:
                    self._audit(conn, "login_failed", clean_user, "Missing TOTP code", client_ip)
                    conn.commit()
                    raise PermissionError("TOTP code required.")
                secret = self._decrypt_secret(enc)
                matched_step, replayed = self._verify_totp_step(
                    secret, clean_code, int(row["totp_last_used_step"] or 0)
                )
                if matched_step is None:
                    detail = "Replayed TOTP code" if replayed else "Invalid TOTP code"
                    self._audit(conn, "login_failed", clean_user, detail, client_ip)
                    conn.commit()
                    raise PermissionError("Invalid TOTP code.")
                cur = conn.execute(
                    "UPDATE owner_account SET totp_last_used_step = ? WHERE id = 1 AND totp_last_used_step < ?",
                    (matched_step, matched_step),
                )
                if cur.rowcount != 1:
                    self._audit(conn, "login_failed", clean_user, "Replayed TOTP code", client_ip)
                    conn.commit()
                    raise PermissionError("Invalid TOTP code.")

            session_id = str(uuid.uuid4())
            refresh_token = secrets.token_urlsafe(32)
            refresh_hash = _hash_refresh_token(refresh_token)
            now = _now_s()
            conn.execute(
                """
                INSERT INTO auth_sessions (session_id, username, refresh_hash, device_label, client_ip, created_at, expires_at, revoked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    session_id,
                    row["username"],
                    refresh_hash,
                    str(device_label or "")[:120],
                    str(client_ip or "")[:64],
                    now,
                    now + REFRESH_TOKEN_TTL_SEC,
                ),
            )
            self._audit(conn, "login_succeeded", row["username"], f"sid={session_id}", client_ip)
            conn.commit()

        access_token = self._issue_access_token(row["username"], session_id, now=now)
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "session_id": session_id,
            "username": row["username"],
            "totp_enabled": totp_enabled,
        }

    def verify_access_token(self, token: str, *, now: int | None = None) -> dict[str, Any] | None:
        """Verify p1.* Ed25519 signature, typ, exp, and active unrevoked SQLite session."""
        if not isinstance(token, str) or not token:
            return None
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _TOKEN_PREFIX:
            return None
        if not _B64URL_SEGMENT_RE.fullmatch(parts[1]) or not _B64URL_SEGMENT_RE.fullmatch(parts[2]):
            return None
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        try:
            sig = b64url_decode_no_pad(parts[2])
            if len(sig) != 64 or not self.host_identity.verify(signing_input, sig):
                return None
            claims = json.loads(b64url_decode_no_pad(parts[1]).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(claims, dict):
            return None
        if claims.get("typ") != "access":
            return None
        sid = claims.get("sid")
        sub = claims.get("sub")
        exp = claims.get("exp")
        iat = claims.get("iat")
        if (
            not isinstance(sid, str)
            or not sid
            or not isinstance(sub, str)
            or not sub
            or isinstance(exp, bool)
            or not isinstance(exp, int)
            or isinstance(iat, bool)
            or not isinstance(iat, int)
        ):
            return None
        cur = _now_s() if now is None else int(now)
        if exp <= cur or iat > cur + 60:
            return None

        with self._connect() as conn:
            row = conn.execute(
                "SELECT username, expires_at, revoked_at FROM auth_sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                return None
            if row["revoked_at"] is not None or int(row["expires_at"]) <= cur:
                return None
            if not hmac.compare_digest(str(row["username"]), sub):
                return None
        return claims

    def refresh(self, refresh_token: str, client_ip: str = "") -> dict[str, Any]:
        """Rotate refresh token; revoke entire session immediately on reuse."""
        if not isinstance(refresh_token, str) or not refresh_token.strip():
            raise PermissionError("Invalid refresh token.")
        presented_hash = _hash_refresh_token(refresh_token.strip())
        now = _now_s()

        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                DELETE FROM auth_sessions_rotated
                WHERE refresh_hash IN (
                    SELECT refresh_hash FROM auth_sessions_rotated
                    WHERE rotated_at < ?
                    LIMIT 200
                )
                """,
                (now - _ROTATED_RETENTION_SEC,),
            )
            row = conn.execute(
                "SELECT * FROM auth_sessions WHERE refresh_hash = ?",
                (presented_hash,),
            ).fetchone()
            if row is not None:
                sid = str(row["session_id"])
                username = str(row["username"])
                if row["revoked_at"] is not None or int(row["expires_at"]) <= now:
                    self._audit(conn, "refresh_failed", username, f"revoked_or_expired sid={sid}", client_ip)
                    conn.commit()
                    raise PermissionError("Session expired or revoked.")

                new_refresh = secrets.token_urlsafe(32)
                new_hash = _hash_refresh_token(new_refresh)
                conn.execute(
                    "INSERT OR REPLACE INTO auth_sessions_rotated (refresh_hash, session_id, rotated_at) VALUES (?, ?, ?)",
                    (presented_hash, sid, now),
                )
                conn.execute(
                    "UPDATE auth_sessions SET refresh_hash = ?, expires_at = ? WHERE session_id = ?",
                    (new_hash, now + REFRESH_TOKEN_TTL_SEC, sid),
                )
                owner = conn.execute("SELECT totp_enabled FROM owner_account WHERE id = 1").fetchone()
                totp_enabled = bool(owner["totp_enabled"]) if owner else False
                self._audit(conn, "token_refreshed", username, f"sid={sid}", client_ip)
                conn.commit()
                return {
                    "access_token": self._issue_access_token(username, sid, now=now),
                    "refresh_token": new_refresh,
                    "expires_in": ACCESS_TOKEN_TTL_SEC,
                    "session_id": sid,
                    "username": username,
                    "totp_enabled": totp_enabled,
                }

            rotated = conn.execute(
                "SELECT session_id FROM auth_sessions_rotated WHERE refresh_hash = ?",
                (presented_hash,),
            ).fetchone()
            if rotated is not None:
                sid = str(rotated["session_id"])
                conn.execute(
                    "UPDATE auth_sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
                    (now, sid),
                )
                sess = conn.execute("SELECT username FROM auth_sessions WHERE session_id = ?", (sid,)).fetchone()
                actor = str(sess["username"]) if sess else "unknown"
                self._audit(conn, "refresh_reuse_detected", actor, f"session_revoked sid={sid}", client_ip)
                conn.commit()
                raise PermissionError("Refresh token reuse detected; session revoked.")

            self._audit(conn, "refresh_reuse_detected", "unknown", "unknown_refresh_token", client_ip)
            conn.commit()
            raise PermissionError("Invalid refresh token.")

    def logout(self, session_id: str, client_ip: str = "") -> bool:
        if not session_id:
            return False
        now = _now_s()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT username, revoked_at FROM auth_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                return False
            if row["revoked_at"] is None:
                conn.execute("UPDATE auth_sessions SET revoked_at = ? WHERE session_id = ?", (now, session_id))
            self._audit(conn, "logout", str(row["username"]), f"sid={session_id}", client_ip)
            conn.commit()
            return True

    def setup_totp(self, username: str, client_ip: str = "") -> dict[str, Any]:
        now = _now_s()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT username, totp_enabled FROM owner_account WHERE id = 1"
            ).fetchone()
            if row is None or not hmac.compare_digest(str(row["username"]), str(username)):
                raise PermissionError("Owner account not found.")
            if bool(row["totp_enabled"]):
                raise ValueError("TOTP is already enabled; disable it with password and current code first.")
            secret = pyotp.random_base32()
            enc = self._encrypt_secret(secret)
            conn.execute(
                "UPDATE owner_account SET totp_secret_enc = ?, totp_enabled = 0, totp_last_used_step = 0, updated_at = ? WHERE id = 1",
                (enc, now),
            )
            self._audit(conn, "totp_setup_started", str(row["username"]), "Pending verification", client_ip)
            conn.commit()
        uri = pyotp.TOTP(secret).provisioning_uri(name=str(row["username"]), issuer_name="PARADOX")
        return {
            "secret": secret,
            "otpauth_uri": uri,
            "totp_enabled": False,
        }

    def enable_totp(self, username: str, code: str, client_ip: str = "") -> dict[str, Any]:
        clean_code = (code or "").strip()
        if not clean_code:
            raise ValueError("TOTP verification code is required.")
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT username, totp_secret_enc, totp_last_used_step FROM owner_account WHERE id = 1"
            ).fetchone()
            if row is None or not hmac.compare_digest(str(row["username"]), str(username)):
                raise PermissionError("Owner account not found.")
            if not row["totp_secret_enc"]:
                raise ValueError("TOTP setup has not been initiated.")
            secret = self._decrypt_secret(row["totp_secret_enc"])
            matched_step, replayed = self._verify_totp_step(
                secret, clean_code, int(row["totp_last_used_step"] or 0)
            )
            if matched_step is None:
                detail = "Replayed TOTP code" if replayed else "Invalid TOTP code"
                self._audit(conn, "totp_enable_failed", str(row["username"]), detail, client_ip)
                conn.commit()
                raise PermissionError("Invalid TOTP code.")
            cur = conn.execute(
                "UPDATE owner_account SET totp_enabled = 1, totp_last_used_step = ?, updated_at = ? WHERE id = 1 AND totp_last_used_step < ?",
                (matched_step, _now_s(), matched_step),
            )
            if cur.rowcount != 1:
                self._audit(conn, "totp_enable_failed", str(row["username"]), "Replayed TOTP code", client_ip)
                conn.commit()
                raise PermissionError("Invalid TOTP code.")
            self._audit(conn, "totp_enabled", str(row["username"]), "2FA enabled", client_ip)
            conn.commit()
        return {"ok": True, "totp_enabled": True}

    def disable_totp(self, username: str, password: str, code: str, client_ip: str = "") -> dict[str, Any]:
        clean_code = (code or "").strip()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM owner_account WHERE id = 1").fetchone()
            if row is None or not hmac.compare_digest(str(row["username"]), str(username)):
                raise PermissionError("Owner account not found.")
            if not self._verify_password_row(conn, row, password):
                self._audit(conn, "totp_disable_failed", str(row["username"]), "Bad password", client_ip)
                conn.commit()
                raise PermissionError("Invalid password.")
            if not row["totp_enabled"] or not row["totp_secret_enc"]:
                raise ValueError("TOTP is not currently enabled.")
            secret = self._decrypt_secret(row["totp_secret_enc"])
            matched_step, replayed = self._verify_totp_step(
                secret, clean_code, int(row["totp_last_used_step"] or 0)
            )
            if matched_step is None:
                detail = "Replayed TOTP code" if replayed else "Invalid TOTP code"
                self._audit(conn, "totp_disable_failed", str(row["username"]), detail, client_ip)
                conn.commit()
                raise PermissionError("Invalid TOTP code.")
            cur = conn.execute(
                "UPDATE owner_account SET totp_secret_enc = NULL, totp_enabled = 0, totp_last_used_step = 0, updated_at = ? WHERE id = 1 AND totp_last_used_step < ?",
                (_now_s(), matched_step),
            )
            if cur.rowcount != 1:
                self._audit(conn, "totp_disable_failed", str(row["username"]), "Replayed TOTP code", client_ip)
                conn.commit()
                raise PermissionError("Invalid TOTP code.")
            self._audit(conn, "totp_disabled", str(row["username"]), "2FA disabled", client_ip)
            conn.commit()
        return {"ok": True, "totp_enabled": False}

    def _row_to_device(self, row: sqlite3.Row) -> dict[str, Any]:
        raw_pub = b64_decode_exact(row["ed25519_pub_b64"], 32, "ed25519_pub_b64")
        try:
            caps = json.loads(row["capabilities_json"] or "[]")
            if not isinstance(caps, list):
                caps = []
        except json.JSONDecodeError:
            caps = []
        return {
            "device_id": row["device_id"],
            "device_name": row["device_name"],
            "os": row["os"],
            "arch": row["arch"],
            "ed25519_pub_b64": row["ed25519_pub_b64"],
            "fingerprint": key_fingerprint(raw_pub),
            "capabilities": caps,
            "created_at": row["created_at"],
            "last_seen_at": row["last_seen_at"],
            "revoked_at": row["revoked_at"],
            "revoked": row["revoked_at"] is not None,
        }

    def pair_device(
        self,
        device_name: str,
        os_name: str,
        arch: str,
        ed25519_pub_b64: str,
        capabilities: list[str] | None = None,
        client_ip: str = "",
    ) -> dict[str, Any]:
        clean_name = (device_name or "").strip()[:120]
        if not clean_name:
            raise ValueError("device_name is required.")
        try:
            raw_pub = b64_decode_exact(ed25519_pub_b64, 32, "ed25519_pub_b64")
        except PnpProtocolError as exc:
            raise ValueError(str(exc)) from exc
        canonical_pub_b64 = b64_encode(raw_pub)
        clean_caps = [str(c)[:64] for c in (capabilities or [])][:64]
        clean_os = str(os_name or "unknown")[:64]
        clean_arch = str(arch or "unknown")[:32]
        now = _now_s()

        with self._lock, self._connect() as conn:
            # Reject if another device name already owns this public key.
            key_owner = conn.execute(
                "SELECT device_id, device_name, os, arch, revoked_at FROM paired_devices WHERE ed25519_pub_b64 = ?",
                (canonical_pub_b64,),
            ).fetchone()
            if key_owner is not None:
                same_host = (
                    str(key_owner["device_name"]) == clean_name
                    and str(key_owner["os"]) == clean_os
                    and str(key_owner["arch"]) == clean_arch
                    and key_owner["revoked_at"] is None
                )
                if not same_host:
                    raise ValueError("Device public key is already paired.")
                device_id = str(key_owner["device_id"])
                conn.execute(
                    "UPDATE paired_devices SET capabilities_json = ?, last_seen_at = ? WHERE device_id = ?",
                    (json.dumps(clean_caps), now, device_id),
                )
                self._audit(conn, "device_repaired", clean_name, f"device_id={device_id}", client_ip)
                conn.commit()
            else:
                # Reuse an existing active device_id for the same (device_name, os, arch) so re-login
                # updates its key in-place instead of minting duplicate rows and breaking active targets.
                existing = conn.execute(
                    """
                    SELECT device_id FROM paired_devices
                    WHERE device_name = ? AND os = ? AND arch = ? AND revoked_at IS NULL
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (clean_name, clean_os, clean_arch),
                ).fetchone()
                if existing is not None:
                    device_id = str(existing["device_id"])
                    conn.execute(
                        """
                        UPDATE paired_devices
                        SET ed25519_pub_b64 = ?, capabilities_json = ?, last_seen_at = ?
                        WHERE device_id = ?
                        """,
                        (canonical_pub_b64, json.dumps(clean_caps), now, device_id),
                    )
                    self._audit(conn, "device_repaired", clean_name, f"device_id={device_id}", client_ip)
                    conn.commit()
                else:
                    device_id = str(uuid.uuid4())
                    try:
                        conn.execute(
                            """
                            INSERT INTO paired_devices (device_id, device_name, os, arch, ed25519_pub_b64, capabilities_json, created_at, last_seen_at, revoked_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                            """,
                            (
                                device_id,
                                clean_name,
                                clean_os,
                                clean_arch,
                                canonical_pub_b64,
                                json.dumps(clean_caps),
                                now,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise ValueError("Device public key is already paired.") from exc
                    self._audit(conn, "device_paired", clean_name, f"device_id={device_id}", client_ip)
                    conn.commit()

        return {
            "device_id": device_id,
            "server_ed25519_pub_b64": self.host_identity.public_b64(),
            "fingerprint": self.host_identity.fingerprint(),
            "ws_path": "/ws/node",
        }

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        if not device_id:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM paired_devices WHERE device_id = ?", (device_id,)).fetchone()
            return self._row_to_device(row) if row is not None else None

    def list_devices(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM paired_devices ORDER BY created_at DESC").fetchall()
            return [self._row_to_device(r) for r in rows]

    def revoke_device(self, device_id: str, client_ip: str = "") -> bool:
        if not device_id:
            return False
        now = _now_s()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT device_name, revoked_at FROM paired_devices WHERE device_id = ?", (device_id,)).fetchone()
            if row is None:
                return False
            if row["revoked_at"] is None:
                conn.execute("UPDATE paired_devices SET revoked_at = ? WHERE device_id = ?", (now, device_id))
            self._audit(conn, "device_revoked", str(row["device_name"]), f"device_id={device_id}", client_ip)
            conn.commit()
            return True

    def touch_device_seen(self, device_id: str) -> None:
        if not device_id:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE paired_devices SET last_seen_at = ? WHERE device_id = ?",
                (_now_s(), device_id),
            )
            conn.commit()

    def list_audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 500))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, event, actor, detail, client_ip, timestamp FROM auth_audit_log ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]
