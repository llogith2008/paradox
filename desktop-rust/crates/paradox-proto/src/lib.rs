//! PARADOX Node Protocol (pnp/1) wire types, framing, and PARADOX-RIL parser.

pub mod ril;
pub mod wire;

pub use ril::{is_ril_prefix, parse_ril_command, parse_ril_plan, RilPlan, RilStep};
pub use wire::{
    decode_audio_payload, decode_delta_payload, encode_audio_payload, encode_delta_payload,
    ClientHello, FrameDeltaMeta, FrameHeader, NodeMessage, ServerHello, VoiceAudioMeta,
};

pub const PROTO_VERSION: &str = "pnp/1";
pub const FRAME_VERSION: u8 = 0x01;
pub const DIR_C2S: u8 = 0x01;
pub const DIR_S2C: u8 = 0x02;
pub const MSG_JSON: u8 = 0x01;
pub const MSG_DELTA: u8 = 0x02;
pub const MSG_AUDIO: u8 = 0x03;
pub const HEADER_LEN: usize = 13;
pub const MAX_DELTA_META_LEN: usize = 64 * 1024;
pub const MAX_AUDIO_BYTES: usize = 10 * 1024 * 1024;
pub const DOMAIN_C2S: &[u8] = b"PARADOX-PNP-V1-C2S\0";
pub const DOMAIN_S2C: &[u8] = b"PARADOX-PNP-V1-S2C\0";
pub const DOMAIN_KEYS: &[u8] = b"PARADOX-PNP-V1-KEYS\0";

#[derive(Debug, thiserror::Error)]
pub enum ProtoError {
    #[error("truncated frame header: expected {expected} bytes, got {actual}")]
    TruncatedHeader { expected: usize, actual: usize },

    #[error("invalid frame version: 0x{0:02x}")]
    InvalidVersion(u8),

    #[error("invalid frame direction: 0x{0:02x}")]
    InvalidDirection(u8),

    #[error("invalid message kind: 0x{0:02x}")]
    InvalidMsgKind(u8),

    #[error("truncated delta payload")]
    TruncatedDeltaPayload,

    #[error("delta metadata length {len} exceeds maximum {max} bytes")]
    DeltaMetaTooLarge { len: usize, max: usize },

    #[error("audio payload length {len} exceeds maximum {max} bytes")]
    AudioTooLarge { len: usize, max: usize },

    #[error("json error: {0}")]
    Json(#[from] serde_json::Error),

    #[error("invalid base64: {0}")]
    InvalidBase64(#[from] base64::DecodeError),

    #[error("invalid field: {0}")]
    InvalidField(String),
}
