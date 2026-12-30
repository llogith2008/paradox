//! Encrypted JSON file vault backed by Argon2id + ChaCha20-Poly1305 with atomic 0600 writes.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::Path;

use argon2::Argon2;
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use chacha20poly1305::aead::{Aead, KeyInit};
use chacha20poly1305::{ChaCha20Poly1305, Key, Nonce};
use rand::rngs::OsRng;
use rand::RngCore;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use uuid::Uuid;
use zeroize::Zeroizing;

use crate::CryptoError;

const VAULT_VERSION: u8 = 1;

#[derive(Serialize, Deserialize)]
struct VaultEnvelope {
    v: u8,
    salt_b64: String,
    nonce_b64: String,
    ct_b64: String,
}

fn derive_vault_key(passphrase: &str, salt: &[u8; 16]) -> Result<Zeroizing<[u8; 32]>, CryptoError> {
    let pw = Zeroizing::new(passphrase.as_bytes().to_vec());
    let mut key = Zeroizing::new([0u8; 32]);
    Argon2::default()
        .hash_password_into(&pw, salt, &mut *key)
        .map_err(|e| CryptoError::Argon2(e.to_string()))?;
    Ok(key)
}

fn decode_b64_exact<const N: usize>(field: &str, b64: &str) -> Result<[u8; N], CryptoError> {
    let bytes = STANDARD.decode(b64)?;
    if bytes.len() != N {
        return Err(CryptoError::VaultFormat(format!(
            "{field} must be {N} bytes, got {}",
            bytes.len()
        )));
    }
    let mut out = [0u8; N];
    out.copy_from_slice(&bytes);
    Ok(out)
}

pub struct EncryptedVault;

impl EncryptedVault {
    pub fn save_json<T: Serialize>(
        path: &Path,
        passphrase: &str,
        value: &T,
    ) -> Result<(), CryptoError> {
        let plaintext = Zeroizing::new(serde_json::to_vec(value)?);
        let mut salt = [0u8; 16];
        let mut nonce = [0u8; 12];
        OsRng.fill_bytes(&mut salt);
        OsRng.fill_bytes(&mut nonce);

        let key = derive_vault_key(passphrase, &salt)?;
        let cipher = ChaCha20Poly1305::new(Key::from_slice(&*key));
        let ciphertext = cipher
            .encrypt(Nonce::from_slice(&nonce), plaintext.as_slice())
            .map_err(|_| CryptoError::Aead)?;

        let envelope = VaultEnvelope {
            v: VAULT_VERSION,
            salt_b64: STANDARD.encode(salt),
            nonce_b64: STANDARD.encode(nonce),
            ct_b64: STANDARD.encode(ciphertext),
        };
        let encoded = serde_json::to_vec(&envelope)?;

        let parent = path.parent().filter(|p| !p.as_os_str().is_empty());
        if let Some(dir) = parent {
            fs::create_dir_all(dir)?;
        }
        let file_name = path
            .file_name()
            .and_then(|n| n.to_str())
            .ok_or_else(|| CryptoError::VaultFormat("vault path has no valid file name".into()))?;
        let tmp_name = format!(".{file_name}.tmp.{}", Uuid::new_v4());
        let tmp_path = match parent {
            Some(dir) => dir.join(tmp_name),
            None => Path::new(&tmp_name).to_path_buf(),
        };

        let write_result = (|| -> Result<(), CryptoError> {
            let mut opts = OpenOptions::new();
            opts.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.mode(0o600);
            }
            let mut file = opts.open(&tmp_path)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                file.set_permissions(fs::Permissions::from_mode(0o600))?;
            }
            file.write_all(&encoded)?;
            file.sync_all()?;
            drop(file);
            fs::rename(&tmp_path, path)?;
            Ok(())
        })();

        if write_result.is_err() {
            let _ = fs::remove_file(&tmp_path);
        }
        write_result
    }

    pub fn load_json<T: DeserializeOwned>(path: &Path, passphrase: &str) -> Result<T, CryptoError> {
        let raw = fs::read(path)?;
        let envelope: VaultEnvelope = serde_json::from_slice(&raw)?;
        if envelope.v != VAULT_VERSION {
            return Err(CryptoError::VaultFormat(format!(
                "unsupported vault version: {}",
                envelope.v
            )));
        }
        let salt = decode_b64_exact::<16>("salt_b64", &envelope.salt_b64)?;
        let nonce = decode_b64_exact::<12>("nonce_b64", &envelope.nonce_b64)?;
        let ciphertext = STANDARD.decode(&envelope.ct_b64)?;

        let key = derive_vault_key(passphrase, &salt)?;
        let cipher = ChaCha20Poly1305::new(Key::from_slice(&*key));
        let plaintext = Zeroizing::new(
            cipher
                .decrypt(Nonce::from_slice(&nonce), ciphertext.as_slice())
                .map_err(|_| CryptoError::Aead)?,
        );
        let value = serde_json::from_slice(&plaintext)?;
        Ok(value)
    }
}
