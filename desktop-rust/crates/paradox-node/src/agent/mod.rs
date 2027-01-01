//! Standalone local-first native Rust AI engine (`LocalAgent`).
//!
//! Combines:
//! - Encrypted `ModelVaultConfig` (Argon2id + ChaCha20-Poly1305)
//! - 3-tier `CommandPolicy` (`AutonomousSafe`, `ConfirmMutating`, `TrustedSession`)
//! - Two-Brain `TwoBrainRouter` (`Fast` System-1 + `Expert` System-2 with circuit breaker)
//! - Role 1 Deterministic `host_router`
//! - Role 2+3 Native Rust `SkydiveCursorAgent`
//! - Blood-powered self-building `ToolForge`

pub mod forge;
pub mod host_router;
pub mod model_vault;
pub mod policy;
pub mod router;
pub mod skydive;
pub mod vlm_client;

use std::sync::{Arc, Mutex};

use paradox_platform::PlatformBackend;

pub use forge::blood::{BloodToolchain, ToolCapability};
pub use forge::{ToolForge, ToolManifest, ToolRuntime};
pub use host_router::{resolve_retry_goal, route_host_intent, HostAction};
pub use model_vault::{
    default_model_vault_path, validate_model_url, ModelEndpointConfig, ModelVaultConfig,
    ProviderKind,
};
pub use policy::{CommandPolicy, CommandPolicyMode, PolicyDecision};
pub use router::TwoBrainRouter;
pub use skydive::{SkydiveCursorAgent, SkydiveReport, StepRecord};
pub use vlm_client::{HttpVlmClient, VisionTier, VlmBackend, VlmResponse};

/// Result of handling one local chat turn through `LocalAgent`.
#[derive(Debug, Clone)]
pub enum LocalTurnOutcome {
    Reply(String),
    NeedsCommandApproval { command: String, reason: String },
}

/// High-level standalone desktop agent owning the local cursor, terminal, router, and forge.
pub struct LocalAgent {
    platform: Arc<dyn PlatformBackend>,
    router: Arc<TwoBrainRouter>,
    policy: Mutex<CommandPolicy>,
    forge: Arc<ToolForge>,
    history: Mutex<Vec<(String, String)>>,
    recent_user_msgs: Mutex<Vec<String>>,
}

impl LocalAgent {
    pub fn new(
        platform: Arc<dyn PlatformBackend>,
        router: Arc<TwoBrainRouter>,
        policy_mode: CommandPolicyMode,
        forge: Arc<ToolForge>,
    ) -> Self {
        Self {
            platform,
            router,
            policy: Mutex::new(CommandPolicy::new(policy_mode)),
            forge,
            history: Mutex::new(Vec::new()),
            recent_user_msgs: Mutex::new(Vec::new()),
        }
    }

    pub fn set_policy_mode(&self, mode: CommandPolicyMode) {
        if let Ok(mut p) = self.policy.lock() {
            p.mode = mode;
        }
    }

    pub fn policy_mode(&self) -> CommandPolicyMode {
        self.policy
            .lock()
            .map(|p| p.mode)
            .unwrap_or(CommandPolicyMode::AutonomousSafe)
    }

    pub fn allow_prefix_for_session(&self, command: &str) {
        let prefix = command.split_whitespace().next().unwrap_or("").trim();
        if let Ok(mut p) = self.policy.lock() {
            p.allow_prefix_for_session(prefix);
        }
    }

    pub fn forge(&self) -> &Arc<ToolForge> {
        &self.forge
    }

    pub fn run_terminal_confirmed(&self, command: &str) -> String {
        match self.platform.terminal_exec(Some("default"), command, None, None, 30_000) {
            Ok(out) => {
                let body = if !out.stdout.trim().is_empty() {
                    out.stdout.trim()
                } else if !out.stderr.trim().is_empty() {
                    out.stderr.trim()
                } else {
                    "(no output)"
                };
                format!(
                    "[{}] exit={} ({} ms)\n{}",
                    out.cwd,
                    out.exit_code,
                    out.elapsed_ms,
                    body.chars().take(1500).collect::<String>()
                )
            }
            Err(e) => format!("Terminal error: {e}"),
        }
    }

    pub async fn handle_chat<F>(&self, message: &str, mut on_progress: F) -> LocalTurnOutcome
    where
        F: FnMut(String, usize, usize),
    {
        let recent_users = self
            .recent_user_msgs
            .lock()
            .map(|v| v.clone())
            .unwrap_or_default();
        let action = route_host_intent(message, &recent_users);
        if let Ok(mut u) = self.recent_user_msgs.lock() {
            u.push(message.trim().to_string());
            if u.len() > 20 {
                let drop_n = u.len() - 20;
                u.drain(0..drop_n);
            }
        }

        let reply = match action {
            HostAction::SwitchWindow(title) => match self.platform.focus_window(&title) {
                Ok(win) => format!("Switched to '{}' ({}).", win.title, win.app),
                Err(e) => format!("Could not switch to '{title}': {e}"),
            },
            HostAction::OpenUrl(url) => match self.platform.open_app(&url) {
                Ok(_) => format!("Opened {url} directly in your browser."),
                Err(e) => format!("Could not open {url}: {e}"),
            },
            HostAction::OpenApp(app) => match self.platform.open_app(&app) {
                Ok(launched) => format!("Opened '{launched}' natively."),
                Err(e) => format!("Could not open '{app}': {e}"),
            },
            HostAction::RunTerminal(cmd) => {
                let decision = self
                    .policy
                    .lock()
                    .map(|p| p.evaluate(&cmd))
                    .unwrap_or(PolicyDecision::Confirm {
                        reason: "policy lock error".into(),
                        rule: "lock",
                    });
                match decision {
                    PolicyDecision::Allow { .. } => self.run_terminal_confirmed(&cmd),
                    PolicyDecision::Block { reason, .. } => format!("Blocked: {reason}"),
                    PolicyDecision::Confirm { reason, .. } => {
                        return LocalTurnOutcome::NeedsCommandApproval {
                            command: cmd,
                            reason,
                        };
                    }
                }
            }
            HostAction::GuiCursor(goal) => {
                let skydive = SkydiveCursorAgent::new(
                    Arc::clone(&self.platform),
                    Arc::clone(&self.router),
                );
                let report = skydive.run_goal(&goal, 16, &mut on_progress).await;
                format!(
                    "{} (fast={} · expert={})",
                    report.summary, report.fast_steps, report.expert_steps
                )
            }
            HostAction::Chat => {
                let mut hist = self.history.lock().map(|h| h.clone()).unwrap_or_default();
                hist.push(("user".to_string(), message.trim().to_string()));
                if hist.len() > 20 {
                    let drop_n = hist.len() - 20;
                    hist.drain(0..drop_n);
                }
                let sys = "You are PARADOX, running locally in native Rust on Logith's laptop. Be concise, warm, and honest. Never claim an action happened unless it ran.";
                match self.router.chat_text(sys, &hist, VisionTier::Fast).await {
                    Ok(r) => r.text,
                    Err(e) => format!("Local model error: {e}"),
                }
            }
        };

        if let Ok(mut h) = self.history.lock() {
            h.push(("user".to_string(), message.trim().to_string()));
            h.push(("assistant".to_string(), reply.clone()));
            if h.len() > 24 {
                let drop_n = h.len() - 24;
                h.drain(0..drop_n);
            }
        }
        LocalTurnOutcome::Reply(reply)
    }
}
