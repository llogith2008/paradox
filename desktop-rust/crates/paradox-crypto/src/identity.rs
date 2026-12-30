//! Ed25519 device identity keys and SHA-256 fingerprints.

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};
use rand::rngs::OsRng;
use sha2::{Digest, Sha256};

use crate::CryptoError;

/// Compute the lowercase hex SHA-256 fingerprint of a raw 32-byte Ed25519 public key.
pub fn fingerprint_hex(pub_bytes: &[u8; 32]) -> String {
    hex::encode(Sha256::digest(pub_bytes))
}

/// Ed25519 identity keypair.
///
/// The underlying `SigningKey` zeroizes secret key material on drop via `ed25519-dalek`'s
/// `zeroize` feature.
pub struct DeviceIdentity {
    signing_key: SigningKey,
}

impl std::fmt::Debug for DeviceIdentity {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DeviceIdentity")
            .field("fingerprint", &self.fingerprint())
            .finish()
    }
}

impl DeviceIdentity {
    pub fn generate() -> Self {
        let signing_key = SigningKey::generate(&mut OsRng);
        Self { signing_key }
    }

    pub fn from_seed_bytes(seed: [u8; 32]) -> Self {
        let signing_key = SigningKey::from_bytes(&seed);
        Self { signing_key }
    }

    /// Export raw 32-byte Ed25519 seed.
    ///
    /// Callers should wrap the returned value in `zeroize::Zeroizing` when retaining it.
    pub fn seed_bytes(&self) -> [u8; 32] {
        self.signing_key.to_bytes()
    }

    pub fn public_bytes(&self) -> [u8; 32] {
        self.signing_key.verifying_key().to_bytes()
    }

    pub fn public_b64(&self) -> String {
        STANDARD.encode(self.public_bytes())
    }

    pub fn fingerprint(&self) -> String {
        fingerprint_hex(&self.public_bytes())
    }

    pub fn sign(&self, msg: &[u8]) -> [u8; 64] {
        self.signing_key.sign(msg).to_bytes()
    }

    pub fn verify_raw(
        pub_bytes: &[u8; 32],
        msg: &[u8],
        sig: &[u8; 64],
    ) -> Result<(), CryptoError> {
        let verifying_key =
            VerifyingKey::from_bytes(pub_bytes).map_err(|_| CryptoError::InvalidSignature)?;
        let signature = Signature::from_bytes(sig);
        verifying_key
            .verify_strict(msg, &signature)
            .map_err(|_| CryptoError::InvalidSignature)
    }
}
