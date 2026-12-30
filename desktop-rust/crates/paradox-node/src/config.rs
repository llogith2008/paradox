//! Encrypted local node profile persistence backed by `paradox_crypto::EncryptedVault`.

use std::fmt;
use std::path::{Path, PathBuf};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use paradox_crypto::{fingerprint_hex, DeviceIdentity, EncryptedVault};
use serde::{Deserialize, Serialize};
use zeroize::{Zeroize, Zeroizing};

use crate::error::NodeError;
use crate::url_guard::validate_transport_url;

/// Persistent device pairing profile.
///
/// Secrets (`device_ed25519_seed_b64`, `refresh_token`) are redacted in `Debug`,
/// zeroized on `Drop`, and only ever written to disk via `EncryptedVault`.
#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct NodeProfile {
    pub server_url: String,
    pub username: String,
    pub device_id: String,
    pub device_name: String,
    pub device_ed25519_seed_b64: String,
    pub pinned_server_pub_b64: String,
    pub server_fingerprint: String,
    pub refresh_token: String,
}

impl fmt::Debug for NodeProfile {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("NodeProfile")
            .field("server_url", &self.server_url)
            .field("username", &self.username)
            .field("device_id", &self.device_id)
            .field("device_name", &self.device_name)
            .field("device_ed25519_seed_b64", &"[REDACTED]")
            .field("pinned_server_pub_b64", &self.pinned_server_pub_b64)
            .field("server_fingerprint", &self.server_fingerprint)
            .field(
                "refresh_token",
                &if self.refresh_token.is_empty() {
                    ""
                } else {
                    "[REDACTED]"
                },
            )
            .finish()
    }
}

impl Drop for NodeProfile {
    fn drop(&mut self) {
        self.device_ed25519_seed_b64.zeroize();
        self.refresh_token.zeroize();
    }
}

impl NodeProfile {
    /// Save this profile exclusively through Argon2id + ChaCha20-Poly1305 (`0600` on Unix).
    pub fn save(&self, path: &Path, passphrase: &str) -> Result<(), NodeError> {
        if passphrase.is_empty() {
            return Err(NodeError::Config(
                "vault passphrase must not be empty".into(),
            ));
        }
        validate_transport_url(&self.server_url)?;
        let _ = self.device_identity()?;
        let _ = self.pinned_server_pub()?;
        EncryptedVault::save_json(path, passphrase, self)?;
        Ok(())
    }

    /// Load and decrypt a profile from an `EncryptedVault` file.
    pub fn load(path: &Path, passphrase: &str) -> Result<Self, NodeError> {
        if passphrase.is_empty() {
            return Err(NodeError::Config(
                "vault passphrase must not be empty".into(),
            ));
        }
        let profile: Self = EncryptedVault::load_json(path, passphrase)?;
        validate_transport_url(&profile.server_url)?;
        let _ = profile.device_identity()?;
        let _ = profile.pinned_server_pub()?;
        Ok(profile)
    }

    /// Decode the paired device's Ed25519 identity keypair.
    pub fn device_identity(&self) -> Result<DeviceIdentity, NodeError> {
        let raw = Zeroizing::new(
            STANDARD
                .decode(self.device_ed25519_seed_b64.trim())
                .map_err(|_| NodeError::Config("invalid base64 device Ed25519 seed".into()))?,
        );
        if raw.len() != 32 {
            return Err(NodeError::Config(format!(
                "device Ed25519 seed must be 32 bytes, got {}",
                raw.len()
            )));
        }
        let mut seed = Zeroizing::new([0u8; 32]);
        seed.copy_from_slice(&raw);
        Ok(DeviceIdentity::from_seed_bytes(*seed))
    }

    /// Decode the pinned server Ed25519 public key and verify its stored fingerprint matches.
    pub fn pinned_server_pub(&self) -> Result<[u8; 32], NodeError> {
        let raw = STANDARD
            .decode(self.pinned_server_pub_b64.trim())
            .map_err(|_| NodeError::Config("invalid base64 pinned server key".into()))?;
        if raw.len() != 32 {
            return Err(NodeError::Config(format!(
                "pinned server Ed25519 public key must be 32 bytes, got {}",
                raw.len()
            )));
        }
        let mut key = [0u8; 32];
        key.copy_from_slice(&raw);
        let computed = fingerprint_hex(&key);
        if !self.server_fingerprint.is_empty()
            && !self.server_fingerprint.eq_ignore_ascii_case(&computed)
        {
            return Err(NodeError::ServerKeyMismatch);
        }
        Ok(key)
    }
}

/// Decode a base64-encoded 32-byte Ed25519 public key.
pub fn decode_ed25519_pub_b64(b64: &str) -> Result<[u8; 32], NodeError> {
    let raw = STANDARD
        .decode(b64.trim())
        .map_err(|_| NodeError::Config("invalid base64 Ed25519 public key".into()))?;
    if raw.len() != 32 {
        return Err(NodeError::Config(format!(
            "Ed25519 public key must be 32 bytes, got {}",
            raw.len()
        )));
    }
    let mut key = [0u8; 32];
    key.copy_from_slice(&raw);
    Ok(key)
}

/// Default per-user path for the encrypted node profile vault.
pub fn default_vault_path() -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        if let Some(appdata) = std::env::var_os("APPDATA") {
            return PathBuf::from(appdata)
                .join("paradox")
                .join("node-profile.vault");
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME") {
            if !xdg.is_empty() {
                return PathBuf::from(xdg)
                    .join("paradox")
                    .join("node-profile.vault");
            }
        }
        if let Some(home) = std::env::var_os("HOME") {
            return PathBuf::from(home)
                .join(".config")
                .join("paradox")
                .join("node-profile.vault");
        }
    }
    PathBuf::from(".paradox").join("node-profile.vault")
}

#[cfg(test)]
mod tests {
    use super::*;
    use uuid::Uuid;

    fn sample_profile() -> NodeProfile {
        let dev = DeviceIdentity::generate();
        let srv = DeviceIdentity::generate();
        NodeProfile {
            server_url: "https://paradox.example.com".into(),
            username: "owner".into(),
            device_id: "dev-123".into(),
            device_name: "laptop".into(),
            device_ed25519_seed_b64: STANDARD.encode(dev.seed_bytes()),
            pinned_server_pub_b64: srv.public_b64(),
            server_fingerprint: srv.fingerprint(),
            refresh_token: "super-secret-refresh-token".into(),
        }
    }

    #[test]
    fn vault_round_trip_and_redacted_debug() {
        let dir = std::env::temp_dir().join(format!("paradox-node-cfg-{}", Uuid::new_v4()));
        let path = dir.join("profile.vault");
        let prof = sample_profile();
        let dbg = format!("{prof:?}");
        assert!(!dbg.contains(&prof.device_ed25519_seed_b64));
        assert!(!dbg.contains(&prof.refresh_token));
        assert!(dbg.contains("[REDACTED]"));

        prof.save(&path, "correct-horse-battery").unwrap();
        let raw_on_disk = std::fs::read_to_string(&path).unwrap();
        assert!(!raw_on_disk.contains(&prof.device_ed25519_seed_b64));
        assert!(!raw_on_disk.contains(&prof.refresh_token));

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }

        let loaded = NodeProfile::load(&path, "correct-horse-battery").unwrap();
        assert_eq!(loaded.device_id, prof.device_id);
        assert_eq!(loaded.server_fingerprint, prof.server_fingerprint);
        assert!(NodeProfile::load(&path, "wrong-pass").is_err());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn rejects_mismatched_server_fingerprint() {
        let mut prof = sample_profile();
        prof.server_fingerprint = "00".repeat(32);
        assert!(matches!(
            prof.pinned_server_pub(),
            Err(NodeError::ServerKeyMismatch)
        ));
    }
}
