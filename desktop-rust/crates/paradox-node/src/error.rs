//! Unified error types for `paradox-node`.

use thiserror::Error;

/// Errors returned by URL validation, REST auth/pairing, vault config, and the pnp/1 WSS client.
#[derive(Debug, Error)]
pub enum NodeError {
    #[error("insecure transport rejected: {0}")]
    InsecureTransport(String),

    #[error("invalid URL: {0}")]
    InvalidUrl(String),

    #[error("HTTP request failed: {0}")]
    Http(String),

    #[error("API error ({status}): {detail}")]
    Api { status: u16, detail: String },

    #[error("WebSocket error: {0}")]
    WebSocket(String),

    #[error(transparent)]
    Crypto(#[from] paradox_crypto::CryptoError),

    #[error(transparent)]
    Proto(#[from] paradox_proto::ProtoError),

    #[error(transparent)]
    Platform(#[from] paradox_platform::PlatformError),

    #[error(transparent)]
    Json(#[from] serde_json::Error),

    #[error(transparent)]
    Io(#[from] std::io::Error),

    #[error("pnp/1 handshake failed: {0}")]
    Handshake(String),

    #[error("protocol error: {0}")]
    Protocol(String),

    #[error("server Ed25519 key mismatch against pinned key")]
    ServerKeyMismatch,

    #[error("session rejected/revoked by server (code {code}): {reason}")]
    Revoked { code: u16, reason: String },

    #[error("unexpected unencrypted text frame received after handshake")]
    UnexpectedTextFrame,

    #[error("invalid configuration: {0}")]
    Config(String),

    #[error("operation cancelled")]
    Cancelled,
}

/// Redact known secrets and cap length so error logs never leak credentials or tokens.
pub(crate) fn sanitize_error_text(raw: &str, secrets: &[&str]) -> String {
    let mut cleaned = raw.trim().to_string();
    for secret in secrets {
        if !secret.is_empty() {
            cleaned = cleaned.replace(secret, "[REDACTED]");
        }
    }
    const MAX_LEN: usize = 256;
    if cleaned.chars().count() > MAX_LEN {
        cleaned = cleaned.chars().take(MAX_LEN).collect::<String>() + "...";
    }
    cleaned
}
