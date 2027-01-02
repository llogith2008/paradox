//! Zero-prompt OS-bound encrypted storage for PARADOX model/API configuration.
//!
//! - Windows (`scheme: "win_dpapi"`): PowerShell `ProtectedData::Protect/Unprotect` scoped to
//!   `CurrentUser`, with UTF-8 bytes transferred strictly over stdin/stdout and `CREATE_NO_WINDOW`.
//! - Linux/Unix (`scheme: "linux_local_v1"`): `paradox_crypto::EncryptedVault` keyed by a 32-byte
//!   secret stored in `secret-tool` (when available) or `<paradox_dir>/models.local.key` (`0600`).
//! - Never panics and never overwrites corrupt files on load error.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
#[cfg(target_os = "windows")]
use std::process::{Command, Stdio};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
#[cfg(not(target_os = "windows"))]
use paradox_crypto::{DeviceIdentity, EncryptedVault};
use serde::{Deserialize, Serialize};
use zeroize::Zeroizing;

use crate::agent::model_vault::{
    default_model_vault_path, normalize_model_id, ModelEndpointConfig, ModelVaultConfig,
    ProviderKind,
};
use crate::error::NodeError;

const ENVELOPE_VERSION: u8 = 1;
const OS_MODELS_FILENAME: &str = "models.osenc.json";
#[cfg(not(target_os = "windows"))]
const LINUX_KEY_FILENAME: &str = "models.local.key";
#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct OsSecretEnvelope {
    scheme: String,
    version: u8,
    ciphertext_b64: String,
}

/// Default zero-prompt OS-protected model config path (`<paradox_dir>/models.osenc.json`).
pub fn default_os_models_path() -> PathBuf {
    match default_model_vault_path().parent() {
        Some(dir) => dir.join(OS_MODELS_FILENAME),
        None => PathBuf::from(OS_MODELS_FILENAME),
    }
}

fn atomic_write_bytes(path: &Path, bytes: &[u8]) -> Result<(), NodeError> {
    let parent = path.parent().filter(|p| !p.as_os_str().is_empty());
    if let Some(dir) = parent {
        fs::create_dir_all(dir)
            .map_err(|e| NodeError::Config(format!("cannot create config dir: {e}")))?;
    }
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| NodeError::Config("invalid config file path".into()))?;
    let tmp = match parent {
        Some(dir) => dir.join(format!(".{name}.tmp.{}", uuid::Uuid::new_v4())),
        None => PathBuf::from(format!(".{name}.tmp.{}", uuid::Uuid::new_v4())),
    };
    let write_res = (|| -> Result<(), NodeError> {
        let mut opts = OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut f = opts
            .open(&tmp)
            .map_err(|e| NodeError::Config(format!("cannot open temp config file: {e}")))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = f.set_permissions(fs::Permissions::from_mode(0o600));
        }
        f.write_all(bytes)
            .map_err(|e| NodeError::Config(format!("cannot write config file: {e}")))?;
        f.sync_all()
            .map_err(|e| NodeError::Config(format!("cannot sync config file: {e}")))?;
        drop(f);
        fs::rename(&tmp, path)
            .map_err(|e| NodeError::Config(format!("cannot commit config file: {e}")))?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    write_res
}

fn normalize_vault_models(cfg: &mut ModelVaultConfig) {
    cfg.fast.model = normalize_model_id(cfg.fast.kind, &cfg.fast.model);
    if let Some(exp) = cfg.expert.as_mut() {
        exp.model = normalize_model_id(exp.kind, &exp.model);
    }
    if let Some(fb) = cfg.fallback.as_mut() {
        fb.model = normalize_model_id(fb.kind, &fb.model);
    }
}

#[cfg(target_os = "windows")]
fn run_dpapi_ps(script: &str, stdin_text: &str) -> Result<String, NodeError> {
    let mut cmd = Command::new("powershell.exe");
    cmd.args(["-NoProfile", "-NonInteractive", "-Command", script])
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd
        .spawn()
        .map_err(|e| NodeError::Config(format!("DPAPI helper spawn failed: {e}")))?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(stdin_text.as_bytes());
        let _ = stdin.flush();
    }
    let output = child
        .wait_with_output()
        .map_err(|e| NodeError::Config(format!("DPAPI helper failed: {e}")))?;
    if !output.status.success() {
        let err = String::from_utf8_lossy(&output.stderr);
        let snippet: String = err.trim().chars().take(180).collect();
        return Err(NodeError::Config(format!("DPAPI operation failed: {snippet}")));
    }
    Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
}

#[cfg(target_os = "windows")]
fn dpapi_protect(plaintext: &[u8]) -> Result<String, NodeError> {
    let b64_in = STANDARD.encode(plaintext);
    let script = concat!(
        "$ErrorActionPreference='Stop'; ",
        "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; ",
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; ",
        "Add-Type -AssemblyName System.Security; ",
        "$raw=[Console]::In.ReadToEnd().Trim(); ",
        "$bytes=[Convert]::FromBase64String($raw); ",
        "$enc=[System.Security.Cryptography.ProtectedData]::Protect($bytes,$null,[System.Security.Cryptography.DataProtectionScope]::CurrentUser); ",
        "[Convert]::ToBase64String($enc)"
    );
    run_dpapi_ps(script, &b64_in)
}

#[cfg(target_os = "windows")]
fn dpapi_unprotect(ciphertext_b64: &str) -> Result<Zeroizing<Vec<u8>>, NodeError> {
    let script = concat!(
        "$ErrorActionPreference='Stop'; ",
        "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; ",
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; ",
        "Add-Type -AssemblyName System.Security; ",
        "$raw=[Console]::In.ReadToEnd().Trim(); ",
        "$enc=[Convert]::FromBase64String($raw); ",
        "$dec=[System.Security.Cryptography.ProtectedData]::Unprotect($enc,$null,[System.Security.Cryptography.DataProtectionScope]::CurrentUser); ",
        "[Convert]::ToBase64String($dec)"
    );
    let plain_b64 = run_dpapi_ps(script, ciphertext_b64)?;
    let bytes = STANDARD
        .decode(plain_b64.trim())
        .map_err(|e| NodeError::Config(format!("DPAPI output decode failed: {e}")))?;
    Ok(Zeroizing::new(bytes))
}

#[cfg(not(target_os = "windows"))]
fn try_secret_tool_lookup() -> Option<String> {
    let out = std::process::Command::new("secret-tool")
        .args(["lookup", "service", "paradox", "account", "models-key"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let val = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if val.len() >= 16 {
        Some(val)
    } else {
        None
    }
}

#[cfg(not(target_os = "windows"))]
fn load_or_create_linux_key(config_path: &Path, create_if_missing: bool) -> Result<Zeroizing<String>, NodeError> {
    if let Some(k) = try_secret_tool_lookup() {
        return Ok(Zeroizing::new(k));
    }
    let key_path = match config_path.parent().filter(|p| !p.as_os_str().is_empty()) {
        Some(dir) => dir.join(LINUX_KEY_FILENAME),
        None => PathBuf::from(LINUX_KEY_FILENAME),
    };
    if key_path.is_file() {
        let raw = fs::read_to_string(&key_path)
            .map_err(|e| NodeError::Config(format!("cannot read local key file: {e}")))?;
        let trimmed = raw.trim().to_string();
        if trimmed.len() < 16 {
            return Err(NodeError::Config("local key file is corrupted or too short".into()));
        }
        return Ok(Zeroizing::new(trimmed));
    }
    if !create_if_missing {
        return Err(NodeError::Config("local key file missing for models.osenc.json".into()));
    }
    let seed = DeviceIdentity::generate().seed_bytes();
    let encoded = STANDARD.encode(seed);
    atomic_write_bytes(&key_path, encoded.as_bytes())?;
    Ok(Zeroizing::new(encoded))
}

/// Save model config with zero-prompt OS-bound encryption (`win_dpapi` on Windows, `linux_local_v1` on Unix).
pub fn save_os_models(path: &Path, cfg: &ModelVaultConfig) -> Result<(), NodeError> {
    let mut normalized = cfg.clone();
    normalize_vault_models(&mut normalized);
    normalized.validate()?;

    #[cfg(target_os = "windows")]
    {
        let plaintext = Zeroizing::new(
            serde_json::to_vec(&normalized)
                .map_err(|e| NodeError::Config(format!("model config serialize failed: {e}")))?,
        );
        let ct_b64 = dpapi_protect(&plaintext)?;
        let env = OsSecretEnvelope {
            scheme: "win_dpapi".to_string(),
            version: ENVELOPE_VERSION,
            ciphertext_b64: ct_b64,
        };
        let encoded = serde_json::to_vec_pretty(&env)
            .map_err(|e| NodeError::Config(format!("envelope serialize failed: {e}")))?;
        atomic_write_bytes(path, &encoded)
    }

    #[cfg(not(target_os = "windows"))]
    {
        let key = load_or_create_linux_key(path, true)?;
        let tmp_vault = path.with_extension(format!("vault.tmp.{}", uuid::Uuid::new_v4()));
        let res = (|| -> Result<(), NodeError> {
            EncryptedVault::save_json(&tmp_vault, &key, &normalized)
                .map_err(|e| NodeError::Config(format!("local encrypt failed: {e}")))?;
            let vault_bytes = fs::read(&tmp_vault)
                .map_err(|e| NodeError::Config(format!("cannot read temp vault: {e}")))?;
            let env = OsSecretEnvelope {
                scheme: "linux_local_v1".to_string(),
                version: ENVELOPE_VERSION,
                ciphertext_b64: STANDARD.encode(vault_bytes),
            };
            let encoded = serde_json::to_vec_pretty(&env)
                .map_err(|e| NodeError::Config(format!("envelope serialize failed: {e}")))?;
            atomic_write_bytes(path, &encoded)
        })();
        let _ = fs::remove_file(&tmp_vault);
        res
    }
}

/// Load OS-bound encrypted model config. Returns `Ok(None)` when absent; never modifies corrupt files.
pub fn load_os_models(path: &Path) -> Result<Option<ModelVaultConfig>, NodeError> {
    if !path.exists() {
        return Ok(None);
    }
    let raw = fs::read(path)
        .map_err(|e| NodeError::Config(format!("cannot read {}: {e}", path.display())))?;
    let env: OsSecretEnvelope = serde_json::from_slice(&raw)
        .map_err(|e| NodeError::Config(format!("corrupt model config envelope: {e}")))?;
    if env.version != ENVELOPE_VERSION {
        return Err(NodeError::Config(format!(
            "unsupported model config envelope version {}",
            env.version
        )));
    }

    let mut cfg: ModelVaultConfig = match env.scheme.as_str() {
        #[cfg(target_os = "windows")]
        "win_dpapi" => {
            let plaintext = dpapi_unprotect(&env.ciphertext_b64)?;
            serde_json::from_slice(&plaintext)
                .map_err(|e| NodeError::Config(format!("corrupt decrypted model config: {e}")))?
        }
        #[cfg(not(target_os = "windows"))]
        "linux_local_v1" => {
            let key = load_or_create_linux_key(path, false)?;
            let vault_bytes = STANDARD
                .decode(env.ciphertext_b64.trim())
                .map_err(|e| NodeError::Config(format!("corrupt ciphertext base64: {e}")))?;
            let tmp_vault = std::env::temp_dir().join(format!("paradox-mv-{}.json", uuid::Uuid::new_v4()));
            let write_res = fs::write(&tmp_vault, &vault_bytes)
                .map_err(|e| NodeError::Config(format!("temp decrypt write failed: {e}")));
            if let Err(e) = write_res {
                let _ = fs::remove_file(&tmp_vault);
                return Err(e);
            }
            let loaded = EncryptedVault::load_json::<ModelVaultConfig>(&tmp_vault, &key)
                .map_err(|e| NodeError::Config(format!("local decrypt failed: {e}")));
            let _ = fs::remove_file(&tmp_vault);
            loaded?
        }
        other => {
            return Err(NodeError::Config(format!(
                "model config scheme '{other}' is not supported on {}",
                std::env::consts::OS
            )));
        }
    };

    normalize_vault_models(&mut cfg);
    Ok(Some(cfg))
}

/// Migrate a legacy passphrase-locked `models.vault.json` once into zero-prompt `models.osenc.json`.
pub fn migrate_legacy_vault(
    vault_path: &Path,
    passphrase: &str,
    out_path: &Path,
) -> Result<ModelVaultConfig, NodeError> {
    let mut cfg = ModelVaultConfig::load(vault_path, passphrase)?;
    normalize_vault_models(&mut cfg);
    save_os_models(out_path, &cfg)?;
    Ok(cfg)
}

/// Parse a local `.env` file into a normalized `ModelVaultConfig` (explicit user-triggered import).
pub fn import_from_env_file(path: &Path) -> Result<ModelVaultConfig, NodeError> {
    let raw = fs::read_to_string(path)
        .map_err(|e| NodeError::Config(format!("cannot read .env file: {e}")))?;
    let mut modal_url = String::new();
    let mut modal_model = String::new();
    let mut modal_key = String::new();
    let mut modal_id = String::new();
    let mut modal_secret = String::new();
    let mut gemini_key = String::new();
    let mut gemini_model = String::new();
    let mut openai_url = String::new();
    let mut openai_key = String::new();
    let mut openai_model = String::new();

    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let body = trimmed.strip_prefix("export ").unwrap_or(trimmed);
        let Some((k, v)) = body.split_once('=') else {
            continue;
        };
        let key = k.trim().to_ascii_uppercase();
        let val = v.trim().trim_matches('"').trim_matches('\'').trim().to_string();
        if val.is_empty() {
            continue;
        }
        match key.as_str() {
            "MODAL_BASE_URL" | "QWEN_BASE_URL" => modal_url = val,
            "MODAL_MODEL" | "QWEN_MODEL" => modal_model = val,
            "MODAL_API_KEY" | "QWEN_API_KEY" => modal_key = val,
            "MODAL_KEY" | "MODAL_TOKEN_ID" => modal_id = val,
            "MODAL_SECRET" | "MODAL_TOKEN_SECRET" => modal_secret = val,
            "GEMINI_API_KEY" | "GOOGLE_API_KEY" => gemini_key = val,
            "GEMINI_MODEL" => gemini_model = val,
            "OPENAI_BASE_URL" | "OPENROUTER_BASE_URL" => openai_url = val,
            "OPENAI_API_KEY" | "OPENROUTER_API_KEY" => openai_key = val,
            "OPENAI_MODEL" | "OPENROUTER_MODEL" => openai_model = val,
            _ => {}
        }
    }

    let mut cfg = ModelVaultConfig::default();
    if !modal_url.is_empty() {
        cfg.fast.kind = ProviderKind::ModalQwen;
        cfg.fast.base_url = modal_url;
        cfg.fast.model = normalize_model_id(
            ProviderKind::ModalQwen,
            if modal_model.is_empty() {
                "Qwen/Qwen4-35B-A3B"
            } else {
                &modal_model
            },
        );
        cfg.fast.api_key = modal_key;
        cfg.fast.proxy_token_id = modal_id;
        cfg.fast.proxy_token_secret = modal_secret;
    } else if !openai_key.is_empty() || !openai_url.is_empty() {
        cfg.fast.kind = ProviderKind::OpenAiCompat;
        cfg.fast.base_url = if openai_url.is_empty() {
            ProviderKind::OpenAiCompat.default_base_url().to_string()
        } else {
            openai_url.clone()
        };
        cfg.fast.model = if openai_model.is_empty() {
            "gpt-4o-mini".to_string()
        } else {
            openai_model.clone()
        };
        cfg.fast.api_key = openai_key.clone();
    }

    if !gemini_key.is_empty() {
        let mut exp = ModelEndpointConfig::default_expert();
        exp.api_key = gemini_key.clone();
        if !gemini_model.is_empty() {
            exp.model = normalize_model_id(ProviderKind::Gemini, &gemini_model);
        }
        cfg.expert = Some(exp);
        if cfg.fast.base_url.trim().is_empty() {
            cfg.fast.kind = ProviderKind::Gemini;
            cfg.fast.base_url = ProviderKind::Gemini.default_base_url().to_string();
            cfg.fast.model = if gemini_model.is_empty() {
                "gemini-3-flash-preview".to_string()
            } else {
                normalize_model_id(ProviderKind::Gemini, &gemini_model)
            };
            cfg.fast.api_key = gemini_key;
        }
    }

    normalize_vault_models(&mut cfg);
    cfg.validate()?;
    Ok(cfg)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn corrupt_file_is_preserved_and_nonfatal() {
        let dir = std::env::temp_dir().join(format!("paradox-osenc-bad-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("models.osenc.json");
        let junk = b"{bad json";
        fs::write(&path, junk).unwrap();

        assert!(load_os_models(&path).is_err());
        assert_eq!(fs::read(&path).unwrap(), junk);
        assert!(load_os_models(&dir.join("missing.json")).unwrap().is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn envelope_roundtrip_and_env_import() {
        let dir = std::env::temp_dir().join(format!("paradox-osenc-rt-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        let env_path = dir.join(".env");
        fs::write(
            &env_path,
            "MODAL_BASE_URL=https://example.modal.direct\n\
             MODAL_MODEL=qwen4-35b-a3b\n\
             MODAL_API_KEY=mk-test-123456\n\
             GEMINI_API_KEY=AIza-test-999999\n",
        )
        .unwrap();

        let imported = import_from_env_file(&env_path).unwrap();
        assert_eq!(imported.fast.model, "Qwen/Qwen4-35B-A3B");
        assert_eq!(imported.fast.base_url, "https://example.modal.direct");
        assert_eq!(imported.expert.as_ref().unwrap().api_key, "AIza-test-999999");

        let out_path = dir.join("models.osenc.json");
        save_os_models(&out_path, &imported).unwrap();
        let raw_on_disk = fs::read_to_string(&out_path).unwrap();
        assert!(!raw_on_disk.contains("mk-test-123456"));
        assert!(!raw_on_disk.contains("AIza-test-999999"));

        let loaded = load_os_models(&out_path).unwrap().unwrap();
        assert_eq!(loaded.fast.model, "Qwen/Qwen4-35B-A3B");
        assert_eq!(loaded.fast.api_key, "mk-test-123456");
        assert_eq!(loaded.expert.as_ref().unwrap().api_key, "AIza-test-999999");

        // Legacy vault migration works too.
        let legacy = dir.join("models.vault.json");
        imported.save(&legacy, "legacy-pass-123").unwrap();
        let migrated_out = dir.join("migrated.osenc.json");
        let migrated = migrate_legacy_vault(&legacy, "legacy-pass-123", &migrated_out).unwrap();
        assert_eq!(migrated.fast.model, "Qwen/Qwen4-35B-A3B");
        assert!(load_os_models(&migrated_out).unwrap().is_some());

        let _ = fs::remove_dir_all(&dir);
    }
}
