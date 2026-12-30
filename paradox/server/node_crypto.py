"""PARADOX Node Protocol (pnp/1) cryptography and binary framing.

Implements mutual Ed25519-authenticated X25519 key exchange, HKDF-SHA256
directional key derivation, strict monotonic ChaCha20-Poly1305 AEAD framing,
replay-resistant nonce caching, and deterministic cross-language test vectors.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTO_VERSION = "pnp/1"
FRAME_VERSION = 0x01
DIR_C2S = 0x01
DIR_S2C = 0x02
MSG_JSON = 0x01
MSG_DELTA = 0x02
MSG_AUDIO = 0x03
HEADER_LEN = 13
TAG_LEN = 16
MAX_META_LEN = 64 * 1024  # 64 KiB cap for delta/audio metadata JSON (matches Rust paradox-proto)
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MiB cap for encrypted audio frames (matches Rust paradox-proto)

DOMAIN_C2S = b"PARADOX-PNP-V1-C2S\x00"
DOMAIN_S2C = b"PARADOX-PNP-V1-S2C\x00"
DOMAIN_KEYS = b"PARADOX-PNP-V1-KEYS\x00"

MAX_CLOCK_SKEW_MS = 60_000
NONCE_CACHE_TTL_SEC = 120.0
HOST_KEY_FILENAME = "node_host_ed25519.key"

_HEADER_STRUCT = struct.Struct(">BBBQH")
_META_LEN_STRUCT = struct.Struct(">I")
_TS_STRUCT = struct.Struct(">Q")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class PnpProtocolError(ValueError):
    """Raised on any pnp/1 handshake, replay, framing, or AEAD failure."""


def write_secret_file(path: Path, data: bytes) -> None:
    """Atomically write secret bytes to disk with strict 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def b64_encode(raw: bytes) -> str:
    """Encode raw bytes using standard base64 UTF-8 string."""
    return base64.b64encode(raw).decode("ascii")


def b64_decode_exact(encoded: str, expected_len: int, label: str) -> bytes:
    """Strictly decode base64 and assert an exact byte length."""
    if not isinstance(encoded, str) or not encoded.strip():
        raise PnpProtocolError(f"Invalid {label}: missing base64 string.")
    try:
        raw = base64.b64decode(encoded.strip().encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise PnpProtocolError(f"Invalid {label}: malformed base64.") from exc
    if len(raw) != expected_len:
        raise PnpProtocolError(f"Invalid {label}: expected {expected_len} bytes, got {len(raw)}.")
    return raw


def b64url_encode_no_pad(raw: bytes) -> str:
    """Encode bytes as unpadded base64url (used by p1.* access tokens)."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode_no_pad(encoded: str) -> bytes:
    """Decode unpadded base64url strictly (no whitespace, padding, or non-alphabet chars)."""
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("Empty base64url segment.")
    if not _B64URL_RE.fullmatch(encoded):
        raise ValueError("Malformed base64url segment.")
    pad_len = (-len(encoded)) % 4
    if pad_len == 3:
        raise ValueError("Malformed base64url segment.")
    try:
        return base64.b64decode(
            (encoded + ("=" * pad_len)).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise ValueError("Malformed base64url segment.") from exc


def key_fingerprint(raw_pub: bytes) -> str:
    """Return lowercase SHA-256 hex fingerprint of a 32-byte raw public key."""
    if len(raw_pub) != 32:
        raise PnpProtocolError(f"Expected 32-byte public key, got {len(raw_pub)}.")
    return hashlib.sha256(raw_pub).hexdigest()


def verify_ed25519(raw_pub: bytes, msg: bytes, sig: bytes) -> bool:
    """Verify a raw Ed25519 signature without raising on invalid input."""
    if len(raw_pub) != 32 or len(sig) != 64:
        return False
    try:
        pub = Ed25519PublicKey.from_public_bytes(raw_pub)
        pub.verify(sig, msg)
        return True
    except (InvalidSignature, ValueError):
        return False


def _now_ms() -> int:
    return int(time.time() * 1000)


class HostIdentity:
    """Persistent Ed25519 host identity stored at data_dir/node_host_ed25519.key."""

    def __init__(self, data_dir: Path, *, _private_key: Ed25519PrivateKey | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.key_path = self.data_dir / HOST_KEY_FILENAME
        if _private_key is not None:
            self._priv = _private_key
        else:
            self._priv = self._load_or_create()
        self._pub_raw = self._priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    @classmethod
    def from_seed(cls, seed: bytes, *, data_dir: Path | None = None) -> "HostIdentity":
        """Construct an in-memory HostIdentity from an explicit 32-byte seed (tests/vectors)."""
        if len(seed) != 32:
            raise PnpProtocolError("Ed25519 seed must be exactly 32 bytes.")
        priv = Ed25519PrivateKey.from_private_bytes(seed)
        return cls(data_dir=data_dir or Path("."), _private_key=priv)

    def _load_or_create(self) -> Ed25519PrivateKey:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.key_path.exists():
            try:
                if (os.stat(self.key_path).st_mode & 0o777) != 0o600:
                    os.chmod(self.key_path, 0o600)
            except OSError:
                pass
            seed = self.key_path.read_bytes()
            if len(seed) != 32:
                raise PnpProtocolError(
                    f"Host identity key at {self.key_path} has invalid length ({len(seed)})."
                )
            return Ed25519PrivateKey.from_private_bytes(seed)
        seed = os.urandom(32)
        write_secret_file(self.key_path, seed)
        return Ed25519PrivateKey.from_private_bytes(seed)

    def public_bytes(self) -> bytes:
        return self._pub_raw

    def public_b64(self) -> str:
        return b64_encode(self._pub_raw)

    def fingerprint(self) -> str:
        return key_fingerprint(self._pub_raw)

    def sign(self, msg: bytes) -> bytes:
        return self._priv.sign(msg)

    def verify(self, msg: bytes, sig: bytes) -> bool:
        return verify_ed25519(self._pub_raw, msg, sig)


def c2s_transcript(
    device_id: str,
    client_x25519_pub: bytes,
    client_nonce: bytes,
    timestamp_ms: int,
) -> bytes:
    """Build exact ClientHello Ed25519 signature transcript."""
    if not device_id or "\x00" in device_id:
        raise PnpProtocolError("Invalid device_id in c2s transcript.")
    if len(client_x25519_pub) != 32:
        raise PnpProtocolError("client_x25519_pub must be 32 bytes.")
    if len(client_nonce) != 32:
        raise PnpProtocolError("client_nonce must be 32 bytes.")
    if isinstance(timestamp_ms, bool) or not isinstance(timestamp_ms, int) or timestamp_ms < 0:
        raise PnpProtocolError("timestamp_ms must be a non-negative integer.")
    return (
        DOMAIN_C2S
        + device_id.encode("utf-8")
        + b"\x00"
        + client_x25519_pub
        + client_nonce
        + _TS_STRUCT.pack(timestamp_ms)
    )


def s2c_transcript(
    session_id: str,
    device_id: str,
    client_x25519_pub: bytes,
    server_x25519_pub: bytes,
    client_nonce: bytes,
    server_nonce: bytes,
) -> bytes:
    """Build exact ServerHello Ed25519 signature transcript."""
    if not session_id or "\x00" in session_id:
        raise PnpProtocolError("Invalid session_id in s2c transcript.")
    if not device_id or "\x00" in device_id:
        raise PnpProtocolError("Invalid device_id in s2c transcript.")
    for name, buf in (
        ("client_x25519_pub", client_x25519_pub),
        ("server_x25519_pub", server_x25519_pub),
        ("client_nonce", client_nonce),
        ("server_nonce", server_nonce),
    ):
        if len(buf) != 32:
            raise PnpProtocolError(f"{name} must be 32 bytes.")
    return (
        DOMAIN_S2C
        + session_id.encode("utf-8")
        + b"\x00"
        + device_id.encode("utf-8")
        + b"\x00"
        + client_x25519_pub
        + server_x25519_pub
        + client_nonce
        + server_nonce
    )


def derive_session_keys(
    shared_secret: bytes,
    client_nonce: bytes,
    server_nonce: bytes,
    device_id: str,
    session_id: str,
) -> tuple[bytes, bytes]:
    """Derive directional (c2s_key, s2c_key) using HKDF-SHA256.

    Rejects the all-zero X25519 shared secret per RFC 7748 guidance.
    """
    if len(shared_secret) != 32:
        raise PnpProtocolError("X25519 shared_secret must be 32 bytes.")
    if hmac.compare_digest(shared_secret, b"\x00" * 32):
        raise PnpProtocolError("Rejected all-zero X25519 shared secret.")
    if len(client_nonce) != 32 or len(server_nonce) != 32:
        raise PnpProtocolError("Handshake nonces must be 32 bytes each.")
    salt = hashlib.sha256(client_nonce + server_nonce).digest()
    info = DOMAIN_KEYS + device_id.encode("utf-8") + b"\x00" + session_id.encode("utf-8")
    okm = HKDF(
        algorithm=hashes.SHA256(),
        length=64,
        salt=salt,
        info=info,
    ).derive(shared_secret)
    return okm[:32], okm[32:64]


def encode_header(direction: int, msg_kind: int, seq: int, flags: int = 0) -> bytes:
    """Encode the 13-byte pnp/1 binary frame header."""
    if direction not in (DIR_C2S, DIR_S2C):
        raise PnpProtocolError(f"Invalid frame direction: {direction}.")
    if msg_kind not in (MSG_JSON, MSG_DELTA, MSG_AUDIO):
        raise PnpProtocolError(f"Invalid frame msg_kind: {msg_kind}.")
    if seq < 0 or seq > 0xFFFFFFFFFFFFFFFF:
        raise PnpProtocolError(f"Invalid frame sequence number: {seq}.")
    if flags < 0 or flags > 0xFFFF:
        raise PnpProtocolError(f"Invalid frame flags: {flags}.")
    return _HEADER_STRUCT.pack(FRAME_VERSION, direction, msg_kind, seq, flags)


def decode_header(buf: bytes) -> tuple[int, int, int, int, int]:
    """Decode the 13-byte pnp/1 header -> (version, direction, msg_kind, seq, flags)."""
    if len(buf) < HEADER_LEN:
        raise PnpProtocolError(f"Frame too short for header ({len(buf)} < {HEADER_LEN}).")
    return _HEADER_STRUCT.unpack_from(buf, 0)


def make_nonce(direction: int, seq: int) -> bytes:
    """Construct the 12-byte ChaCha20-Poly1305 nonce: [0,0,0,dir] || seq_be_u64."""
    if direction not in (DIR_C2S, DIR_S2C):
        raise PnpProtocolError(f"Invalid nonce direction: {direction}.")
    if seq < 0 or seq > 0xFFFFFFFFFFFFFFFF:
        raise PnpProtocolError(f"Invalid nonce sequence number: {seq}.")
    return b"\x00\x00\x00" + bytes([direction]) + seq.to_bytes(8, "big")


class SessionCipher:
    """Directional ChaCha20-Poly1305 AEAD framing with strict monotonic sequence numbers."""

    def __init__(
        self,
        tx_key: bytes,
        rx_key: bytes,
        tx_dir: int,
        rx_dir: int,
        *,
        tx_seq: int = 0,
        last_rx_seq: int = 0,
    ) -> None:
        if len(tx_key) != 32 or len(rx_key) != 32:
            raise PnpProtocolError("AEAD keys must be 32 bytes each.")
        if tx_dir not in (DIR_C2S, DIR_S2C) or rx_dir not in (DIR_C2S, DIR_S2C) or tx_dir == rx_dir:
            raise PnpProtocolError("Invalid or colliding cipher directions.")
        self._tx = ChaCha20Poly1305(tx_key)
        self._rx = ChaCha20Poly1305(rx_key)
        self.tx_dir = tx_dir
        self.rx_dir = rx_dir
        self._tx_seq = tx_seq
        self._last_rx_seq = last_rx_seq
        self._tx_lock = threading.Lock()
        self._rx_lock = threading.Lock()

    @property
    def tx_seq(self) -> int:
        with self._tx_lock:
            return self._tx_seq

    @property
    def last_rx_seq(self) -> int:
        with self._rx_lock:
            return self._last_rx_seq

    def encrypt(self, msg_kind: int, plaintext: bytes, *, flags: int = 0) -> bytes:
        """Encrypt plaintext with pre-incremented seq (first frame uses seq=1)."""
        with self._tx_lock:
            self._tx_seq += 1
            seq = self._tx_seq
        header = encode_header(self.tx_dir, msg_kind, seq, flags)
        nonce = make_nonce(self.tx_dir, seq)
        ct = self._tx.encrypt(nonce, plaintext, header)
        return header + ct

    def decrypt(self, packet: bytes) -> tuple[int, int, bytes]:
        """Decrypt and authenticate packet -> (msg_kind, seq, plaintext).

        Updates last_rx_seq ONLY after Poly1305 tag verification succeeds.
        """
        if len(packet) < HEADER_LEN + TAG_LEN:
            raise PnpProtocolError("Encrypted frame too short.")
        header = packet[:HEADER_LEN]
        version, direction, msg_kind, seq, _flags = decode_header(header)
        if version != FRAME_VERSION:
            raise PnpProtocolError(f"Unsupported frame version: {version}.")
        if direction != self.rx_dir:
            raise PnpProtocolError(f"Unexpected frame direction: {direction}.")
        if msg_kind not in (MSG_JSON, MSG_DELTA, MSG_AUDIO):
            raise PnpProtocolError(f"Unknown frame msg_kind: {msg_kind}.")
        with self._rx_lock:
            if seq <= self._last_rx_seq:
                raise PnpProtocolError(f"Replayed or out-of-order frame seq={seq} <= {self._last_rx_seq}.")
            nonce = make_nonce(direction, seq)
            try:
                plaintext = self._rx.decrypt(nonce, packet[HEADER_LEN:], header)
            except InvalidTag as exc:
                raise PnpProtocolError("AEAD authentication tag verification failed.") from exc
            self._last_rx_seq = seq
        return msg_kind, seq, plaintext


def encode_delta_payload(meta: dict[str, Any], image_bytes: bytes) -> bytes:
    """Encode MSG_DELTA payload: u32_be(meta_len) || meta_json_utf8 || image_bytes."""
    meta_bytes = json.dumps(meta, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(meta_bytes) > MAX_META_LEN:
        raise PnpProtocolError("Delta metadata JSON exceeds size limit.")
    return _META_LEN_STRUCT.pack(len(meta_bytes)) + meta_bytes + bytes(image_bytes)


def decode_delta_payload(buf: bytes) -> tuple[dict[str, Any], bytes]:
    """Decode MSG_DELTA payload -> (meta_dict, image_bytes)."""
    if len(buf) < _META_LEN_STRUCT.size:
        raise PnpProtocolError("Delta payload too short for metadata length.")
    (meta_len,) = _META_LEN_STRUCT.unpack_from(buf, 0)
    if meta_len > MAX_META_LEN or _META_LEN_STRUCT.size + meta_len > len(buf):
        raise PnpProtocolError("Invalid delta metadata length.")
    meta_raw = buf[_META_LEN_STRUCT.size : _META_LEN_STRUCT.size + meta_len]
    try:
        meta = json.loads(meta_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PnpProtocolError("Malformed delta metadata JSON.") from exc
    if not isinstance(meta, dict):
        raise PnpProtocolError("Delta metadata JSON must be an object.")
    return meta, buf[_META_LEN_STRUCT.size + meta_len :]


def encode_audio_payload(meta: dict[str, Any], audio_bytes: bytes) -> bytes:
    """Encode MSG_AUDIO payload: u32_be(meta_len) || meta_json_utf8 || audio_bytes."""
    if not isinstance(meta, dict):
        raise PnpProtocolError("Audio metadata must be an object.")
    raw_audio = bytes(audio_bytes)
    if len(raw_audio) > MAX_AUDIO_BYTES:
        raise PnpProtocolError("Audio payload exceeds size limit.")
    meta_bytes = json.dumps(meta, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(meta_bytes) > MAX_META_LEN:
        raise PnpProtocolError("Audio metadata JSON exceeds size limit.")
    return _META_LEN_STRUCT.pack(len(meta_bytes)) + meta_bytes + raw_audio


def decode_audio_payload(buf: bytes) -> tuple[dict[str, Any], bytes]:
    """Decode MSG_AUDIO payload -> (meta_dict, audio_bytes)."""
    if len(buf) < _META_LEN_STRUCT.size:
        raise PnpProtocolError("Audio payload too short for metadata length.")
    (meta_len,) = _META_LEN_STRUCT.unpack_from(buf, 0)
    if meta_len > MAX_META_LEN or _META_LEN_STRUCT.size + meta_len > len(buf):
        raise PnpProtocolError("Invalid audio metadata length.")
    audio_len = len(buf) - (_META_LEN_STRUCT.size + meta_len)
    if audio_len > MAX_AUDIO_BYTES:
        raise PnpProtocolError("Audio payload exceeds size limit.")
    meta_raw = buf[_META_LEN_STRUCT.size : _META_LEN_STRUCT.size + meta_len]
    try:
        meta = json.loads(meta_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PnpProtocolError("Malformed audio metadata JSON.") from exc
    if not isinstance(meta, dict):
        raise PnpProtocolError("Audio metadata JSON must be an object.")
    return meta, buf[_META_LEN_STRUCT.size + meta_len :]


class NonceReplayCache:
    """Thread-safe TTL cache preventing handshake client_nonce replay."""

    def __init__(self, ttl_sec: float = NONCE_CACHE_TTL_SEC, max_entries: int = 50_000) -> None:
        self.ttl_sec = float(ttl_sec)
        self.max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._seen: dict[bytes, float] = {}

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.ttl_sec
        expired = [k for k, ts in self._seen.items() if ts <= cutoff]
        for k in expired:
            del self._seen[k]
        if len(self._seen) > self.max_entries:
            overflow = len(self._seen) - self.max_entries
            for k, _ in sorted(self._seen.items(), key=lambda kv: kv[1])[:overflow]:
                del self._seen[k]

    def check_and_add(self, nonce: bytes, *, now: float | None = None) -> bool:
        """Return True if nonce is fresh and recorded; False if replayed."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune_locked(ts)
            if nonce in self._seen:
                return False
            self._seen[nonce] = ts
            return True


class ServerHandshake:
    """Server side of the pnp/1 mutual Ed25519 + X25519 handshake."""

    def __init__(
        self,
        host_identity: HostIdentity,
        nonce_cache: NonceReplayCache | None = None,
        *,
        max_skew_ms: int = MAX_CLOCK_SKEW_MS,
    ) -> None:
        self.host_identity = host_identity
        self.nonce_cache = nonce_cache if nonce_cache is not None else NonceReplayCache()
        self.max_skew_ms = int(max_skew_ms)

    def process_client_hello(
        self,
        client_hello: dict[str, Any],
        device_ed25519_pub_b64: str,
        *,
        now_ms: int | None = None,
        session_id: str | None = None,
        server_x25519_priv: X25519PrivateKey | None = None,
        server_nonce: bytes | None = None,
    ) -> tuple[dict[str, Any], SessionCipher, str]:
        if not isinstance(client_hello, dict):
            raise PnpProtocolError("ClientHello must be a JSON object.")
        if client_hello.get("type") != "client_hello":
            raise PnpProtocolError("Expected message type 'client_hello'.")
        if client_hello.get("protocol") != PROTO_VERSION:
            raise PnpProtocolError("Unsupported protocol version.")

        device_id = client_hello.get("device_id")
        if not isinstance(device_id, str) or not device_id.strip() or "\x00" in device_id:
            raise PnpProtocolError("Invalid device_id.")

        timestamp_ms = client_hello.get("timestamp_ms")
        if isinstance(timestamp_ms, bool) or not isinstance(timestamp_ms, int):
            raise PnpProtocolError("Invalid timestamp_ms.")
        cur_ms = _now_ms() if now_ms is None else int(now_ms)
        if abs(cur_ms - timestamp_ms) > self.max_skew_ms:
            raise PnpProtocolError("ClientHello timestamp outside allowed clock skew window.")

        client_x_pub_raw = b64_decode_exact(client_hello.get("client_x25519_pub", ""), 32, "client_x25519_pub")
        client_nonce = b64_decode_exact(client_hello.get("client_nonce", ""), 32, "client_nonce")
        client_sig = b64_decode_exact(client_hello.get("client_sig", ""), 64, "client_sig")
        device_pub_raw = b64_decode_exact(device_ed25519_pub_b64, 32, "device_ed25519_pub")

        transcript_c2s = c2s_transcript(device_id, client_x_pub_raw, client_nonce, timestamp_ms)
        if not verify_ed25519(device_pub_raw, transcript_c2s, client_sig):
            raise PnpProtocolError("ClientHello Ed25519 signature verification failed.")

        # Consume nonce only after authenticating signature so invalid requests cannot poison cache.
        if not self.nonce_cache.check_and_add(client_nonce):
            raise PnpProtocolError("Replayed ClientHello nonce detected.")

        s_priv = server_x25519_priv if server_x25519_priv is not None else X25519PrivateKey.generate()
        s_pub_raw = s_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        s_nonce = server_nonce if server_nonce is not None else os.urandom(32)
        if len(s_nonce) != 32:
            raise PnpProtocolError("server_nonce must be 32 bytes.")
        sid = session_id if session_id is not None else str(uuid.uuid4())

        shared = s_priv.exchange(X25519PublicKey.from_public_bytes(client_x_pub_raw))
        del s_priv
        c2s_key, s2c_key = derive_session_keys(shared, client_nonce, s_nonce, device_id, sid)
        del shared

        transcript_s2c = s2c_transcript(sid, device_id, client_x_pub_raw, s_pub_raw, client_nonce, s_nonce)
        server_sig = self.host_identity.sign(transcript_s2c)

        server_hello = {
            "type": "server_hello",
            "protocol": PROTO_VERSION,
            "server_x25519_pub": b64_encode(s_pub_raw),
            "server_nonce": b64_encode(s_nonce),
            "session_id": sid,
            "server_sig": b64_encode(server_sig),
        }
        cipher = SessionCipher(tx_key=s2c_key, rx_key=c2s_key, tx_dir=DIR_S2C, rx_dir=DIR_C2S)
        return server_hello, cipher, sid


class ClientHandshake:
    """Client side of the pnp/1 mutual Ed25519 + X25519 handshake."""

    def __init__(
        self,
        device_id: str,
        device_private_key: Ed25519PrivateKey,
        server_ed25519_pub_b64: str,
    ) -> None:
        self.device_id = device_id
        self._device_priv = device_private_key
        self._server_pub_raw = b64_decode_exact(server_ed25519_pub_b64, 32, "server_ed25519_pub")
        self._eph_priv: X25519PrivateKey | None = None
        self._client_x_pub_raw: bytes | None = None
        self._client_nonce: bytes | None = None

    def create_client_hello(
        self,
        *,
        timestamp_ms: int | None = None,
        client_x25519_priv: X25519PrivateKey | None = None,
        client_nonce: bytes | None = None,
    ) -> dict[str, Any]:
        ts = _now_ms() if timestamp_ms is None else int(timestamp_ms)
        priv = client_x25519_priv if client_x25519_priv is not None else X25519PrivateKey.generate()
        c_pub_raw = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        c_nonce = client_nonce if client_nonce is not None else os.urandom(32)
        if len(c_nonce) != 32:
            raise PnpProtocolError("client_nonce must be 32 bytes.")

        self._eph_priv = priv
        self._client_x_pub_raw = c_pub_raw
        self._client_nonce = c_nonce

        transcript = c2s_transcript(self.device_id, c_pub_raw, c_nonce, ts)
        sig = self._device_priv.sign(transcript)
        return {
            "type": "client_hello",
            "protocol": PROTO_VERSION,
            "device_id": self.device_id,
            "client_x25519_pub": b64_encode(c_pub_raw),
            "client_nonce": b64_encode(c_nonce),
            "timestamp_ms": ts,
            "client_sig": b64_encode(sig),
        }

    def process_server_hello(self, server_hello: dict[str, Any]) -> tuple[SessionCipher, str]:
        if self._eph_priv is None or self._client_x_pub_raw is None or self._client_nonce is None:
            raise PnpProtocolError("create_client_hello must be called before process_server_hello.")
        if not isinstance(server_hello, dict):
            raise PnpProtocolError("ServerHello must be a JSON object.")
        if server_hello.get("type") != "server_hello":
            raise PnpProtocolError("Expected message type 'server_hello'.")
        if server_hello.get("protocol") != PROTO_VERSION:
            raise PnpProtocolError("Unsupported protocol version.")

        session_id = server_hello.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip() or "\x00" in session_id:
            raise PnpProtocolError("Invalid session_id in ServerHello.")

        server_x_pub_raw = b64_decode_exact(server_hello.get("server_x25519_pub", ""), 32, "server_x25519_pub")
        server_nonce = b64_decode_exact(server_hello.get("server_nonce", ""), 32, "server_nonce")
        server_sig = b64_decode_exact(server_hello.get("server_sig", ""), 64, "server_sig")

        transcript = s2c_transcript(
            session_id,
            self.device_id,
            self._client_x_pub_raw,
            server_x_pub_raw,
            self._client_nonce,
            server_nonce,
        )
        if not verify_ed25519(self._server_pub_raw, transcript, server_sig):
            raise PnpProtocolError("ServerHello Ed25519 signature verification failed.")

        eph_priv = self._eph_priv
        self._eph_priv = None
        shared = eph_priv.exchange(X25519PublicKey.from_public_bytes(server_x_pub_raw))
        del eph_priv
        c2s_key, s2c_key = derive_session_keys(
            shared,
            self._client_nonce,
            server_nonce,
            self.device_id,
            session_id,
        )
        del shared

        cipher = SessionCipher(tx_key=c2s_key, rx_key=s2c_key, tx_dir=DIR_C2S, rx_dir=DIR_S2C)
        return cipher, session_id


def generate_test_vectors(out_path: Path) -> dict[str, Any]:
    """Generate deterministic cross-language pnp/1 test vectors (TEST-ONLY seeds)."""
    # Fixed synthetic seeds strictly for cross-language interop verification.
    device_ed_seed = bytes(range(0x01, 0x21))
    server_ed_seed = bytes(range(0x21, 0x41))
    client_x_seed = bytes(range(0x41, 0x61))
    server_x_seed = bytes(range(0x61, 0x81))
    client_nonce = bytes(range(0x81, 0xA1))
    server_nonce = bytes(range(0xA1, 0xC1))

    device_id = "00000000-0000-4000-8000-000000000001"
    session_id = "00000000-0000-4000-8000-000000000002"
    timestamp_ms = 1_767_000_000_000

    device_priv = Ed25519PrivateKey.from_private_bytes(device_ed_seed)
    device_pub_raw = device_priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    server_id = HostIdentity.from_seed(server_ed_seed)
    server_pub_raw = server_id.public_bytes()

    client_x_priv = X25519PrivateKey.from_private_bytes(client_x_seed)
    client_x_pub_raw = client_x_priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    server_x_priv = X25519PrivateKey.from_private_bytes(server_x_seed)
    server_x_pub_raw = server_x_priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )

    c_hs = ClientHandshake(device_id, device_priv, server_id.public_b64())
    client_hello = c_hs.create_client_hello(
        timestamp_ms=timestamp_ms,
        client_x25519_priv=client_x_priv,
        client_nonce=client_nonce,
    )

    s_hs = ServerHandshake(server_id, NonceReplayCache())
    server_hello, s_cipher, sid = s_hs.process_client_hello(
        client_hello,
        b64_encode(device_pub_raw),
        now_ms=timestamp_ms,
        session_id=session_id,
        server_x25519_priv=server_x_priv,
        server_nonce=server_nonce,
    )
    c_cipher, c_sid = c_hs.process_server_hello(server_hello)
    assert sid == c_sid == session_id

    c2s_tr = c2s_transcript(device_id, client_x_pub_raw, client_nonce, timestamp_ms)
    c2s_sig = b64_decode_exact(client_hello["client_sig"], 64, "client_sig")
    s2c_tr = s2c_transcript(session_id, device_id, client_x_pub_raw, server_x_pub_raw, client_nonce, server_nonce)
    s2c_sig = b64_decode_exact(server_hello["server_sig"], 64, "server_sig")

    shared = client_x_priv.exchange(X25519PublicKey.from_public_bytes(server_x_pub_raw))
    salt = hashlib.sha256(client_nonce + server_nonce).digest()
    info = DOMAIN_KEYS + device_id.encode("utf-8") + b"\x00" + session_id.encode("utf-8")
    c2s_key, s2c_key = derive_session_keys(shared, client_nonce, server_nonce, device_id, session_id)

    json_plaintext_str = json.dumps(
        {"type": "ping", "timestamp_ms": timestamp_ms},
        separators=(",", ":"),
        sort_keys=True,
    )
    json_packet = c_cipher.encrypt(MSG_JSON, json_plaintext_str.encode("utf-8"))
    json_header = encode_header(DIR_C2S, MSG_JSON, 1, 0)
    json_nonce = make_nonce(DIR_C2S, 1)

    delta_meta = {
        "seq": 1,
        "width": 1280,
        "height": 720,
        "roi_box": [10, 20, 300, 400],
        "dhash": "0123456789abcdef",
        "change_ratio": 0.125,
        "delta_t_ms": 42,
        "full_frame": False,
    }
    delta_image = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0x00, 0xFF, 0xD9])
    delta_payload = encode_delta_payload(delta_meta, delta_image)
    delta_packet = s_cipher.encrypt(MSG_DELTA, delta_payload)
    delta_header = encode_header(DIR_S2C, MSG_DELTA, 1, 0)
    delta_nonce = make_nonce(DIR_S2C, 1)

    # Note: we export raw X25519 clamped/seed bytes matching cryptography's raw representation.
    client_x_raw_priv = client_x_priv.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    server_x_raw_priv = server_x_priv.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )

    vectors: dict[str, Any] = {
        "note": "Deterministic test-only pnp/1 vectors for Python <-> Rust byte-for-byte verification.",
        "protocol": PROTO_VERSION,
        "device_id": device_id,
        "session_id": session_id,
        "timestamp_ms": timestamp_ms,
        "device_ed25519_seed_hex": device_ed_seed.hex(),
        "device_ed25519_pub_hex": device_pub_raw.hex(),
        "device_ed25519_pub_b64": b64_encode(device_pub_raw),
        "server_ed25519_seed_hex": server_ed_seed.hex(),
        "server_ed25519_pub_hex": server_pub_raw.hex(),
        "server_ed25519_pub_b64": server_id.public_b64(),
        "server_fingerprint": server_id.fingerprint(),
        "client_x25519_priv_hex": client_x_raw_priv.hex(),
        "client_x25519_pub_hex": client_x_pub_raw.hex(),
        "client_x25519_pub_b64": b64_encode(client_x_pub_raw),
        "server_x25519_priv_hex": server_x_raw_priv.hex(),
        "server_x25519_pub_hex": server_x_pub_raw.hex(),
        "server_x25519_pub_b64": b64_encode(server_x_pub_raw),
        "client_nonce_hex": client_nonce.hex(),
        "client_nonce_b64": b64_encode(client_nonce),
        "server_nonce_hex": server_nonce.hex(),
        "server_nonce_b64": b64_encode(server_nonce),
        "c2s_transcript_hex": c2s_tr.hex(),
        "c2s_sig_hex": c2s_sig.hex(),
        "c2s_sig_b64": client_hello["client_sig"],
        "s2c_transcript_hex": s2c_tr.hex(),
        "s2c_sig_hex": s2c_sig.hex(),
        "s2c_sig_b64": server_hello["server_sig"],
        "shared_secret_hex": shared.hex(),
        "salt_hex": salt.hex(),
        "hkdf_info_hex": info.hex(),
        "c2s_key_hex": c2s_key.hex(),
        "s2c_key_hex": s2c_key.hex(),
        "json_frame": {
            "direction": DIR_C2S,
            "msg_kind": MSG_JSON,
            "seq": 1,
            "flags": 0,
            "header_hex": json_header.hex(),
            "nonce_hex": json_nonce.hex(),
            "plaintext_utf8": json_plaintext_str,
            "packet_hex": json_packet.hex(),
        },
        "delta_frame": {
            "direction": DIR_S2C,
            "msg_kind": MSG_DELTA,
            "seq": 1,
            "flags": 0,
            "header_hex": delta_header.hex(),
            "nonce_hex": delta_nonce.hex(),
            "meta": delta_meta,
            "image_bytes_hex": delta_image.hex(),
            "payload_hex": delta_payload.hex(),
            "packet_hex": delta_packet.hex(),
        },
    }

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(vectors, indent=2) + "\n", encoding="utf-8")
    return vectors
