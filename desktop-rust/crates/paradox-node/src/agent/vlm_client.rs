//! Native async HTTP client for OpenAI-compatible, Modal Qwen, and Gemini REST vision/chat APIs.

use std::time::{Duration, Instant};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use futures_util::future::BoxFuture;
use reqwest::header::{HeaderMap, HeaderValue, AUTHORIZATION, CONTENT_TYPE, USER_AGENT};
use serde_json::{json, Value};

use crate::agent::model_vault::{
    normalize_model_id, validate_model_url, ModelEndpointConfig, ProviderKind,
};
use crate::error::NodeError;

/// Which brain handles a vision or reasoning call.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VisionTier {
    Fast,
    Expert,
}

impl VisionTier {
    pub fn as_str(self) -> &'static str {
        match self {
            VisionTier::Fast => "fast",
            VisionTier::Expert => "expert",
        }
    }
}

/// Unified response returned by any VLM or chat backend.
#[derive(Debug, Clone)]
pub struct VlmResponse {
    pub text: String,
    pub provider: String,
    pub model: String,
    pub tier: VisionTier,
    pub latency_ms: u64,
    pub used_fallback: bool,
}

/// Mockable async trait for vision and chat inference (uses `BoxFuture` to avoid extra crates).
pub trait VlmBackend: Send + Sync {
    fn id(&self) -> &str;
    fn model(&self) -> &str;
    fn is_configured(&self) -> bool;

    fn analyze_image<'a>(
        &'a self,
        prompt: &'a str,
        jpeg_bytes: &'a [u8],
        tier: VisionTier,
        timeout: Duration,
    ) -> BoxFuture<'a, Result<VlmResponse, NodeError>>;

    fn chat_text<'a>(
        &'a self,
        system: &'a str,
        history: &'a [(String, String)],
        tier: VisionTier,
        timeout: Duration,
    ) -> BoxFuture<'a, Result<VlmResponse, NodeError>>;

    fn chat_text_opts<'a>(
        &'a self,
        system: &'a str,
        history: &'a [(String, String)],
        tier: VisionTier,
        timeout: Duration,
        _temperature: f32,
        _max_tokens: u32,
        _frequency_penalty: f32,
    ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
        self.chat_text(system, history, tier, timeout)
    }
}

/// Direct-from-laptop HTTP client speaking OpenAI Chat Completions, Modal Proxy Auth, and Gemini REST.
pub struct HttpVlmClient {
    cfg: ModelEndpointConfig,
    client: reqwest::Client,
}

impl HttpVlmClient {
    pub fn new(cfg: ModelEndpointConfig) -> Result<Self, NodeError> {
        let client = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(6))
            .build()
            .map_err(|e| NodeError::Config(format!("failed building HTTP client: {e}")))?;
        Ok(Self { cfg, client })
    }

    fn openai_chat_url(&self) -> Result<String, NodeError> {
        let clean = validate_model_url(&self.cfg.base_url)?;
        if clean.ends_with("/chat/completions") {
            Ok(clean)
        } else if clean.ends_with("/v1") {
            Ok(format!("{clean}/chat/completions"))
        } else {
            Ok(format!("{clean}/v1/chat/completions"))
        }
    }

    fn openai_headers(&self) -> Result<HeaderMap, NodeError> {
        let mut h = HeaderMap::new();
        h.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        h.insert(USER_AGENT, HeaderValue::from_static("paradox-desktop/0.2"));
        h.insert("Bypass-Tunnel-Reminder", HeaderValue::from_static("true"));
        h.insert("ngrok-skip-browser-warning", HeaderValue::from_static("true"));
        if !self.cfg.api_key.trim().is_empty() {
            let val = format!("Bearer {}", self.cfg.api_key.trim());
            let hv = HeaderValue::from_str(&val)
                .map_err(|_| NodeError::Config("invalid API key characters".into()))?;
            h.insert(AUTHORIZATION, hv);
        }
        if !self.cfg.proxy_token_id.trim().is_empty() {
            let hv = HeaderValue::from_str(self.cfg.proxy_token_id.trim())
                .map_err(|_| NodeError::Config("invalid Modal proxy token id".into()))?;
            h.insert("Modal-Key", hv);
        }
        if !self.cfg.proxy_token_secret.trim().is_empty() {
            let hv = HeaderValue::from_str(self.cfg.proxy_token_secret.trim())
                .map_err(|_| NodeError::Config("invalid Modal proxy token secret".into()))?;
            h.insert("Modal-Secret", hv);
        }
        Ok(h)
    }

    fn gemini_url(&self) -> Result<String, NodeError> {
        let base = if self.cfg.base_url.trim().is_empty() {
            ProviderKind::Gemini.default_base_url()
        } else {
            self.cfg.base_url.trim()
        };
        let clean = validate_model_url(base)?;
        let model = normalize_model_id(ProviderKind::Gemini, &self.cfg.model);
        let key = self.cfg.api_key.trim();
        if key.is_empty() {
            return Err(NodeError::Config("Gemini API key is missing".into()));
        }
        Ok(format!(
            "{clean}/v1beta/models/{model}:generateContent?key={key}"
        ))
    }

    async fn post_openai(
        &self,
        payload: Value,
        tier: VisionTier,
        timeout: Duration,
    ) -> Result<VlmResponse, NodeError> {
        let url = self.openai_chat_url()?;
        let headers = self.openai_headers()?;
        let t0 = Instant::now();
        let mut last_err = None;
        let mut resp_opt = None;
        for attempt in 0..2 {
            match self
                .client
                .post(&url)
                .headers(headers.clone())
                .json(&payload)
                .timeout(timeout)
                .send()
                .await
            {
                Ok(r) => {
                    resp_opt = Some(r);
                    break;
                }
                Err(e) => {
                    let msg = e.to_string();
                    let transient = e.is_connect()
                        || msg.to_ascii_lowercase().contains("dns")
                        || msg.to_ascii_lowercase().contains("getaddrinfo");
                    last_err = Some(msg);
                    if attempt == 0 && transient {
                        tokio::time::sleep(Duration::from_millis(450)).await;
                        continue;
                    }
                    break;
                }
            }
        }
        let resp = resp_opt.ok_or_else(|| {
            NodeError::Config(format!(
                "{} request failed: {}",
                self.cfg.id,
                last_err.unwrap_or_default()
            ))
        })?;
        let status = resp.status();
        let body = resp
            .text()
            .await
            .unwrap_or_else(|_| "<unreadable body>".into());
        if !status.is_success() {
            let snippet: String = body.chars().take(200).collect();
            return Err(NodeError::Config(format!(
                "{} HTTP {}: {}",
                self.cfg.id,
                status.as_u16(),
                snippet
            )));
        }
        let parsed: Value = serde_json::from_str(&body)
            .map_err(|e| NodeError::Config(format!("{} invalid JSON: {e}", self.cfg.id)))?;
        let text = parsed["choices"][0]["message"]["content"]
            .as_str()
            .or_else(|| parsed["choices"][0]["message"]["reasoning_content"].as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        if text.is_empty() {
            return Err(NodeError::Config(format!("{} returned empty text", self.cfg.id)));
        }
        Ok(VlmResponse {
            text,
            provider: self.cfg.id.clone(),
            model: self.cfg.model.clone(),
            tier,
            latency_ms: t0.elapsed().as_millis() as u64,
            used_fallback: false,
        })
    }

    async fn post_gemini(
        &self,
        payload: Value,
        tier: VisionTier,
        timeout: Duration,
    ) -> Result<VlmResponse, NodeError> {
        let url = self.gemini_url()?;
        let t0 = Instant::now();
        let mut last_err = None;
        let mut resp_opt = None;
        for attempt in 0..2 {
            match self
                .client
                .post(&url)
                .header(CONTENT_TYPE, "application/json")
                .json(&payload)
                .timeout(timeout)
                .send()
                .await
            {
                Ok(r) => {
                    resp_opt = Some(r);
                    break;
                }
                Err(e) => {
                    let msg = e.to_string();
                    let transient = e.is_connect()
                        || msg.to_ascii_lowercase().contains("dns")
                        || msg.to_ascii_lowercase().contains("getaddrinfo");
                    last_err = Some(msg);
                    if attempt == 0 && transient {
                        tokio::time::sleep(Duration::from_millis(450)).await;
                        continue;
                    }
                    break;
                }
            }
        }
        let resp = resp_opt.ok_or_else(|| {
            NodeError::Config(format!(
                "gemini request failed: {}",
                last_err.unwrap_or_default()
            ))
        })?;
        let status = resp.status();
        let body = resp
            .text()
            .await
            .unwrap_or_else(|_| "<unreadable body>".into());
        if !status.is_success() {
            let snippet: String = body.chars().take(200).collect();
            return Err(NodeError::Config(format!(
                "gemini HTTP {}: {}",
                status.as_u16(),
                snippet
            )));
        }
        let parsed: Value = serde_json::from_str(&body)
            .map_err(|e| NodeError::Config(format!("gemini invalid JSON: {e}")))?;
        let text = parsed["candidates"][0]["content"]["parts"][0]["text"]
            .as_str()
            .unwrap_or("")
            .trim()
            .to_string();
        if text.is_empty() {
            return Err(NodeError::Config("gemini returned empty text".into()));
        }
        Ok(VlmResponse {
            text,
            provider: self.cfg.id.clone(),
            model: self.cfg.model.clone(),
            tier,
            latency_ms: t0.elapsed().as_millis() as u64,
            used_fallback: false,
        })
    }

    /// Lightweight connectivity probe returning round-trip latency in milliseconds.
    pub async fn test_endpoint(cfg: &ModelEndpointConfig) -> Result<u64, NodeError> {
        cfg.validate()?;
        let client = Self::new(cfg.clone())?;
        let resp = client
            .chat_text(
                "Reply with OK.",
                &[("user".to_string(), "ping".to_string())],
                VisionTier::Fast,
                Duration::from_secs(12),
            )
            .await?;
        Ok(resp.latency_ms)
    }
}

impl VlmBackend for HttpVlmClient {
    fn id(&self) -> &str {
        &self.cfg.id
    }

    fn model(&self) -> &str {
        &self.cfg.model
    }

    fn is_configured(&self) -> bool {
        self.cfg.is_configured()
    }

    fn analyze_image<'a>(
        &'a self,
        prompt: &'a str,
        jpeg_bytes: &'a [u8],
        tier: VisionTier,
        timeout: Duration,
    ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
        Box::pin(async move {
            let b64 = STANDARD.encode(jpeg_bytes);
            match self.cfg.kind {
                ProviderKind::Gemini => {
                    let payload = json!({
                        "contents": [{
                            "parts": [
                                {"text": prompt},
                                {"inline_data": {"mime_type": "image/jpeg", "data": b64}}
                            ]
                        }],
                        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 512}
                    });
                    self.post_gemini(payload, tier, timeout).await
                }
                ProviderKind::OpenAiCompat | ProviderKind::ModalQwen => {
                    let norm_model = normalize_model_id(self.cfg.kind, &self.cfg.model);
                    let mut payload = json!({
                        "model": norm_model,
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": format!("data:image/jpeg;base64,{b64}")}}
                            ]
                        }],
                        "temperature": 0.05,
                        "max_tokens": 384
                    });
                    if self.cfg.kind == ProviderKind::ModalQwen {
                        payload["chat_template_kwargs"] = json!({"enable_thinking": false});
                        payload["reasoning_effort"] = json!("none");
                    }
                    self.post_openai(payload, tier, timeout).await
                }
            }
        })
    }

    fn chat_text<'a>(
        &'a self,
        system: &'a str,
        history: &'a [(String, String)],
        tier: VisionTier,
        timeout: Duration,
    ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
        self.chat_text_opts(system, history, tier, timeout, 0.25, 384, 0.35)
    }

    fn chat_text_opts<'a>(
        &'a self,
        system: &'a str,
        history: &'a [(String, String)],
        tier: VisionTier,
        timeout: Duration,
        temperature: f32,
        max_tokens: u32,
        frequency_penalty: f32,
    ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
        Box::pin(async move {
            match self.cfg.kind {
                ProviderKind::Gemini => {
                    let mut contents = Vec::new();
                    for (role, text) in history {
                        let g_role = if role == "assistant" { "model" } else { "user" };
                        contents.push(json!({"role": g_role, "parts": [{"text": text}]}));
                    }
                    let mut payload = json!({
                        "contents": contents,
                        "generationConfig": {
                            "temperature": temperature,
                            "maxOutputTokens": max_tokens
                        }
                    });
                    if !system.trim().is_empty() {
                        payload["system_instruction"] = json!({"parts": [{"text": system}]});
                    }
                    self.post_gemini(payload, tier, timeout).await
                }
                ProviderKind::OpenAiCompat | ProviderKind::ModalQwen => {
                    let mut msgs = Vec::new();
                    if !system.trim().is_empty() {
                        msgs.push(json!({"role": "system", "content": system}));
                    }
                    for (role, text) in history {
                        msgs.push(json!({"role": role, "content": text}));
                    }
                    let norm_model = normalize_model_id(self.cfg.kind, &self.cfg.model);
                    let mut payload = json!({
                        "model": norm_model,
                        "messages": msgs,
                        "temperature": temperature,
                        "max_tokens": max_tokens
                    });
                    if frequency_penalty > 0.0 {
                        payload["frequency_penalty"] = json!(frequency_penalty);
                    }
                    if self.cfg.kind == ProviderKind::ModalQwen {
                        payload["chat_template_kwargs"] = json!({"enable_thinking": false});
                        payload["reasoning_effort"] = json!("none");
                    }
                    self.post_openai(payload, tier, timeout).await
                }
            }
        })
    }
}
