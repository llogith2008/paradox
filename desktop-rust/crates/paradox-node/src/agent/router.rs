//! Two-Brain Generalist-Specialist router with per-endpoint cooldown circuit breaker.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use crate::agent::model_vault::ModelVaultConfig;
use crate::agent::vlm_client::{HttpVlmClient, VisionTier, VlmBackend, VlmResponse};
use crate::error::NodeError;

const EXPERT_TIMEOUT: Duration = Duration::from_secs(25);
const FAST_TIMEOUT: Duration = Duration::from_secs(30);
const CIRCUIT_COOLDOWN: Duration = Duration::from_secs(30);

/// Routes `VisionTier::Fast` to System-1 and `VisionTier::Expert` to System-2 with automatic fallback.
pub struct TwoBrainRouter {
    fast: Arc<dyn VlmBackend>,
    expert: Option<Arc<dyn VlmBackend>>,
    fallback: Option<Arc<dyn VlmBackend>>,
    tripped_until: Mutex<HashMap<String, Instant>>,
}

impl TwoBrainRouter {
    pub fn from_vault(cfg: &ModelVaultConfig) -> Result<Self, NodeError> {
        let fast: Arc<dyn VlmBackend> = Arc::new(HttpVlmClient::new(cfg.fast.clone())?);
        let expert: Option<Arc<dyn VlmBackend>> = match &cfg.expert {
            Some(c) if c.is_configured() => Some(Arc::new(HttpVlmClient::new(c.clone())?)),
            _ => None,
        };
        let fallback: Option<Arc<dyn VlmBackend>> = match &cfg.fallback {
            Some(c) if c.is_configured() => Some(Arc::new(HttpVlmClient::new(c.clone())?)),
            _ => None,
        };
        Ok(Self::new(fast, expert, fallback))
    }

    pub fn new(
        fast: Arc<dyn VlmBackend>,
        expert: Option<Arc<dyn VlmBackend>>,
        fallback: Option<Arc<dyn VlmBackend>>,
    ) -> Self {
        Self {
            fast,
            expert,
            fallback,
            tripped_until: Mutex::new(HashMap::new()),
        }
    }

    fn is_tripped(&self, id: &str) -> bool {
        let map = self.tripped_until.lock().unwrap_or_else(|e| e.into_inner());
        match map.get(id) {
            Some(&until) => Instant::now() < until,
            None => false,
        }
    }

    fn record_failure(&self, id: &str) {
        let mut map = self.tripped_until.lock().unwrap_or_else(|e| e.into_inner());
        map.insert(id.to_string(), Instant::now() + CIRCUIT_COOLDOWN);
    }

    fn record_success(&self, id: &str) {
        let mut map = self.tripped_until.lock().unwrap_or_else(|e| e.into_inner());
        map.remove(id);
    }

    fn ordered_backends(&self, tier: VisionTier) -> Vec<(Arc<dyn VlmBackend>, bool)> {
        let mut out: Vec<(Arc<dyn VlmBackend>, bool)> = Vec::new();
        let mut push_unique = |b: &Arc<dyn VlmBackend>, is_fb: bool| {
            if !b.is_configured() {
                return;
            }
            if !out.iter().any(|(existing, _)| existing.id() == b.id()) {
                out.push((Arc::clone(b), is_fb));
            }
        };
        match tier {
            VisionTier::Expert => {
                if let Some(exp) = &self.expert {
                    push_unique(exp, false);
                }
                if let Some(fb) = &self.fallback {
                    push_unique(fb, self.expert.is_some());
                }
                push_unique(&self.fast, true);
            }
            VisionTier::Fast => {
                push_unique(&self.fast, false);
                if let Some(fb) = &self.fallback {
                    push_unique(fb, true);
                }
                if let Some(exp) = &self.expert {
                    push_unique(exp, true);
                }
            }
        }
        out
    }

    pub async fn analyze_image(
        &self,
        prompt: &str,
        jpeg_bytes: &[u8],
        tier: VisionTier,
    ) -> Result<VlmResponse, NodeError> {
        let timeout = if tier == VisionTier::Expert {
            EXPERT_TIMEOUT
        } else {
            FAST_TIMEOUT
        };
        let candidates = self.ordered_backends(tier);
        let active: Vec<_> = candidates
            .iter()
            .filter(|(b, _)| !self.is_tripped(b.id()))
            .collect();
        // Never leave the user stranded for 30s when EVERY (or the only) backend is on cooldown.
        let to_try: Vec<_> = if active.is_empty() {
            candidates.iter().collect()
        } else {
            active
        };
        let mut errors = Vec::new();
        for (backend, is_fb) in to_try {
            match backend.analyze_image(prompt, jpeg_bytes, tier, timeout).await {
                Ok(mut resp) => {
                    self.record_success(backend.id());
                    resp.used_fallback = *is_fb;
                    return Ok(resp);
                }
                Err(err) => {
                    self.record_failure(backend.id());
                    errors.push(err.to_string());
                }
            }
        }
        Err(NodeError::Config(format!(
            "all {tier:?} vision backends failed: {}",
            errors.join(" | ")
        )))
    }

    pub async fn chat_text(
        &self,
        system: &str,
        history: &[(String, String)],
        tier: VisionTier,
    ) -> Result<VlmResponse, NodeError> {
        self.chat_text_opts(system, history, tier, 0.25, 384, 0.35).await
    }

    pub async fn chat_text_opts(
        &self,
        system: &str,
        history: &[(String, String)],
        tier: VisionTier,
        temperature: f32,
        max_tokens: u32,
        frequency_penalty: f32,
    ) -> Result<VlmResponse, NodeError> {
        let timeout = if tier == VisionTier::Expert {
            EXPERT_TIMEOUT
        } else {
            FAST_TIMEOUT
        };
        let candidates = self.ordered_backends(tier);
        let active: Vec<_> = candidates
            .iter()
            .filter(|(b, _)| !self.is_tripped(b.id()))
            .collect();
        let to_try: Vec<_> = if active.is_empty() {
            candidates.iter().collect()
        } else {
            active
        };
        let mut errors = Vec::new();
        for (backend, is_fb) in to_try {
            match backend
                .chat_text_opts(
                    system,
                    history,
                    tier,
                    timeout,
                    temperature,
                    max_tokens,
                    frequency_penalty,
                )
                .await
            {
                Ok(mut resp) => {
                    self.record_success(backend.id());
                    resp.used_fallback = *is_fb;
                    return Ok(resp);
                }
                Err(err) => {
                    self.record_failure(backend.id());
                    errors.push(err.to_string());
                }
            }
        }
        Err(NodeError::Config(format!(
            "all {tier:?} chat backends failed: {}",
            errors.join(" | ")
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::future::BoxFuture;
    use std::sync::atomic::{AtomicUsize, Ordering};

    struct StubBackend {
        name: String,
        model: String,
        fail: bool,
        calls: AtomicUsize,
    }

    impl VlmBackend for StubBackend {
        fn id(&self) -> &str {
            &self.name
        }
        fn model(&self) -> &str {
            &self.model
        }
        fn is_configured(&self) -> bool {
            true
        }
        fn analyze_image<'a>(
            &'a self,
            _prompt: &'a str,
            _jpeg: &'a [u8],
            tier: VisionTier,
            _timeout: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            Box::pin(async move {
                self.calls.fetch_add(1, Ordering::Relaxed);
                if self.fail {
                    return Err(NodeError::Config(format!("{} HTTP 503", self.name)));
                }
                Ok(VlmResponse {
                    text: format!("ok-from-{}", self.name),
                    provider: self.name.clone(),
                    model: self.model.clone(),
                    tier,
                    latency_ms: 5,
                    used_fallback: false,
                })
            })
        }
        fn chat_text<'a>(
            &'a self,
            _sys: &'a str,
            _hist: &'a [(String, String)],
            tier: VisionTier,
            _timeout: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            self.analyze_image("", &[], tier, Duration::from_secs(1))
        }
    }

    #[tokio::test]
    async fn expert_503_trips_circuit_breaker_and_falls_back() {
        let fast = Arc::new(StubBackend {
            name: "fast".into(),
            model: "qwen".into(),
            fail: false,
            calls: AtomicUsize::new(0),
        });
        let expert = Arc::new(StubBackend {
            name: "expert".into(),
            model: "nim-503".into(),
            fail: true,
            calls: AtomicUsize::new(0),
        });
        let fb = Arc::new(StubBackend {
            name: "fallback".into(),
            model: "gemini".into(),
            fail: false,
            calls: AtomicUsize::new(0),
        });

        let router = TwoBrainRouter::new(
            Arc::clone(&fast) as Arc<dyn VlmBackend>,
            Some(Arc::clone(&expert) as Arc<dyn VlmBackend>),
            Some(Arc::clone(&fb) as Arc<dyn VlmBackend>),
        );

        let r1 = router.analyze_image("audit", b"jpg", VisionTier::Expert).await.unwrap();
        assert_eq!(r1.provider, "fallback");
        assert!(r1.used_fallback);
        assert_eq!(expert.calls.load(Ordering::Relaxed), 1);

        // Second Expert call skips tripped expert without hitting 503 again!
        let r2 = router.analyze_image("audit2", b"jpg", VisionTier::Expert).await.unwrap();
        assert_eq!(r2.provider, "fallback");
        assert_eq!(expert.calls.load(Ordering::Relaxed), 1);

        // Fast call hits fast backend directly.
        let r3 = router.analyze_image("step", b"jpg", VisionTier::Fast).await.unwrap();
        assert_eq!(r3.provider, "fast");
        assert!(!r3.used_fallback);
    }
}
