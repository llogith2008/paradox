//! Cryptographic primitives for PARADOX pnp/1 E2EE sessions and local secret vault.

pub mod identity;
pub mod pnp1;
pub mod vault;

pub use identity::{fingerprint_hex, DeviceIdentity};
pub use pnp1::{
    c2s_transcript, derive_session_keys, s2c_transcript, ClientHandshake, ServerHandshake,
    SessionCipher,
};
pub use vault::EncryptedVault;

#[derive(Debug, thiserror::Error)]
pub enum CryptoError {
    #[error(transparent)]
    Proto(#[from] paradox_proto::ProtoError),

    #[error("invalid base64: {0}")]
    InvalidBase64(#[from] base64::DecodeError),

    #[error("invalid length for {field}: expected {expected} bytes, got {actual}")]
    InvalidKeyLength {
        field: &'static str,
        expected: usize,
        actual: usize,
    },

    #[error("invalid Ed25519 signature")]
    InvalidSignature,

    #[error("server Ed25519 key mismatch")]
    ServerKeyMismatch,

    #[error("protocol mismatch: expected {expected}, got {actual}")]
    ProtocolMismatch { expected: String, actual: String },

    #[error("handshake timestamp out of range: delta {delta_ms} ms")]
    TimestampOutOfRange { delta_ms: i128 },

    #[error("weak all-zero X25519 shared secret rejected")]
    WeakSharedSecret,

    #[error("HKDF expansion failed")]
    HkdfExpand,

    #[error("AEAD encryption/decryption failed")]
    Aead,

    #[error("invalid frame version: 0x{0:02x}")]
    InvalidVersion(u8),

    #[error("invalid frame direction: expected 0x{expected:02x}, got 0x{actual:02x}")]
    InvalidDirection { expected: u8, actual: u8 },

    #[error("replayed or out-of-order frame sequence: seq={seq}, last_rx_seq={last_rx_seq}")]
    Replay { seq: u64, last_rx_seq: u64 },

    #[error("frame sequence counter overflow")]
    SequenceOverflow,

    #[error("invalid vault format: {0}")]
    VaultFormat(String),

    #[error("Argon2 key derivation failed: {0}")]
    Argon2(String),

    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    #[error("JSON error: {0}")]
    Json(#[from] serde_json::Error),
}
