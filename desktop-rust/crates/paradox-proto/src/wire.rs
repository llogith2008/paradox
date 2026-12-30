//! Binary frame header, delta payload framing, handshake messages, and RPC schemas for pnp/1.

use serde::{Deserialize, Serialize};

use crate::{
    ProtoError, DIR_C2S, DIR_S2C, FRAME_VERSION, HEADER_LEN, MAX_AUDIO_BYTES, MAX_DELTA_META_LEN,
    MSG_AUDIO, MSG_DELTA, MSG_JSON,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameHeader {
    pub version: u8,
    pub direction: u8,
    pub msg_kind: u8,
    pub seq: u64,
    pub flags: u16,
}

impl FrameHeader {
    pub fn encode(&self) -> [u8; HEADER_LEN] {
        let mut out = [0u8; HEADER_LEN];
        out[0] = self.version;
        out[1] = self.direction;
        out[2] = self.msg_kind;
        out[3..11].copy_from_slice(&self.seq.to_be_bytes());
        out[11..13].copy_from_slice(&self.flags.to_be_bytes());
        out
    }

    pub fn decode(buf: &[u8]) -> Result<Self, ProtoError> {
        if buf.len() < HEADER_LEN {
            return Err(ProtoError::TruncatedHeader {
                expected: HEADER_LEN,
                actual: buf.len(),
            });
        }
        let version = buf[0];
        if version != FRAME_VERSION {
            return Err(ProtoError::InvalidVersion(version));
        }
        let direction = buf[1];
        if direction != DIR_C2S && direction != DIR_S2C {
            return Err(ProtoError::InvalidDirection(direction));
        }
        let msg_kind = buf[2];
        if msg_kind != MSG_JSON && msg_kind != MSG_DELTA && msg_kind != MSG_AUDIO {
            return Err(ProtoError::InvalidMsgKind(msg_kind));
        }
        let mut seq_bytes = [0u8; 8];
        seq_bytes.copy_from_slice(&buf[3..11]);
        let mut flags_bytes = [0u8; 2];
        flags_bytes.copy_from_slice(&buf[11..13]);
        Ok(Self {
            version,
            direction,
            msg_kind,
            seq: u64::from_be_bytes(seq_bytes),
            flags: u16::from_be_bytes(flags_bytes),
        })
    }

    pub fn nonce(&self) -> [u8; 12] {
        let mut nonce = [0u8; 12];
        nonce[3] = self.direction;
        nonce[4..12].copy_from_slice(&self.seq.to_be_bytes());
        nonce
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FrameDeltaMeta {
    pub seq: u64,
    pub width: u32,
    pub height: u32,
    pub roi_box: Option<[u32; 4]>,
    pub dhash: String,
    pub change_ratio: f64,
    pub delta_t_ms: f64,
    pub full_frame: bool,
}

pub fn encode_delta_payload(
    meta: &FrameDeltaMeta,
    image_bytes: &[u8],
) -> Result<Vec<u8>, ProtoError> {
    let meta_json = serde_json::to_vec(meta)?;
    if meta_json.len() > MAX_DELTA_META_LEN {
        return Err(ProtoError::DeltaMetaTooLarge {
            len: meta_json.len(),
            max: MAX_DELTA_META_LEN,
        });
    }
    let meta_len = u32::try_from(meta_json.len()).map_err(|_| ProtoError::DeltaMetaTooLarge {
        len: meta_json.len(),
        max: MAX_DELTA_META_LEN,
    })?;
    let mut out = Vec::with_capacity(4 + meta_json.len() + image_bytes.len());
    out.extend_from_slice(&meta_len.to_be_bytes());
    out.extend_from_slice(&meta_json);
    out.extend_from_slice(image_bytes);
    Ok(out)
}

pub fn decode_delta_payload(buf: &[u8]) -> Result<(FrameDeltaMeta, Vec<u8>), ProtoError> {
    if buf.len() < 4 {
        return Err(ProtoError::TruncatedDeltaPayload);
    }
    let mut len_bytes = [0u8; 4];
    len_bytes.copy_from_slice(&buf[0..4]);
    let meta_len = u32::from_be_bytes(len_bytes) as usize;
    if meta_len > MAX_DELTA_META_LEN {
        return Err(ProtoError::DeltaMetaTooLarge {
            len: meta_len,
            max: MAX_DELTA_META_LEN,
        });
    }
    let end = 4usize
        .checked_add(meta_len)
        .ok_or(ProtoError::TruncatedDeltaPayload)?;
    if buf.len() < end {
        return Err(ProtoError::TruncatedDeltaPayload);
    }
    let meta: FrameDeltaMeta = serde_json::from_slice(&buf[4..end])?;
    let image_bytes = buf[end..].to_vec();
    Ok((meta, image_bytes))
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct VoiceAudioMeta {
    #[serde(default = "default_audio_format")]
    pub format: String,
    #[serde(default = "default_sample_rate")]
    pub sample_rate: u32,
    #[serde(default = "default_channels")]
    pub channels: u16,
    #[serde(default)]
    pub lang: String,
    #[serde(default)]
    pub mode: String,
    #[serde(default)]
    pub text: String,
}

fn default_audio_format() -> String {
    "wav".to_string()
}
fn default_sample_rate() -> u32 {
    16_000
}
fn default_channels() -> u16 {
    1
}

pub fn encode_audio_payload(
    meta: &VoiceAudioMeta,
    audio_bytes: &[u8],
) -> Result<Vec<u8>, ProtoError> {
    if audio_bytes.len() > MAX_AUDIO_BYTES {
        return Err(ProtoError::AudioTooLarge {
            len: audio_bytes.len(),
            max: MAX_AUDIO_BYTES,
        });
    }
    let meta_json = serde_json::to_vec(meta)?;
    if meta_json.len() > MAX_DELTA_META_LEN {
        return Err(ProtoError::DeltaMetaTooLarge {
            len: meta_json.len(),
            max: MAX_DELTA_META_LEN,
        });
    }
    let meta_len = u32::try_from(meta_json.len()).map_err(|_| ProtoError::DeltaMetaTooLarge {
        len: meta_json.len(),
        max: MAX_DELTA_META_LEN,
    })?;
    let mut out = Vec::with_capacity(4 + meta_json.len() + audio_bytes.len());
    out.extend_from_slice(&meta_len.to_be_bytes());
    out.extend_from_slice(&meta_json);
    out.extend_from_slice(audio_bytes);
    Ok(out)
}

pub fn decode_audio_payload(buf: &[u8]) -> Result<(VoiceAudioMeta, Vec<u8>), ProtoError> {
    if buf.len() < 4 {
        return Err(ProtoError::TruncatedDeltaPayload);
    }
    let mut len_bytes = [0u8; 4];
    len_bytes.copy_from_slice(&buf[0..4]);
    let meta_len = u32::from_be_bytes(len_bytes) as usize;
    if meta_len > MAX_DELTA_META_LEN {
        return Err(ProtoError::DeltaMetaTooLarge {
            len: meta_len,
            max: MAX_DELTA_META_LEN,
        });
    }
    let end = 4usize
        .checked_add(meta_len)
        .ok_or(ProtoError::TruncatedDeltaPayload)?;
    if buf.len() < end {
        return Err(ProtoError::TruncatedDeltaPayload);
    }
    let audio_len = buf.len() - end;
    if audio_len > MAX_AUDIO_BYTES {
        return Err(ProtoError::AudioTooLarge {
            len: audio_len,
            max: MAX_AUDIO_BYTES,
        });
    }
    let meta: VoiceAudioMeta = serde_json::from_slice(&buf[4..end])?;
    Ok((meta, buf[end..].to_vec()))
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClientHello {
    #[serde(rename = "type")]
    pub msg_type: String,
    pub protocol: String,
    pub device_id: String,
    pub client_x25519_pub: String,
    pub client_nonce: String,
    pub timestamp_ms: u64,
    pub client_sig: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ServerHello {
    #[serde(rename = "type")]
    pub msg_type: String,
    pub protocol: String,
    pub server_x25519_pub: String,
    pub server_nonce: String,
    pub session_id: String,
    pub server_sig: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum NodeMessage {
    NodeRegister {
        device_name: String,
        os: String,
        arch: String,
        screen_width: u32,
        screen_height: u32,
        capabilities: Vec<String>,
        version: String,
    },
    NodeReady {
        session_id: String,
        heartbeat_ms: u64,
        safety_mode: String,
    },
    RpcRequest {
        req_id: String,
        action: String,
        args: serde_json::Value,
        #[serde(default)]
        requires_approval: bool,
        #[serde(default)]
        risk_tier: String,
        #[serde(default)]
        reason: String,
        #[serde(default)]
        deadline_ms: u64,
    },
    RpcResponse {
        req_id: String,
        ok: bool,
        #[serde(default)]
        data: serde_json::Value,
        #[serde(default)]
        error: Option<String>,
        #[serde(default)]
        latency_ms: f64,
        #[serde(default)]
        denied_by_user: bool,
    },
    BargeIn {
        reason: String,
        timestamp_ms: i64,
    },
    Ping {
        timestamp_ms: i64,
    },
    Pong {
        timestamp_ms: i64,
    },
    Error {
        code: String,
        message: String,
    },
    OverlayCursor {
        x: i32,
        y: i32,
        #[serde(default)]
        label: String,
        #[serde(default)]
        action: String,
        #[serde(default)]
        duration_ms: u64,
    },
    OverlayTrail {
        points: Vec<[i32; 2]>,
        #[serde(default)]
        label: String,
    },
    WindowVisibility {
        visible: bool,
        #[serde(default)]
        reason: String,
    },
    VoiceTranscript {
        text: String,
        #[serde(default)]
        language: String,
        #[serde(default)]
        stopped: bool,
    },
    ChatReply {
        text: String,
        #[serde(default)]
        language: String,
    },
    AgentProgress {
        text: String,
        #[serde(default)]
        step: u32,
        #[serde(default)]
        max_steps: u32,
    },
}
