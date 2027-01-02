//! Encrypted local model/API configuration vault backed by `paradox_crypto::EncryptedVault`.

use std::fmt;
use std::path::{Path, PathBuf};

use paradox_crypto::EncryptedVault;
use serde::{Deserialize, Serialize};
use url::Url;
use zeroize::Zeroize;

use crate::agent::policy::CommandPolicyMode;
use crate::config::default_vault_path;
use crate::error::NodeError;
use crate::url_guard::is_loopback_host;

/// Supported direct-from-laptop AI provider wire formats.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderKind {
    OpenAiCompat,
    Gemini,
    ModalQwen,
}

impl ProviderKind {
    pub fn label(self) -> &'static str {
        match self {
            ProviderKind::OpenAiCompat => "OpenAI-Compatible (OpenRouter / OpenAI / vLLM)",
            ProviderKind::Gemini => "Google Gemini REST",
            ProviderKind::ModalQwen => "Modal Qwen (Proxy Auth)",
        }
    }

    pub fn default_base_url(self) -> &'static str {
        match self {
            ProviderKind::OpenAiCompat => "https://openrouter.ai/api/v1",
            ProviderKind::Gemini => "https://generativelanguage.googleapis.com",
            ProviderKind::ModalQwen => "https://",
        }
    }
}

/// One model endpoint configuration. Secrets are redacted in `Debug` and zeroized on `Drop`.
#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ModelEndpointConfig {
    pub id: String,
    pub label: String,
    pub kind: ProviderKind,
    pub base_url: String,
    pub model: String,
    #[serde(default)]
    pub api_key: String,
    #[serde(default)]
    pub proxy_token_id: String,
    #[serde(default)]
    pub proxy_token_secret: String,
}

impl fmt::Debug for ModelEndpointConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ModelEndpointConfig")
            .field("id", &self.id)
            .field("label", &self.label)
            .field("kind", &self.kind)
            .field("base_url", &self.base_url)
            .field("model", &self.model)
            .field("api_key", &if self.api_key.is_empty() { "" } else { "[REDACTED]" })
            .field(
                "proxy_token_id",
                &if self.proxy_token_id.is_empty() { "" } else { "[REDACTED]" },
            )
            .field(
                "proxy_token_secret",
                &if self.proxy_token_secret.is_empty() { "" } else { "[REDACTED]" },
            )
            .finish()
    }
}

impl Drop for ModelEndpointConfig {
    fn drop(&mut self) {
        self.api_key.zeroize();
        self.proxy_token_id.zeroize();
        self.proxy_token_secret.zeroize();
    }
}

/// Normalize known provider model ID casing/prefixes so endpoints never reject lowercase aliases.
pub fn normalize_model_id(kind: ProviderKind, raw: &str) -> String {
    let trimmed = raw.trim();
    match kind {
        ProviderKind::ModalQwen | ProviderKind::OpenAiCompat => {
            let low = trimmed.to_ascii_lowercase();
            if low == "qwen4-35b-a3b" || low == "qwen/qwen4-35b-a3b" {
                "Qwen/Qwen4-35B-A3B".to_string()
            } else {
                trimmed.to_string()
            }
        }
        ProviderKind::Gemini => trimmed
            .trim_start_matches("models/")
            .trim()
            .to_string(),
    }
}

impl ModelEndpointConfig {
    pub fn is_configured(&self) -> bool {
        let model_ok = !self.model.trim().is_empty();
        match self.kind {
            ProviderKind::Gemini => model_ok && !self.api_key.trim().is_empty(),
            ProviderKind::ModalQwen => {
                let u = self.base_url.trim();
                model_ok
                    && ((u.starts_with("https://") && u.len() > "https://".len())
                        || (u.starts_with("http://") && u.len() > "http://".len()))
            }
            ProviderKind::OpenAiCompat => model_ok && !self.base_url.trim().is_empty(),
        }
    }

    pub fn validate(&self) -> Result<(), NodeError> {
        let normalized = normalize_model_id(self.kind, &self.model);
        if normalized.is_empty() {
            return Err(NodeError::Config(format!("{}: model ID is required", self.label)));
        }
        let url_to_check = if self.kind == ProviderKind::Gemini && self.base_url.trim().is_empty() {
            ProviderKind::Gemini.default_base_url()
        } else {
            self.base_url.trim()
        };
        validate_model_url(url_to_check)?;
        if self.kind == ProviderKind::Gemini && self.api_key.trim().is_empty() {
            return Err(NodeError::Config(format!("{}: Gemini API key is required", self.label)));
        }
        Ok(())
    }

    pub fn default_fast() -> Self {
        Self {
            id: "fast".to_string(),
            label: "System-1 Fast (Cursor Grounder)".to_string(),
            kind: ProviderKind::ModalQwen,
            base_url: String::new(),
            model: "Qwen/Qwen4-35B-A3B".to_string(),
            api_key: String::new(),
            proxy_token_id: String::new(),
            proxy_token_secret: String::new(),
        }
    }

    pub fn default_expert() -> Self {
        Self {
            id: "expert".to_string(),
            label: "System-2 Expert (Planner & QA Auditor)".to_string(),
            kind: ProviderKind::Gemini,
            base_url: ProviderKind::Gemini.default_base_url().to_string(),
            model: "gemini-3-flash-preview".to_string(),
            api_key: String::new(),
            proxy_token_id: String::new(),
            proxy_token_secret: String::new(),
        }
    }

    pub fn default_fallback() -> Self {
        Self {
            id: "fallback".to_string(),
            label: "Fallback Model".to_string(),
            kind: ProviderKind::Gemini,
            base_url: ProviderKind::Gemini.default_base_url().to_string(),
            model: "gemini-3.1-flash-lite".to_string(),
            api_key: String::new(),
            proxy_token_id: String::new(),
            proxy_token_secret: String::new(),
        }
    }
}

/// Persisted local-first desktop AI configuration stored in `EncryptedVault`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ModelVaultConfig {
    pub fast: ModelEndpointConfig,
    #[serde(default)]
    pub expert: Option<ModelEndpointConfig>,
    #[serde(default)]
    pub fallback: Option<ModelEndpointConfig>,
    #[serde(default)]
    pub remote_plugin_enabled: bool,
    #[serde(default)]
    pub remote_server_url: String,
    #[serde(default)]
    pub policy_mode: CommandPolicyMode,
}

impl Default for ModelVaultConfig {
    fn default() -> Self {
        Self {
            fast: ModelEndpointConfig::default_fast(),
            expert: Some(ModelEndpointConfig::default_expert()),
            fallback: Some(ModelEndpointConfig::default_fallback()),
            remote_plugin_enabled: false,
            remote_server_url: String::new(),
            policy_mode: CommandPolicyMode::AutonomousSafe,
        }
    }
}

impl ModelVaultConfig {
    pub fn validate(&self) -> Result<(), NodeError> {
        if self.fast.is_configured() || !self.fast.base_url.trim().is_empty() {
            self.fast.validate()?;
        }
        if let Some(exp) = &self.expert {
            if exp.is_configured() || !exp.api_key.trim().is_empty() {
                exp.validate()?;
            }
        }
        if let Some(fb) = &self.fallback {
            if fb.is_configured() || !fb.api_key.trim().is_empty() {
                fb.validate()?;
            }
        }
        Ok(())
    }

    /// Save strictly through Argon2id + ChaCha20-Poly1305 (`0600` on Unix).
    pub fn save(&self, path: &Path, passphrase: &str) -> Result<(), NodeError> {
        if passphrase.is_empty() {
            return Err(NodeError::Config("vault passphrase must not be empty".into()));
        }
        self.validate()?;
        EncryptedVault::save_json(path, passphrase, self)?;
        Ok(())
    }

    /// Load and decrypt without ever mutating or overwriting the file on error.
    pub fn load(path: &Path, passphrase: &str) -> Result<Self, NodeError> {
        if passphrase.is_empty() {
            return Err(NodeError::Config("vault passphrase must not be empty".into()));
        }
        let cfg: Self = EncryptedVault::load_json(path, passphrase)?;
        Ok(cfg)
    }
}

/// Default encrypted model configuration vault path alongside the node pairing vault.
pub fn default_model_vault_path() -> PathBuf {
    let base = default_vault_path();
    match base.parent() {
        Some(dir) => dir.join("models.vault.json"),
        None => PathBuf::from("models.vault.json"),
    }
}

/// Validate a custom model endpoint URL:
/// - Requires `https://`, or `http://` strictly for loopback hosts (`localhost`, `127.0.0.1`, `::1`)
/// - Rejects embedded credentials (`user:pass@host`), `file://`, and control characters.
pub fn validate_model_url(raw: &str) -> Result<String, NodeError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(NodeError::Config("model endpoint URL must not be empty".into()));
    }
    if trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err(NodeError::Config("model URL contains invalid whitespace or control chars".into()));
    }
    let parsed = Url::parse(trimmed)
        .map_err(|e| NodeError::Config(format!("invalid model URL: {e}")))?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(NodeError::Config("model URL must not embed credentials".into()));
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| NodeError::Config("model URL is missing host".into()))?;
    match parsed.scheme() {
        "https" => {}
        "http" if is_loopback_host(host) => {}
        "http" => {
            return Err(NodeError::Config(
                "non-loopback model URLs must use https://".into(),
            ));
        }
        other => {
            return Err(NodeError::Config(format!(
                "unsupported model URL scheme '{other}' (expected https://)"
            )));
        }
    }
    Ok(trimmed.trim_end_matches('/').to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn model_vault_roundtrip_and_redacted_debug() {
        let dir = std::env::temp_dir().join(format!("paradox-mv-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("models.vault.json");

        let mut cfg = ModelVaultConfig::default();
        cfg.fast.base_url = "https://example.modal.direct".into();
        cfg.fast.api_key = "mk-super-secret-123".into();
        cfg.fast.proxy_token_id = "wk-secret-id".into();
        cfg.fast.proxy_token_secret = "ws-secret-val".into();
        if let Some(exp) = cfg.expert.as_mut() {
            exp.api_key = "AIza-secret-gemini".into();
        }
        if let Some(fb) = cfg.fallback.as_mut() {
            fb.api_key = "AIza-secret-fallback".into();
        }

        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("mk-super-secret-123"));
        assert!(!dbg.contains("wk-secret-id"));
        assert!(!dbg.contains("ws-secret-val"));
        assert!(!dbg.contains("AIza-secret-gemini"));

        cfg.save(&path, "correct-horse-battery").unwrap();
        let loaded = ModelVaultConfig::load(&path, "correct-horse-battery").unwrap();
        assert_eq!(loaded.fast.api_key, "mk-super-secret-123");
        assert_eq!(loaded.policy_mode, CommandPolicyMode::AutonomousSafe);
        assert!(!loaded.remote_plugin_enabled);

        // Wrong passphrase must fail AND preserve the encrypted file untouched.
        let before = std::fs::read(&path).unwrap();
        assert!(ModelVaultConfig::load(&path, "wrong-passphrase").is_err());
        assert_eq!(std::fs::read(&path).unwrap(), before);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn normalize_qwen_id() {
        assert_eq!(
            normalize_model_id(ProviderKind::ModalQwen, "qwen4-35b-a3b"),
            "Qwen/Qwen4-35B-A3B"
        );
        assert_eq!(
            normalize_model_id(ProviderKind::ModalQwen, "QWEN/qwen4-35b-a3b"),
            "Qwen/Qwen4-35B-A3B"
        );
        assert_eq!(
            normalize_model_id(ProviderKind::Gemini, "models/gemini-3-flash-preview"),
            "gemini-3-flash-preview"
        );
        assert_eq!(
            normalize_model_id(ProviderKind::OpenAiCompat, " gpt-4o-mini "),
            "gpt-4o-mini"
        );
    }

    #[test]
    fn validate_model_url_enforces_https_and_no_creds() {
        assert!(validate_model_url("https://openrouter.ai/api/v1").is_ok());
        assert!(validate_model_url("http://127.0.0.1:8000/v1").is_ok());
        assert!(validate_model_url("http://localhost:11434/v1").is_ok());
        assert!(validate_model_url("http://evil.example/v1").is_err());
        assert!(validate_model_url("file:///etc/passwd").is_err());
        assert!(validate_model_url("https://user:pass@openrouter.ai/api/v1").is_err());
    }
}
