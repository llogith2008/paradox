//! PARADOX Node Protocol (pnp/1) handshake, transcript construction, HKDF-SHA256, and AEAD cipher.

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use chacha20poly1305::aead::{Aead, KeyInit, Payload};
use chacha20poly1305::{ChaCha20Poly1305, Key, Nonce};
use hkdf::Hkdf;
use paradox_proto::{
    ClientHello, FrameHeader, ProtoError, ServerHello, DIR_C2S, DIR_S2C, DOMAIN_C2S, DOMAIN_KEYS,
    DOMAIN_S2C, FRAME_VERSION, HEADER_LEN, MSG_AUDIO, MSG_DELTA, MSG_JSON, PROTO_VERSION,
};
use rand::rngs::OsRng;
use rand::RngCore;
use sha2::{Digest, Sha256};
use x25519_dalek::{PublicKey as X25519PublicKey, StaticSecret};
use zeroize::Zeroizing;

use crate::{CryptoError, DeviceIdentity};

const MAX_CLOCK_SKEW_MS: i128 = 60_000;

fn decode_b64_array<const N: usize>(
    field: &'static str,
    b64: &str,
) -> Result<[u8; N], CryptoError> {
    let bytes = STANDARD.decode(b64)?;
    if bytes.len() != N {
        return Err(CryptoError::InvalidKeyLength {
            field,
            expected: N,
            actual: bytes.len(),
        });
    }
    let mut out = [0u8; N];
    out.copy_from_slice(&bytes);
    Ok(out)
}

/// Build the client-to-server handshake signature transcript.
pub fn c2s_transcript(
    device_id: &str,
    client_x25519_pub: &[u8; 32],
    client_nonce: &[u8; 32],
    timestamp_ms: u64,
) -> Vec<u8> {
    let mut out = Vec::with_capacity(DOMAIN_C2S.len() + device_id.len() + 1 + 32 + 32 + 8);
    out.extend_from_slice(DOMAIN_C2S);
    out.extend_from_slice(device_id.as_bytes());
    out.push(0);
    out.extend_from_slice(client_x25519_pub);
    out.extend_from_slice(client_nonce);
    out.extend_from_slice(&timestamp_ms.to_be_bytes());
    out
}

/// Build the server-to-client handshake signature transcript.
pub fn s2c_transcript(
    session_id: &str,
    device_id: &str,
    client_x25519_pub: &[u8; 32],
    server_x25519_pub: &[u8; 32],
    client_nonce: &[u8; 32],
    server_nonce: &[u8; 32],
) -> Vec<u8> {
    let mut out = Vec::with_capacity(
        DOMAIN_S2C.len() + session_id.len() + 1 + device_id.len() + 1 + 32 * 4,
    );
    out.extend_from_slice(DOMAIN_S2C);
    out.extend_from_slice(session_id.as_bytes());
    out.push(0);
    out.extend_from_slice(device_id.as_bytes());
    out.push(0);
    out.extend_from_slice(client_x25519_pub);
    out.extend_from_slice(server_x25519_pub);
    out.extend_from_slice(client_nonce);
    out.extend_from_slice(server_nonce);
    out
}

/// Derive `(c2s_key, s2c_key)` via HKDF-SHA256 from an X25519 shared secret.
///
/// Rejects an all-zero shared secret.
pub fn derive_session_keys(
    shared_secret: &[u8; 32],
    client_nonce: &[u8; 32],
    server_nonce: &[u8; 32],
    device_id: &str,
    session_id: &str,
) -> Result<([u8; 32], [u8; 32]), CryptoError> {
    if device_id.as_bytes().contains(&0) || session_id.as_bytes().contains(&0) {
        return Err(ProtoError::InvalidField(
            "device_id and session_id must not contain NUL bytes".into(),
        )
        .into());
    }
    let mut nonzero_acc = 0u8;
    for &b in shared_secret {
        nonzero_acc |= b;
    }
    if nonzero_acc == 0 {
        return Err(CryptoError::WeakSharedSecret);
    }

    let mut salt_hasher = Sha256::new();
    salt_hasher.update(client_nonce);
    salt_hasher.update(server_nonce);
    let salt = salt_hasher.finalize();

    let mut info = Vec::with_capacity(DOMAIN_KEYS.len() + device_id.len() + 1 + session_id.len());
    info.extend_from_slice(DOMAIN_KEYS);
    info.extend_from_slice(device_id.as_bytes());
    info.push(0);
    info.extend_from_slice(session_id.as_bytes());

    let hk = Hkdf::<Sha256>::new(Some(&salt), shared_secret);
    let mut okm = Zeroizing::new([0u8; 64]);
    hk.expand(&info, &mut *okm)
        .map_err(|_| CryptoError::HkdfExpand)?;

    let mut c2s_key = [0u8; 32];
    let mut s2c_key = [0u8; 32];
    c2s_key.copy_from_slice(&okm[..32]);
    s2c_key.copy_from_slice(&okm[32..64]);
    Ok((c2s_key, s2c_key))
}

/// Stateful ChaCha20-Poly1305 session cipher enforcing directional separation and strict monotonic sequence numbers.
pub struct SessionCipher {
    tx_cipher: ChaCha20Poly1305,
    rx_cipher: ChaCha20Poly1305,
    tx_dir: u8,
    rx_dir: u8,
    tx_seq: u64,
    last_rx_seq: u64,
}

impl std::fmt::Debug for SessionCipher {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SessionCipher")
            .field("tx_dir", &self.tx_dir)
            .field("rx_dir", &self.rx_dir)
            .field("tx_seq", &self.tx_seq)
            .field("last_rx_seq", &self.last_rx_seq)
            .finish()
    }
}

impl SessionCipher {
    pub fn new(tx_key: [u8; 32], rx_key: [u8; 32], tx_dir: u8, rx_dir: u8) -> Self {
        let tx_key = Zeroizing::new(tx_key);
        let rx_key = Zeroizing::new(rx_key);
        Self {
            tx_cipher: ChaCha20Poly1305::new(Key::from_slice(&*tx_key)),
            rx_cipher: ChaCha20Poly1305::new(Key::from_slice(&*rx_key)),
            tx_dir,
            rx_dir,
            tx_seq: 0,
            last_rx_seq: 0,
        }
    }

    pub fn tx_seq(&self) -> u64 {
        self.tx_seq
    }

    pub fn last_rx_seq(&self) -> u64 {
        self.last_rx_seq
    }

    /// Encrypt a frame with the next monotonic sequence number (starting at 1).
    ///
    /// Returns `header(13) || ciphertext_with_tag`.
    pub fn encrypt(&mut self, msg_kind: u8, plaintext: &[u8]) -> Result<Vec<u8>, CryptoError> {
        if msg_kind != MSG_JSON && msg_kind != MSG_DELTA && msg_kind != MSG_AUDIO {
            return Err(ProtoError::InvalidMsgKind(msg_kind).into());
        }
        let seq = self.tx_seq.checked_add(1).ok_or(CryptoError::SequenceOverflow)?;
        let header = FrameHeader {
            version: FRAME_VERSION,
            direction: self.tx_dir,
            msg_kind,
            seq,
            flags: 0,
        };
        let header_bytes = header.encode();
        let nonce_bytes = header.nonce();
        let ciphertext = self
            .tx_cipher
            .encrypt(
                Nonce::from_slice(&nonce_bytes),
                Payload {
                    msg: plaintext,
                    aad: &header_bytes,
                },
            )
            .map_err(|_| CryptoError::Aead)?;
        self.tx_seq = seq;

        let mut packet = Vec::with_capacity(HEADER_LEN + ciphertext.len());
        packet.extend_from_slice(&header_bytes);
        packet.extend_from_slice(&ciphertext);
        Ok(packet)
    }

    /// Authenticate and decrypt a received packet, advancing `last_rx_seq` only on AEAD success.
    ///
    /// Returns `(msg_kind, seq, plaintext)`.
    pub fn decrypt(&mut self, packet: &[u8]) -> Result<(u8, u64, Vec<u8>), CryptoError> {
        if packet.len() < HEADER_LEN {
            return Err(ProtoError::TruncatedHeader {
                expected: HEADER_LEN,
                actual: packet.len(),
            }
            .into());
        }
        if packet[0] != FRAME_VERSION {
            return Err(CryptoError::InvalidVersion(packet[0]));
        }
        if packet[1] != self.rx_dir {
            return Err(CryptoError::InvalidDirection {
                expected: self.rx_dir,
                actual: packet[1],
            });
        }
        let header = FrameHeader::decode(&packet[..HEADER_LEN])?;
        if header.seq <= self.last_rx_seq {
            return Err(CryptoError::Replay {
                seq: header.seq,
                last_rx_seq: self.last_rx_seq,
            });
        }
        let nonce_bytes = header.nonce();
        let plaintext = self
            .rx_cipher
            .decrypt(
                Nonce::from_slice(&nonce_bytes),
                Payload {
                    msg: &packet[HEADER_LEN..],
                    aad: &packet[..HEADER_LEN],
                },
            )
            .map_err(|_| CryptoError::Aead)?;
        self.last_rx_seq = header.seq;
        Ok((header.msg_kind, header.seq, plaintext))
    }
}

/// Client-side state for a single pnp/1 mutual-auth handshake.
pub struct ClientHandshake {
    device_id: String,
    client_secret: StaticSecret,
    client_x25519_pub: [u8; 32],
    client_nonce: [u8; 32],
}

impl std::fmt::Debug for ClientHandshake {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ClientHandshake")
            .field("device_id", &self.device_id)
            .finish()
    }
}

impl ClientHandshake {
    pub fn start(
        identity: &DeviceIdentity,
        device_id: &str,
        timestamp_ms: u64,
    ) -> (Self, ClientHello) {
        let client_secret = StaticSecret::random_from_rng(OsRng);
        let client_x25519_pub = X25519PublicKey::from(&client_secret).to_bytes();
        let mut client_nonce = [0u8; 32];
        OsRng.fill_bytes(&mut client_nonce);

        let transcript = c2s_transcript(device_id, &client_x25519_pub, &client_nonce, timestamp_ms);
        let client_sig = identity.sign(&transcript);

        let hello = ClientHello {
            msg_type: "client_hello".to_string(),
            protocol: PROTO_VERSION.to_string(),
            device_id: device_id.to_string(),
            client_x25519_pub: STANDARD.encode(client_x25519_pub),
            client_nonce: STANDARD.encode(client_nonce),
            timestamp_ms,
            client_sig: STANDARD.encode(client_sig),
        };

        let state = Self {
            device_id: device_id.to_string(),
            client_secret,
            client_x25519_pub,
            client_nonce,
        };
        (state, hello)
    }

    pub fn finish(
        self,
        server_hello: &ServerHello,
        pinned_server_pub: &[u8; 32],
    ) -> Result<SessionCipher, CryptoError> {
        if server_hello.msg_type != "server_hello" {
            return Err(ProtoError::InvalidField(format!(
                "expected msg_type 'server_hello', got '{}'",
                server_hello.msg_type
            ))
            .into());
        }
        if server_hello.protocol != PROTO_VERSION {
            return Err(CryptoError::ProtocolMismatch {
                expected: PROTO_VERSION.to_string(),
                actual: server_hello.protocol.clone(),
            });
        }

        let server_x25519_pub =
            decode_b64_array::<32>("server_x25519_pub", &server_hello.server_x25519_pub)?;
        let server_nonce = decode_b64_array::<32>("server_nonce", &server_hello.server_nonce)?;
        let server_sig = decode_b64_array::<64>("server_sig", &server_hello.server_sig)?;

        let transcript = s2c_transcript(
            &server_hello.session_id,
            &self.device_id,
            &self.client_x25519_pub,
            &server_x25519_pub,
            &self.client_nonce,
            &server_nonce,
        );
        DeviceIdentity::verify_raw(pinned_server_pub, &transcript, &server_sig)
            .map_err(|_| CryptoError::ServerKeyMismatch)?;

        let shared = Zeroizing::new(
            self.client_secret
                .diffie_hellman(&X25519PublicKey::from(server_x25519_pub))
                .to_bytes(),
        );
        let (c2s_key, s2c_key) = derive_session_keys(
            &shared,
            &self.client_nonce,
            &server_nonce,
            &self.device_id,
            &server_hello.session_id,
        )?;
        let c2s_key = Zeroizing::new(c2s_key);
        let s2c_key = Zeroizing::new(s2c_key);
        Ok(SessionCipher::new(*c2s_key, *s2c_key, DIR_C2S, DIR_S2C))
    }
}

/// Server-side pnp/1 handshake helper (for integration tests and Rust-to-Rust verification).
/// NOTE: Does not maintain a nonce replay cache; production servers must enforce nonce deduplication.
pub struct ServerHandshake;

impl ServerHandshake {
    pub fn accept(
        server_identity: &DeviceIdentity,
        hello: &ClientHello,
        device_pub: &[u8; 32],
        now_ms: i64,
        session_id: &str,
    ) -> Result<(ServerHello, SessionCipher), CryptoError> {
        if hello.msg_type != "client_hello" {
            return Err(ProtoError::InvalidField(format!(
                "expected msg_type 'client_hello', got '{}'",
                hello.msg_type
            ))
            .into());
        }
        if hello.protocol != PROTO_VERSION {
            return Err(CryptoError::ProtocolMismatch {
                expected: PROTO_VERSION.to_string(),
                actual: hello.protocol.clone(),
            });
        }

        let delta_ms = i128::from(now_ms) - i128::from(hello.timestamp_ms);
        if delta_ms.abs() > MAX_CLOCK_SKEW_MS {
            return Err(CryptoError::TimestampOutOfRange { delta_ms });
        }

        let client_x25519_pub =
            decode_b64_array::<32>("client_x25519_pub", &hello.client_x25519_pub)?;
        let client_nonce = decode_b64_array::<32>("client_nonce", &hello.client_nonce)?;
        let client_sig = decode_b64_array::<64>("client_sig", &hello.client_sig)?;

        let c2s = c2s_transcript(
            &hello.device_id,
            &client_x25519_pub,
            &client_nonce,
            hello.timestamp_ms,
        );
        DeviceIdentity::verify_raw(device_pub, &c2s, &client_sig)?;

        let server_secret = StaticSecret::random_from_rng(OsRng);
        let server_x25519_pub = X25519PublicKey::from(&server_secret).to_bytes();
        let mut server_nonce = [0u8; 32];
        OsRng.fill_bytes(&mut server_nonce);

        let shared = Zeroizing::new(
            server_secret
                .diffie_hellman(&X25519PublicKey::from(client_x25519_pub))
                .to_bytes(),
        );
        let (c2s_key, s2c_key) = derive_session_keys(
            &shared,
            &client_nonce,
            &server_nonce,
            &hello.device_id,
            session_id,
        )?;
        let c2s_key = Zeroizing::new(c2s_key);
        let s2c_key = Zeroizing::new(s2c_key);

        let s2c = s2c_transcript(
            session_id,
            &hello.device_id,
            &client_x25519_pub,
            &server_x25519_pub,
            &client_nonce,
            &server_nonce,
        );
        let server_sig = server_identity.sign(&s2c);

        let server_hello = ServerHello {
            msg_type: "server_hello".to_string(),
            protocol: PROTO_VERSION.to_string(),
            server_x25519_pub: STANDARD.encode(server_x25519_pub),
            server_nonce: STANDARD.encode(server_nonce),
            session_id: session_id.to_string(),
            server_sig: STANDARD.encode(server_sig),
        };

        Ok((
            server_hello,
            SessionCipher::new(*s2c_key, *c2s_key, DIR_S2C, DIR_C2S),
        ))
    }
}
