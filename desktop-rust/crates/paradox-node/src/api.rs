//! REST client for PARADOX owner auth, TOTP 2FA, device pairing, and node control.

use std::fmt;
use std::time::Duration;

use reqwest::redirect::Policy;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::json;
use url::Url;
use zeroize::Zeroize;

use crate::error::{sanitize_error_text, NodeError};
use crate::url_guard::{is_loopback_host, validate_transport_url_with_opts};

const REQUEST_TIMEOUT: Duration = Duration::from_secs(20);
const CHAT_TIMEOUT: Duration = Duration::from_secs(120);

/// Public server Ed25519 key info returned by `GET /api/auth/server-key`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ServerKeyInfo {
    pub protocol: String,
    pub server_ed25519_pub_b64: String,
    pub fingerprint: String,
    pub bootstrapped: bool,
    pub totp_enabled: bool,
}

/// Response from `POST /api/auth/bootstrap`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct BootstrapResponse {
    pub username: String,
    pub bootstrapped: bool,
    pub totp_enabled: bool,
    pub server_ed25519_pub_b64: String,
    pub fingerprint: String,
}

/// Response from `POST /api/auth/login` or `POST /api/auth/refresh`.
#[derive(Clone, Deserialize, Serialize)]
pub struct LoginResponse {
    pub access_token: String,
    pub refresh_token: String,
    pub expires_in: u64,
    pub session_id: String,
    pub username: String,
    pub totp_enabled: bool,
}

impl fmt::Debug for LoginResponse {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LoginResponse")
            .field("access_token", &"[REDACTED]")
            .field("refresh_token", &"[REDACTED]")
            .field("expires_in", &self.expires_in)
            .field("session_id", &self.session_id)
            .field("username", &self.username)
            .field("totp_enabled", &self.totp_enabled)
            .finish()
    }
}

impl Drop for LoginResponse {
    fn drop(&mut self) {
        self.access_token.zeroize();
        self.refresh_token.zeroize();
    }
}

/// Response from `POST /api/auth/logout`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct LogoutResponse {
    pub ok: bool,
    pub revoked: bool,
}

/// Response from `POST /api/auth/totp/setup`.
#[derive(Clone, Deserialize, Serialize)]
pub struct TotpSetupResponse {
    pub secret: String,
    pub otpauth_uri: String,
    pub totp_enabled: bool,
}

impl fmt::Debug for TotpSetupResponse {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TotpSetupResponse")
            .field("secret", &"[REDACTED]")
            .field("otpauth_uri", &"[REDACTED]")
            .field("totp_enabled", &self.totp_enabled)
            .finish()
    }
}

impl Drop for TotpSetupResponse {
    fn drop(&mut self) {
        self.secret.zeroize();
        self.otpauth_uri.zeroize();
    }
}

/// Response from `POST /api/auth/totp/enable`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct TotpStatusResponse {
    pub ok: bool,
    pub totp_enabled: bool,
}

/// Host metadata submitted during device pairing.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DeviceInfo {
    pub os: String,
    pub arch: String,
    pub capabilities: Vec<String>,
}

impl DeviceInfo {
    pub fn current_host(capabilities: Vec<String>) -> Self {
        Self {
            os: std::env::consts::OS.to_string(),
            arch: std::env::consts::ARCH.to_string(),
            capabilities,
        }
    }
}

/// Response from `POST /api/devices/pair`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PairDeviceResponse {
    pub device_id: String,
    pub server_ed25519_pub_b64: String,
    pub fingerprint: String,
    pub ws_path: String,
}

/// Public device record from `GET /api/devices`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PairedDevice {
    pub device_id: String,
    pub device_name: String,
    pub os: String,
    pub arch: String,
    pub ed25519_pub_b64: String,
    pub fingerprint: String,
    #[serde(default)]
    pub capabilities: Vec<String>,
    pub created_at: i64,
    pub last_seen_at: Option<i64>,
    pub revoked_at: Option<i64>,
    pub revoked: bool,
}

/// Response from `POST /api/devices/{device_id}/revoke`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct RevokeDeviceResponse {
    pub ok: bool,
    pub device_id: String,
    pub revoked: bool,
    pub disconnected: bool,
}

/// Connected node session entry from `GET /api/nodes`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct NodeSessionInfo {
    pub device_id: String,
    pub session_id: String,
    #[serde(default)]
    pub metadata: serde_json::Value,
    pub connected_at: f64,
    pub last_seen_ms: i64,
    #[serde(default)]
    pub pending_rpcs: usize,
    pub last_delta: Option<serde_json::Value>,
    #[serde(default)]
    pub stats: serde_json::Value,
}

/// Response from `GET /api/nodes`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct NodesResponse {
    pub default_target: String,
    pub nodes: Vec<NodeSessionInfo>,
}

/// Response from `POST /api/nodes/target`.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SetTargetResponse {
    pub ok: bool,
    pub default_target: String,
    pub connected: bool,
}

#[derive(Deserialize)]
struct DevicesEnvelope {
    devices: Vec<PairedDevice>,
}

/// TLS-enforcing HTTP client for PARADOX authentication, pairing, and control endpoints.
pub struct AuthClient {
    base_url: Url,
    http: Client,
    allow_insecure_dev: bool,
}

impl fmt::Debug for AuthClient {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AuthClient")
            .field("base_url", &self.base_url.as_str())
            .field("allow_insecure_dev", &self.allow_insecure_dev)
            .finish()
    }
}

impl AuthClient {
    /// Create a strict `AuthClient` enforcing HTTPS for non-loopback hosts.
    pub fn new(base_url: &str) -> Result<Self, NodeError> {
        Self::new_with_opts(base_url, false)
    }

    /// Create an `AuthClient` with explicit `allow_insecure_dev` (must remain `false` in production).
    pub fn new_with_opts(base_url: &str, allow_insecure_dev: bool) -> Result<Self, NodeError> {
        let mut parsed = validate_transport_url_with_opts(base_url, allow_insecure_dev)?;
        match parsed.scheme() {
            "http" | "https" => {}
            "ws" => {
                parsed
                    .set_scheme("http")
                    .map_err(|_| NodeError::InvalidUrl("failed to normalize ws scheme".into()))?;
            }
            "wss" => {
                parsed
                    .set_scheme("https")
                    .map_err(|_| NodeError::InvalidUrl("failed to normalize wss scheme".into()))?;
            }
            other => {
                return Err(NodeError::InvalidUrl(format!(
                    "unsupported HTTP base URL scheme '{other}'"
                )));
            }
        }
        parsed.set_query(None);
        parsed.set_fragment(None);

        let redirect_allow_insecure = allow_insecure_dev;
        let redirect_policy = Policy::custom(move |attempt| {
            if attempt.previous().len() >= 5 {
                return attempt.error("too many redirects");
            }
            let target = attempt.url();
            let host = target.host_str().unwrap_or("");
            match target.scheme() {
                "https" => attempt.follow(),
                "http" if is_loopback_host(host) || redirect_allow_insecure => {
                    // Never follow a downgrade from HTTPS to HTTP.
                    if attempt
                        .previous()
                        .last()
                        .map(|u| u.scheme() == "https")
                        .unwrap_or(false)
                    {
                        attempt.error("refusing HTTPS-to-HTTP redirect downgrade")
                    } else {
                        attempt.follow()
                    }
                }
                _ => attempt.error("refusing redirect to insecure transport"),
            }
        });

        let http = Client::builder()
            .timeout(REQUEST_TIMEOUT)
            .redirect(redirect_policy)
            .build()
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &[])))?;

        Ok(Self {
            base_url: parsed,
            http,
            allow_insecure_dev,
        })
    }

    pub fn base_url(&self) -> &Url {
        &self.base_url
    }

    fn endpoint(&self, path: &str) -> Result<Url, NodeError> {
        let mut url = self.base_url.clone();
        let base_path = url.path().trim_end_matches('/').to_string();
        let rel = path.trim_start_matches('/');
        let joined = if base_path.is_empty() {
            format!("/{rel}")
        } else {
            format!("{base_path}/{rel}")
        };
        url.set_path(&joined);
        Ok(url)
    }

    fn validate_path_id(id: &str) -> Result<&str, NodeError> {
        let clean = id.trim();
        if clean.is_empty()
            || clean.contains('/')
            || clean.contains('\\')
            || clean.contains("..")
            || clean.contains('?')
            || clean.contains('#')
        {
            return Err(NodeError::Config("invalid device_id".into()));
        }
        Ok(clean)
    }

    async fn parse_response<T: serde::de::DeserializeOwned>(
        resp: reqwest::Response,
        secrets: &[&str],
    ) -> Result<T, NodeError> {
        let status = resp.status();
        let text = resp
            .text()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), secrets)))?;
        if !status.is_success() {
            let detail = serde_json::from_str::<serde_json::Value>(&text)
                .ok()
                .and_then(|v| {
                    v.get("detail")
                        .or_else(|| v.get("error"))
                        .and_then(|d| d.as_str())
                        .map(str::to_string)
                })
                .unwrap_or_else(|| {
                    if text.trim().is_empty() {
                        status
                            .canonical_reason()
                            .unwrap_or("request failed")
                            .to_string()
                    } else {
                        text
                    }
                });
            return Err(NodeError::Api {
                status: status.as_u16(),
                detail: sanitize_error_text(&detail, secrets),
            });
        }
        serde_json::from_str::<T>(&text).map_err(|e| {
            NodeError::Protocol(format!(
                "invalid JSON response: {}",
                sanitize_error_text(&e.to_string(), secrets)
            ))
        })
    }

    pub async fn server_key(&self) -> Result<ServerKeyInfo, NodeError> {
        let url = self.endpoint("/api/auth/server-key")?;
        let resp = self
            .http
            .get(url)
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &[])))?;
        Self::parse_response(resp, &[]).await
    }

    pub async fn bootstrap(
        &self,
        username: &str,
        password: &str,
    ) -> Result<BootstrapResponse, NodeError> {
        let url = self.endpoint("/api/auth/bootstrap")?;
        let secrets = [password];
        let resp = self
            .http
            .post(url)
            .json(&json!({ "username": username, "password": password }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn login(
        &self,
        username: &str,
        password: &str,
        totp_code: Option<&str>,
        device_label: Option<&str>,
    ) -> Result<LoginResponse, NodeError> {
        let url = self.endpoint("/api/auth/login")?;
        let totp = totp_code.unwrap_or("");
        let label = device_label.unwrap_or("");
        let secrets = [password, totp];
        let resp = self
            .http
            .post(url)
            .json(&json!({
                "username": username,
                "password": password,
                "totp_code": totp,
                "device_label": label,
            }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn refresh(&self, refresh_token: &str) -> Result<LoginResponse, NodeError> {
        let url = self.endpoint("/api/auth/refresh")?;
        let secrets = [refresh_token];
        let resp = self
            .http
            .post(url)
            .json(&json!({ "refresh_token": refresh_token }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn logout(&self, access_token: &str) -> Result<LogoutResponse, NodeError> {
        let url = self.endpoint("/api/auth/logout")?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn setup_totp(&self, access_token: &str) -> Result<TotpSetupResponse, NodeError> {
        let url = self.endpoint("/api/auth/totp/setup")?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn enable_totp(
        &self,
        access_token: &str,
        code: &str,
    ) -> Result<TotpStatusResponse, NodeError> {
        let url = self.endpoint("/api/auth/totp/enable")?;
        let secrets = [access_token, code];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .json(&json!({ "code": code }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn pair_device(
        &self,
        access_token: &str,
        device_name: &str,
        info: &DeviceInfo,
        ed25519_pub_b64: &str,
    ) -> Result<PairDeviceResponse, NodeError> {
        let url = self.endpoint("/api/devices/pair")?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .json(&json!({
                "device_name": device_name,
                "os": info.os,
                "arch": info.arch,
                "ed25519_pub_b64": ed25519_pub_b64,
                "capabilities": info.capabilities,
            }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn list_devices(&self, access_token: &str) -> Result<Vec<PairedDevice>, NodeError> {
        let url = self.endpoint("/api/devices")?;
        let secrets = [access_token];
        let resp = self
            .http
            .get(url)
            .bearer_auth(access_token)
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        let env: DevicesEnvelope = Self::parse_response(resp, &secrets).await?;
        Ok(env.devices)
    }

    pub async fn revoke_device(
        &self,
        access_token: &str,
        device_id: &str,
    ) -> Result<RevokeDeviceResponse, NodeError> {
        let id = Self::validate_path_id(device_id)?;
        let url = self.endpoint(&format!("/api/devices/{id}/revoke"))?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn send_chat(
        &self,
        access_token: &str,
        message: &str,
    ) -> Result<serde_json::Value, NodeError> {
        let url = self.endpoint("/api/chat")?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .timeout(CHAT_TIMEOUT)
            .bearer_auth(access_token)
            .json(&json!({ "message": message, "source": "desktop" }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn set_target(
        &self,
        access_token: &str,
        target: &str,
    ) -> Result<SetTargetResponse, NodeError> {
        let url = self.endpoint("/api/nodes/target")?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .json(&json!({ "target": target }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn list_nodes(&self, access_token: &str) -> Result<NodesResponse, NodeError> {
        let url = self.endpoint("/api/nodes")?;
        let secrets = [access_token];
        let resp = self
            .http
            .get(url)
            .bearer_auth(access_token)
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }

    pub async fn barge_in(
        &self,
        access_token: &str,
        device_id: &str,
        reason: &str,
    ) -> Result<serde_json::Value, NodeError> {
        let id = Self::validate_path_id(device_id)?;
        let url = self.endpoint(&format!("/api/nodes/{id}/barge-in"))?;
        let secrets = [access_token];
        let resp = self
            .http
            .post(url)
            .bearer_auth(access_token)
            .json(&json!({ "reason": reason }))
            .send()
            .await
            .map_err(|e| NodeError::Http(sanitize_error_text(&e.to_string(), &secrets)))?;
        Self::parse_response(resp, &secrets).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn auth_client_enforces_tls_and_redacts_secrets() {
        assert!(AuthClient::new("http://remote.example.com").is_err());
        assert!(AuthClient::new("ws://remote.example.com/ws/node").is_err());
        assert!(AuthClient::new("https://remote.example.com").is_ok());
        assert!(AuthClient::new("http://127.0.0.1:8787").is_ok());

        let login = LoginResponse {
            access_token: "p1.secret-access-token".into(),
            refresh_token: "secret-refresh-token".into(),
            expires_in: 900,
            session_id: "sid".into(),
            username: "owner".into(),
            totp_enabled: false,
        };
        let dbg = format!("{login:?}");
        assert!(!dbg.contains("secret-access-token"));
        assert!(!dbg.contains("secret-refresh-token"));
        assert!(dbg.contains("[REDACTED]"));

        assert!(AuthClient::validate_path_id("../admin").is_err());
        assert!(AuthClient::validate_path_id("dev/1").is_err());
        assert!(AuthClient::validate_path_id("dev-123").is_ok());

        let redacted = sanitize_error_text("bad token p1.xyz here", &["p1.xyz"]);
        assert_eq!(redacted, "bad token [REDACTED] here");
    }
}
