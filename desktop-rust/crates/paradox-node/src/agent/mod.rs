//! Standalone local-first native Rust AI engine (`LocalAgent`).
//!
//! Combines:
//! - Encrypted `ModelVaultConfig` (Argon2id + ChaCha20-Poly1305)
//! - 3-tier `CommandPolicy` (`AutonomousSafe`, `ConfirmMutating`, `TrustedSession`)
//! - Two-Brain `TwoBrainRouter` (`Fast` System-1 + `Expert` System-2 with circuit breaker)
//! - Role 1 Deterministic `host_router` + cheap LLM micro-router fallback
//! - Role 2+3 Native Rust `SkydiveCursorAgent` (SoM boxes, pre-launch, adaptive settle, overlay, cancel)
//! - OS-aware anti-hallucination chat guard & clean history
//! - Blood-powered self-building `ToolForge` wired directly into chat

pub mod action_guard;
pub mod forge;
pub mod host_router;
pub mod memory;
pub mod model_vault;
pub mod policy;
pub mod router;
pub mod skydive;
pub mod sys_control;
pub mod task_planner;
pub mod tinyasr;
pub mod trace_log;
pub mod verifier;
pub mod vlm_client;
pub mod voice;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use paradox_platform::PlatformBackend;
use serde_json::{json, Value};

pub use action_guard::{
    diff_ui_elements, is_committing_action, normalize_commit_text, verify_action_outcome,
    ActionVerdict, IdempotencyLedger,
};
pub use forge::blood::{BloodToolchain, ToolCapability};
pub use forge::{ToolForge, ToolManifest, ToolRuntime};
pub use host_router::{
    extract_app_from_goal, is_wallpaper_undo_request, looks_actionable, normalize_os_typos,
    resolve_retry_goal, route_host_intent, strip_conversational_prefix, HostAction, MediaAction,
    VolumeAction,
};
pub use memory::{default_memory_path, ContextualRewrite, MemoryStore, TaskDomain, TurnMemory};
pub use model_vault::{
    default_model_vault_path, validate_model_url, ModelEndpointConfig, ModelVaultConfig,
    ProviderKind,
};
pub use policy::{CommandPolicy, CommandPolicyMode, PolicyDecision};
pub use router::TwoBrainRouter;
pub use skydive::{OverlayEvent, SkydiveCursorAgent, SkydiveReport, StepRecord};
pub use sys_control::{execute_system_command, SnapDir, SystemCommand, VDeskAction};
pub use task_planner::{
    decompose_prompt, format_multitask_summary, looks_multi_task, SubTaskOutcome, SubTaskReceipt,
};
pub use tinyasr::{
    default_tinyasr_dir, detect_tinyasr, download_tinyasr_pack, install_tinyasr_offline,
    parse_tinyasr_output, transcribe_wav_local, TinyAsrPack, TinyAsrStatus,
};
pub use trace_log::{default_log_dir, redact_secrets, TraceLogger};
pub use verifier::{
    build_coordinator_prompt, check_goal_satisfied_by_probes, collect_goal_probes,
    goal_wants_coordinator, parse_coordinator_json, probe_brightness_pct, probe_media_state,
    probe_wallpaper_path, should_run_coordinator_vlm, CoordinatorVerdict, OsProbeSnapshot,
};
pub use vlm_client::{HttpVlmClient, VisionTier, VlmBackend, VlmResponse};
pub use voice::{
    clean_text_for_tts, contains_tamil_script, detect_local_tts, is_voice_stop_phrase, LocalTts,
    LocalTtsStatus,
};

/// Result of handling one local chat turn through `LocalAgent`.
#[derive(Debug, Clone)]
pub enum LocalTurnOutcome {
    Reply(String),
    NeedsCommandApproval { command: String, reason: String },
}

/// Strip `(fast=X · expert=Y)` telemetry so `HostAction::Chat` never learns to fake execution logs.
pub fn sanitize_history_reply(reply: &str) -> String {
    let mut s = reply.trim();
    if let Some(idx) = s.rfind(" (fast=") {
        if s[idx..].ends_with(')') && s[idx..].contains("expert=") {
            s = s[..idx].trim_end();
        }
    }
    s.to_string()
}

/// Catch hallucinated action narration when NO GUI/OS tool actually executed in a `Chat` turn.
pub fn looks_like_hallucinated_action(text: &str) -> bool {
    let low = text.to_ascii_lowercase();
    const PATTERNS: &[&str] = &[
        "(fast=",
        "expert=",
        "i can see ms paint",
        "successfully drawn",
        "has been saved as",
        "saved to the desktop as",
        "the volume has been increased",
        "volume has been set to",
        "brightness set to",
        "brightness has been",
        "wallpaper changed",
        "wallpaper has been",
        "wmisetbrightness",
        "set-wallpaper",
        "i've clicked on",
        "i have clicked on",
        "i have successfully completed the task",
        "the ellipse tool is now selected",
        "the curve tool is now selected",
    ];
    if PATTERNS.iter().any(|p| low.contains(p)) {
        return true;
    }
    if cfg!(windows) && (low.contains("ask siri") || low.contains("say \"set volume")) {
        return true;
    }
    false
}

fn friendly_os_name() -> &'static str {
    match std::env::consts::OS {
        "windows" => "Windows 11",
        "linux" => "Linux",
        "macos" => "macOS",
        other => other,
    }
}

fn parse_json_object(text: &str) -> Option<Value> {
    let start = text.find('{')?;
    let end = text.rfind('}')?;
    if end <= start {
        return None;
    }
    serde_json::from_str::<Value>(&text[start..=end]).ok()
}

fn apply_volume_on_platform(platform: &Arc<dyn PlatformBackend>, action: VolumeAction) -> String {
    let press_n = |key: &str, count: usize| -> Result<(), String> {
        for _ in 0..count {
            platform.press_key(key).map_err(|e| e.to_string())?;
        }
        Ok(())
    };
    let res = match action {
        VolumeAction::Max => press_n("volume_up", 50).map(|()| "Volume set to 100% (max).".into()),
        VolumeAction::Mute => press_n("volume_mute", 1).map(|()| "Audio mute toggled.".into()),
        VolumeAction::Unmute => press_n("volume_up", 1)
            .and_then(|()| press_n("volume_down", 1))
            .map(|()| "Audio unmuted.".into()),
        VolumeAction::Up => press_n("volume_up", 5).map(|()| "Increased system volume (+10%).".into()),
        VolumeAction::Down => press_n("volume_down", 5).map(|()| "Decreased system volume (-10%).".into()),
        VolumeAction::SetPercent(pct) => {
            let clamped = pct.min(100);
            let up_steps = ((clamped as f32) / 2.0).round() as usize;
            press_n("volume_down", 50)
                .and_then(|()| press_n("volume_up", up_steps))
                .map(|()| format!("Volume set to ~{clamped}%."))
        }
    };
    match res {
        Ok(msg) => msg,
        Err(e) => format!("Could not adjust volume natively: {e}"),
    }
}

fn apply_media_on_platform(platform: &Arc<dyn PlatformBackend>, action: MediaAction) -> String {
    let (key, label) = match action {
        MediaAction::PlayPause => ("media_play_pause", "Toggled play/pause."),
        MediaAction::Next => ("media_next", "Skipped to next track."),
        MediaAction::Prev => ("media_prev", "Went to previous track."),
    };
    match platform.press_key(key) {
        Ok(()) => label.into(),
        Err(e) => format!("Media key '{key}' failed: {e}"),
    }
}

/// Execute safe, zero-API deterministic OS actions offline (even before unlocking `models.vault.json`).
/// Returns `None` for actions that require confirmation, AI models, or ToolForge.
pub fn execute_offline_host_action(
    platform: &Arc<dyn PlatformBackend>,
    action: &HostAction,
) -> Option<String> {
    match action {
        HostAction::SwitchWindow(title) => Some(match platform.focus_window(title) {
            Ok(win) => format!("Switched to '{}' ({}).", win.title, win.app),
            Err(e) => format!("Could not switch to '{title}': {e}"),
        }),
        HostAction::OpenUrl(url) => Some(match platform.open_app(url) {
            Ok(_) => format!("Opened {url} directly in your browser."),
            Err(e) => format!("Could not open {url}: {e}"),
        }),
        HostAction::OpenApp(app) => Some(match platform.open_app(app) {
            Ok(launched) => format!("Opened '{launched}' natively."),
            Err(e) => format!("Could not open '{app}': {e}"),
        }),
        HostAction::OpenSettings(uri) => Some(match platform.open_app(uri) {
            Ok(_) => format!("Opened {uri}."),
            Err(e) => format!("Could not open Settings ({uri}): {e}"),
        }),
        HostAction::SystemVolume(vol) => Some(apply_volume_on_platform(platform, *vol)),
        HostAction::MediaKey(media) => Some(apply_media_on_platform(platform, *media)),
        HostAction::SystemControl(cmd) => {
            if cmd.requires_confirmation().is_some() {
                None
            } else {
                Some(execute_system_command(cmd, platform))
            }
        }
        HostAction::RunTerminal(_)
        | HostAction::ForgeCreate(_)
        | HostAction::ForgeRun { .. }
        | HostAction::GuiCursor(_)
        | HostAction::Chat => None,
    }
}

/// High-level standalone desktop agent owning the local cursor, terminal, router, cancel flag, and forge.
pub struct LocalAgent {
    platform: Arc<dyn PlatformBackend>,
    router: Arc<TwoBrainRouter>,
    policy: Mutex<CommandPolicy>,
    forge: Arc<ToolForge>,
    logger: Arc<TraceLogger>,
    memory: Mutex<MemoryStore>,
    cancel_flag: Arc<AtomicBool>,
    forge_dirty: AtomicBool,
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
            logger: Arc::new(TraceLogger::new(default_log_dir())),
            memory: Mutex::new(MemoryStore::load_default()),
            cancel_flag: Arc::new(AtomicBool::new(false)),
            forge_dirty: AtomicBool::new(false),
            history: Mutex::new(Vec::new()),
            recent_user_msgs: Mutex::new(Vec::new()),
        }
    }

    pub fn with_memory(mut self, store: MemoryStore) -> Self {
        self.memory = Mutex::new(store);
        self
    }

    pub fn with_logger(mut self, logger: Arc<TraceLogger>) -> Self {
        self.logger = logger;
        self
    }

    pub fn logger(&self) -> &Arc<TraceLogger> {
        &self.logger
    }

    pub fn cancel_flag(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.cancel_flag)
    }

    pub fn cancel_active(&self) {
        self.cancel_flag.store(true, Ordering::Release);
    }

    pub fn take_forge_updated(&self) -> bool {
        self.forge_dirty.swap(false, Ordering::AcqRel)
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
        match self
            .platform
            .terminal_exec(Some("default"), command, None, None, 30_000)
        {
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

    fn apply_volume_action(&self, action: VolumeAction) -> String {
        apply_volume_on_platform(&self.platform, action)
    }

    fn apply_media_action(&self, action: MediaAction) -> String {
        apply_media_on_platform(&self.platform, action)
    }

    async fn classify_intent_llm(&self, message: &str) -> Option<HostAction> {
        let sys = "Classify the user's message on Windows/Linux desktop into ONE JSON object.\n\
                   Valid actions:\n\
                   - {\"action\":\"gui\",\"arg\":\"<goal>\"} for clicking, drawing, Paint, playing a song by name, navigating UI\n\
                   - {\"action\":\"open_app\",\"arg\":\"<app name>\"} for opening a single app\n\
                   - {\"action\":\"volume\",\"arg\":\"max|up|down|mute|unmute|0..100\"} for volume control\n\
                   - {\"action\":\"settings\",\"arg\":\"ms-settings:sound|display|network-wifi|bluetooth|\"} for OS settings\n\
                   - {\"action\":\"forge_create\",\"arg\":\"<tool description>\"} when asked to build/create a reusable tool\n\
                   - {\"action\":\"chat\",\"arg\":\"\"} for general Q&A only\n\
                   Reply ONLY JSON.";
        let hist = vec![("user".to_string(), message.trim().to_string())];
        let resp = self
            .router
            .chat_text_opts(sys, &hist, VisionTier::Fast, 0.0, 96, 0.0)
            .await
            .ok()?;
        let v = parse_json_object(&resp.text)?;
        let act = v.get("action")?.as_str()?.to_ascii_lowercase();
        let arg = v.get("arg").and_then(Value::as_str).unwrap_or("").trim();
        match act.as_str() {
            "gui" => Some(HostAction::GuiCursor(if arg.is_empty() {
                strip_conversational_prefix(message).to_string()
            } else {
                arg.to_string()
            })),
            "open_app" if !arg.is_empty() => Some(HostAction::OpenApp(arg.to_string())),
            "volume" => {
                let va = match arg.to_ascii_lowercase().as_str() {
                    "max" | "full" | "100" | "100%" => VolumeAction::Max,
                    "mute" => VolumeAction::Mute,
                    "unmute" => VolumeAction::Unmute,
                    "down" => VolumeAction::Down,
                    other => other
                        .trim_end_matches('%')
                        .parse::<u8>()
                        .map(|n| VolumeAction::SetPercent(n.min(100)))
                        .unwrap_or(VolumeAction::Up),
                };
                Some(HostAction::SystemVolume(va))
            }
            "settings" => Some(HostAction::OpenSettings(if arg.starts_with("ms-settings:") {
                arg.to_string()
            } else {
                "ms-settings:".to_string()
            })),
            "forge_create" if !arg.is_empty() => Some(HostAction::ForgeCreate(arg.to_string())),
            _ => None,
        }
    }

    async fn run_forge_create(&self, spec: &str) -> String {
        let prefer_blood = self.forge.blood_status().is_some();
        let runtime_hint = if prefer_blood {
            "blood (entrypoint main.blood, include exact `needs { ... }` using only FsRead, FsWrite, Clock, Process, Env)"
        } else {
            "python (entrypoint tool.py, reads JSON object from sys.stdin and prints JSON object to stdout)"
        };
        let sys = format!(
            "You are PARADOX ToolForge. Generate a tiny, safe, self-contained tool matching the user's spec.\n\
             Preferred runtime: {runtime_hint}.\n\
             Allowed capabilities ONLY: FsRead, FsWrite, Clock, Process, Env (NO Net!).\n\
             Reply ONLY JSON with keys:\n\
             {{\"name\":\"snake_case_name\",\"description\":\"...\",\"runtime\":\"blood|python|powershell|node\",\
               \"entrypoint\":\"tool.py\",\"capabilities\":[\"FsRead\"],\"source\":\"...\",\"test_input\":{{}}}}"
        );
        let hist = vec![("user".to_string(), spec.to_string())];
        let resp = match self
            .router
            .chat_text_opts(&sys, &hist, VisionTier::Expert, 0.1, 1400, 0.0)
            .await
        {
            Ok(r) => r,
            Err(e) => return format!("ToolForge generation failed: {e}"),
        };
        let Some(v) = parse_json_object(&resp.text) else {
            return "ToolForge could not parse generated tool JSON.".into();
        };
        let name = v.get("name").and_then(Value::as_str).unwrap_or("").trim();
        let description = v.get("description").and_then(Value::as_str).unwrap_or(spec);
        let runtime = match v
            .get("runtime")
            .and_then(Value::as_str)
            .unwrap_or("python")
            .to_ascii_lowercase()
            .as_str()
        {
            "blood" => ToolRuntime::Blood,
            "powershell" | "ps1" => ToolRuntime::PowerShell,
            "node" | "js" => ToolRuntime::Node,
            _ => ToolRuntime::Python,
        };
        let entrypoint = v
            .get("entrypoint")
            .and_then(Value::as_str)
            .unwrap_or(match runtime {
                ToolRuntime::Blood => "main.blood",
                ToolRuntime::PowerShell => "tool.ps1",
                ToolRuntime::Node => "tool.js",
                ToolRuntime::Python => "tool.py",
            });
        let source = v.get("source").and_then(Value::as_str).unwrap_or("");
        if name.is_empty() || source.trim().is_empty() {
            return "ToolForge generated incomplete tool name or source.".into();
        }
        let mut capabilities = Vec::new();
        if let Some(arr) = v.get("capabilities").and_then(Value::as_array) {
            for item in arr {
                if let Some(s) = item.as_str() {
                    if let Some(cap) = ToolCapability::from_blood_name(s) {
                        capabilities.push(cap);
                    } else {
                        return format!("ToolForge blocked unknown capability '{s}'.");
                    }
                }
            }
        }
        let test_input = v.get("test_input").cloned().unwrap_or_else(|| Value::Object(Default::default()));
        let manifest = ToolManifest {
            name: name.to_string(),
            description: description.to_string(),
            runtime,
            capabilities,
            entrypoint: entrypoint.to_string(),
            timeout_ms: 15_000,
        };
        match self
            .forge
            .create_and_verify_tool(manifest, source, test_input.clone())
        {
            Ok(saved) => {
                self.forge_dirty.store(true, Ordering::Release);
                let sample = self
                    .forge
                    .execute_tool(&saved.name, test_input)
                    .map(|out| out.to_string())
                    .unwrap_or_else(|e| format!("smoke error: {e}"));
                format!(
                    "Forged & verified '{}' ({}) — saved to Forge tab.\nTest output: {}",
                    saved.name,
                    saved.runtime.label(),
                    sample.chars().take(400).collect::<String>()
                )
            }
            Err(e) => format!("ToolForge verification rejected '{name}': {e}"),
        }
    }

    fn run_forge_exec(&self, name: &str, input_json: &str) -> String {
        let parsed = serde_json::from_str::<Value>(if input_json.trim().is_empty() {
            "{}"
        } else {
            input_json
        });
        match parsed {
            Ok(val) => match self.forge.execute_tool(name, val) {
                Ok(out) => format!(
                    "Tool '{}' output:\n{}",
                    name,
                    serde_json::to_string_pretty(&out).unwrap_or_else(|_| out.to_string())
                ),
                Err(e) => format!("Tool '{name}' failed: {e}"),
            },
            Err(e) => format!("Invalid JSON input for tool '{name}': {e}"),
        }
    }

    pub async fn handle_chat<F>(&self, message: &str, on_progress: F) -> LocalTurnOutcome
    where
        F: FnMut(String, usize, usize),
    {
        self.handle_chat_with_hooks(message, on_progress, |_| {})
            .await
    }

    async fn decompose_prompt_llm(&self, message: &str) -> Option<Vec<String>> {
        let sys = "Split this user request into an ordered JSON array of independent desktop subtasks (max 6).\n\
                   Keep single-app compound goals like 'open ms paint and draw a smiley emoji' together as ONE item.\n\
                   Reply ONLY a JSON object: {\"tasks\":[\"...\"]}";
        let hist = vec![("user".to_string(), message.trim().to_string())];
        let resp = self
            .router
            .chat_text_opts(sys, &hist, VisionTier::Fast, 0.0, 160, 0.0)
            .await
            .ok()?;
        let v = parse_json_object(&resp.text)?;
        let arr = v.get("tasks")?.as_array()?;
        let mut out = Vec::new();
        for item in arr.iter().take(6) {
            if let Some(s) = item.as_str() {
                let t = s.trim();
                if t.len() >= 2 {
                    out.push(t.to_string());
                }
            }
        }
        if out.len() >= 2 {
            Some(out)
        } else {
            None
        }
    }

    async fn execute_single_subtask<F, G>(
        &self,
        message: &str,
        on_progress: &mut F,
        on_overlay: &mut G,
    ) -> LocalTurnOutcome
    where
        F: FnMut(String, usize, usize),
        G: FnMut(OverlayEvent),
    {
        // 1. Direct local memory commands ("remember that ...", "what did you just do", "forget ...").
        if let Some(mem_reply) = self
            .memory
            .lock()
            .ok()
            .and_then(|mut m| m.handle_memory_command(message))
        {
            return LocalTurnOutcome::Reply(mem_reply);
        }

        // 1b. Native wallpaper undo ("change back to that well pepper?" / "previous wallpaper").
        if is_wallpaper_undo_request(message) {
            let prev = self
                .memory
                .lock()
                .ok()
                .and_then(|m| m.previous_wallpaper().map(String::from));
            let (ok, reply) = match prev {
                Some(path) => {
                    let before_now = probe_wallpaper_path();
                    let out = execute_system_command(
                        &SystemCommand::SetWallpaper(path.clone()),
                        &self.platform,
                    );
                    let ok = out.starts_with("Wallpaper verified changed");
                    if ok {
                        if let Ok(mut m) = self.memory.lock() {
                            m.record_wallpaper_change(before_now.as_deref(), &path);
                        }
                    }
                    (ok, out)
                }
                None => (
                    false,
                    "No previous wallpaper is saved in local memory yet. Name an image file (e.g. 'set wallpaper to minato') to switch natively.".into(),
                ),
            };
            if let Ok(mut m) = self.memory.lock() {
                m.record_turn(message, "RevertWallpaper", TaskDomain::Wallpaper, None, ok, &reply);
            }
            return LocalTurnOutcome::Reply(reply);
        }

        // 2. Context-aware follow-up resolution ("to full", "reduce to 15", "still not reduced", "play tamil song").
        let (rewrite, mem_context, mem_recent) = self
            .memory
            .lock()
            .map(|m| {
                (
                    m.resolve_follow_up(message),
                    m.render_context_block(),
                    m.recent_user_messages(),
                )
            })
            .unwrap_or_else(|_| {
                (
                    ContextualRewrite {
                        prompt: message.trim().to_string(),
                        injected_app: None,
                        recheck_domain: None,
                    },
                    String::new(),
                    Vec::new(),
                )
            });

        // Handle "still now it is not reduced" / "not changed" complaints with real OS readback!
        if let Some(domain) = rewrite.recheck_domain {
            let reply = match domain {
                TaskDomain::Brightness => {
                    let target = self
                        .memory
                        .lock()
                        .ok()
                        .and_then(|m| m.last_brightness_target());
                    let actual = probe_brightness_pct();
                    match (target, actual) {
                        (Some(t), Some(a)) if (t as i32 - a as i32).abs() > 5 => {
                            let fix = execute_system_command(
                                &SystemCommand::BrightnessSet(t),
                                &self.platform,
                            );
                            format!("Hardware readback showed {a}% (expected {t}%). Retried: {fix}")
                        }
                        (Some(t), Some(a)) => format!(
                            "Verified from Windows WMI hardware readback: brightness IS currently {a}% (last requested {t}%). If it still looks bright, check adaptive brightness / GPU Vari-Bright or external monitor OSD."
                        ),
                        (_, Some(a)) => format!("Current hardware brightness readback: {a}%."),
                        _ => "Could not read hardware brightness (external monitor or unsupported driver).".into(),
                    }
                }
                TaskDomain::Wallpaper => match probe_wallpaper_path() {
                    Some(wp) => format!("Current wallpaper readback: '{wp}'."),
                    None => "Could not read active wallpaper path.".into(),
                },
                _ => "Rechecked latest state — please specify the exact value you want (e.g. 'set volume to 50%').".into(),
            };
            if let Ok(mut m) = self.memory.lock() {
                m.record_turn(message, "RecheckReadback", domain, None, true, &reply);
            }
            return LocalTurnOutcome::Reply(reply);
        }

        let effective_msg = rewrite.prompt.as_str();
        let injected_app = rewrite.injected_app;

        let mut recent_users = self
            .recent_user_msgs
            .lock()
            .map(|v| v.clone())
            .unwrap_or_default();
        if recent_users.is_empty() {
            recent_users = mem_recent;
        }
        let mut action = route_host_intent(effective_msg, &recent_users);
        if matches!(action, HostAction::Chat) && looks_actionable(effective_msg) {
            if let Some(routed) = self.classify_intent_llm(effective_msg).await {
                action = routed;
            }
        }
        let route_str = format!("{action:?}");
        self.logger.record(
            "chat_turn",
            json!({
                "message": message.chars().take(400).collect::<String>(),
                "effective": effective_msg.chars().take(400).collect::<String>(),
                "injected_app": injected_app,
                "route": route_str,
            }),
        );
        if let Ok(mut u) = self.recent_user_msgs.lock() {
            u.push(message.trim().to_string());
            if u.len() > 20 {
                let drop_n = u.len() - 20;
                u.drain(0..drop_n);
            }
        }

        let mut store_in_history = true;
        let mut mem_domain = TaskDomain::Chat;
        let mut mem_app: Option<String> = None;
        let mut mem_ok = true;

        let reply = match action {
            HostAction::SwitchWindow(title) => {
                mem_domain = TaskDomain::App;
                mem_app = Some(title.clone());
                match self.platform.focus_window(&title) {
                    Ok(win) => {
                        mem_app = Some(win.title.clone());
                        format!("Switched to '{}' ({}).", win.title, win.app)
                    }
                    Err(e) => {
                        mem_ok = false;
                        format!("Could not switch to '{title}': {e}")
                    }
                }
            }
            HostAction::OpenUrl(url) => {
                mem_domain = TaskDomain::App;
                match self.platform.open_app(&url) {
                    Ok(_) => format!("Opened {url} directly in your browser."),
                    Err(e) => {
                        mem_ok = false;
                        format!("Could not open {url}: {e}")
                    }
                }
            }
            HostAction::OpenApp(app) => {
                mem_domain = TaskDomain::App;
                mem_app = Some(app.clone());
                match self.platform.open_app(&app) {
                    Ok(launched) => format!("Opened '{launched}' natively."),
                    Err(e) => {
                        mem_ok = false;
                        format!("Could not open '{app}': {e}")
                    }
                }
            }
            HostAction::OpenSettings(uri) => {
                mem_domain = TaskDomain::Settings;
                mem_app = Some("Settings".into());
                if let Ok(mut m) = self.memory.lock() {
                    m.set_last_settings_pane(&uri);
                }
                match self.platform.open_app(&uri) {
                    Ok(_) => format!("Opened {uri}."),
                    Err(e) => {
                        mem_ok = false;
                        format!("Could not open Settings ({uri}): {e}")
                    }
                }
            }
            HostAction::SystemVolume(vol) => {
                mem_domain = TaskDomain::Volume;
                if let Ok(mut m) = self.memory.lock() {
                    let pct = match vol {
                        VolumeAction::Max => Some(100),
                        VolumeAction::Mute => Some(0),
                        VolumeAction::SetPercent(p) => Some(p),
                        _ => None,
                    };
                    if let Some(p) = pct {
                        m.set_volume_target(p);
                    }
                }
                self.apply_volume_action(vol)
            }
            HostAction::MediaKey(media) => {
                mem_domain = TaskDomain::Media;
                self.apply_media_action(media)
            }
            HostAction::SystemControl(cmd) => {
                mem_domain = match &cmd {
                    SystemCommand::BrightnessUp
                    | SystemCommand::BrightnessDown
                    | SystemCommand::BrightnessSet(_)
                    | SystemCommand::GetBrightness => TaskDomain::Brightness,
                    SystemCommand::SetWallpaper(_) => {
                        mem_app = Some("Settings".into());
                        TaskDomain::Wallpaper
                    }
                    _ => TaskDomain::Settings,
                };
                if let SystemCommand::BrightnessSet(pct) = &cmd {
                    if let Ok(mut m) = self.memory.lock() {
                        m.set_brightness_target(*pct);
                    }
                }
                if let Some((confirm_cmd, reason)) = cmd.requires_confirmation() {
                    if self.policy_mode() != CommandPolicyMode::TrustedSession {
                        return LocalTurnOutcome::NeedsCommandApproval {
                            command: confirm_cmd.to_string(),
                            reason,
                        };
                    }
                    self.run_terminal_confirmed(confirm_cmd)
                } else {
                    let wp_before = if matches!(cmd, SystemCommand::SetWallpaper(_)) {
                        probe_wallpaper_path()
                    } else {
                        None
                    };
                    let out = execute_system_command(&cmd, &self.platform);
                    if out.starts_with("Could not ") || out.contains("failed") || out.contains("unsupported") {
                        mem_ok = false;
                    }
                    if matches!(cmd, SystemCommand::SetWallpaper(_)) {
                        if let Some(rest) = out.strip_prefix("Wallpaper verified changed to '") {
                            let new_wp = rest.trim_end_matches("'.");
                            if !new_wp.is_empty() {
                                if let Ok(mut m) = self.memory.lock() {
                                    m.record_wallpaper_change(wp_before.as_deref(), new_wp);
                                }
                            }
                        }
                    }
                    if matches!(cmd, SystemCommand::BrightnessUp | SystemCommand::BrightnessDown) {
                        if let Some(idx) = out.find('%') {
                            let digits: String = out[..idx]
                                .chars()
                                .rev()
                                .take_while(|c| c.is_ascii_digit())
                                .collect::<String>()
                                .chars()
                                .rev()
                                .collect();
                            if let Ok(p) = digits.parse::<u8>() {
                                if let Ok(mut m) = self.memory.lock() {
                                    m.set_brightness_target(p);
                                }
                            }
                        }
                    }
                    out
                }
            }
            HostAction::RunTerminal(cmd) => {
                mem_domain = TaskDomain::Terminal;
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
                    PolicyDecision::Block { reason, .. } => {
                        mem_ok = false;
                        format!("Blocked: {reason}")
                    }
                    PolicyDecision::Confirm { reason, .. } => {
                        return LocalTurnOutcome::NeedsCommandApproval {
                            command: cmd,
                            reason,
                        };
                    }
                }
            }
            HostAction::ForgeCreate(spec) => {
                mem_domain = TaskDomain::Forge;
                self.run_forge_create(&spec).await
            }
            HostAction::ForgeRun { name, input_json } => {
                mem_domain = TaskDomain::Forge;
                self.run_forge_exec(&name, &input_json)
            }
            HostAction::GuiCursor(goal) => {
                store_in_history = false;
                mem_domain = TaskDomain::App;
                mem_app = extract_app_from_goal(&goal).or_else(|| injected_app.clone());
                let skydive = SkydiveCursorAgent::new(
                    Arc::clone(&self.platform),
                    Arc::clone(&self.router),
                )
                .with_logger(Arc::clone(&self.logger));
                let report = skydive
                    .run_goal_with_context(
                        &goal,
                        16,
                        Arc::clone(&self.cancel_flag),
                        &mem_context,
                        injected_app.as_deref(),
                        &mut *on_progress,
                        &mut *on_overlay,
                    )
                    .await;
                mem_ok = report.ok && report.done;
                self.logger.record(
                    "skydive_finish",
                    json!({
                        "goal": goal,
                        "ok": report.ok,
                        "done": report.done,
                        "cancelled": report.cancelled,
                        "fast_steps": report.fast_steps,
                        "expert_steps": report.expert_steps,
                        "steps": report.steps.len(),
                        "summary": report.summary,
                    }),
                );
                if report.cancelled {
                    report.summary
                } else {
                    format!(
                        "{} (fast={} · expert={})",
                        report.summary, report.fast_steps, report.expert_steps
                    )
                }
            }
            HostAction::Chat => {
                let mut hist = self.history.lock().map(|h| h.clone()).unwrap_or_default();
                hist.push(("user".to_string(), message.trim().to_string()));
                if hist.len() > 16 {
                    let drop_n = hist.len() - 16;
                    hist.drain(0..drop_n);
                }
                let ctx_section = if mem_context.trim().is_empty() {
                    String::new()
                } else {
                    format!("\n\nVERIFIED WORKING MEMORY:\n{mem_context}")
                };
                let sys = format!(
                    "You are PARADOX, a local desktop assistant running on {} ({}).\n\
                     STRICT RULES:\n\
                     1. This is a TEXT-ONLY reply — NO screen capture, cursor, click, draw, file-save, brightness, wallpaper, or volume tool ran in this turn.\n\
                     2. NEVER pretend you see the screen, NEVER narrate fake steps, NEVER say a drawing/file/volume/brightness/wallpaper change succeeded, NEVER output `(fast=...` or recommend Siri/macOS shortcuts on Windows.\n\
                     3. Keep answers concise (<= 4 sentences).{ctx_section}",
                    friendly_os_name(),
                    std::env::consts::ARCH
                );
                match self
                    .router
                    .chat_text_opts(&sys, &hist, VisionTier::Fast, 0.25, 384, 0.35)
                    .await
                {
                    Ok(r) => {
                        if looks_like_hallucinated_action(&r.text) {
                            store_in_history = false;
                            mem_ok = false;
                            self.logger.record(
                                "hallucination_blocked",
                                json!({"raw_reply": r.text.chars().take(400).collect::<String>()}),
                            );
                            "No desktop action ran for that message (it entered text chat). Try phrasing it directly like 'set brightness to 15%' or 'open ms paint and draw a smiley emoji' so PARADOX executes it natively.".into()
                        } else {
                            r.text
                        }
                    }
                    Err(e) => {
                        store_in_history = false;
                        mem_ok = false;
                        format!("Local model error: {e}")
                    }
                }
            }
        };

        if let Ok(mut m) = self.memory.lock() {
            m.record_turn(
                message,
                &route_str,
                mem_domain,
                mem_app,
                mem_ok,
                &sanitize_history_reply(&reply),
            );
        }

        if store_in_history {
            let clean_reply = sanitize_history_reply(&reply);
            if let Ok(mut h) = self.history.lock() {
                h.push(("user".to_string(), message.trim().to_string()));
                h.push(("assistant".to_string(), clean_reply));
                if h.len() > 20 {
                    let drop_n = h.len() - 20;
                    h.drain(0..drop_n);
                }
            }
        }
        self.logger.record(
            "chat_reply",
            json!({"reply": reply.chars().take(500).collect::<String>()}),
        );
        LocalTurnOutcome::Reply(reply)
    }

    pub async fn handle_chat_with_hooks<F, G>(
        &self,
        message: &str,
        mut on_progress: F,
        mut on_overlay: G,
    ) -> LocalTurnOutcome
    where
        F: FnMut(String, usize, usize),
        G: FnMut(OverlayEvent),
    {
        self.cancel_flag.store(false, Ordering::Release);

        let mut subtasks = decompose_prompt(message);
        if subtasks.is_empty() {
            return LocalTurnOutcome::Reply(String::new());
        }
        if subtasks.len() == 1 && looks_multi_task(message) {
            if let Some(llm_tasks) = self.decompose_prompt_llm(message).await {
                subtasks = llm_tasks;
            }
        }

        if subtasks.len() == 1 {
            return self
                .execute_single_subtask(&subtasks[0], &mut on_progress, &mut on_overlay)
                .await;
        }

        let total = subtasks.len();
        self.logger.record(
            "task_plan",
            json!({
                "total": total,
                "subtasks": subtasks,
            }),
        );

        let mut receipts = Vec::with_capacity(total);
        for (idx, task) in subtasks.iter().enumerate() {
            if self.cancel_flag.load(Ordering::Acquire) {
                receipts.push(SubTaskReceipt {
                    index: idx + 1,
                    total,
                    instruction: task.clone(),
                    outcome: SubTaskOutcome::Cancelled,
                });
                break;
            }

            on_progress(format!("Task {}/{total}: {task}", idx + 1), idx + 1, total);
            let out = self
                .execute_single_subtask(task, &mut on_progress, &mut on_overlay)
                .await;

            match out {
                LocalTurnOutcome::Reply(msg) => {
                    let failed = msg.starts_with("Could not ")
                        || msg.starts_with("Cannot ")
                        || msg.starts_with("Blocked: ")
                        || msg.starts_with("Terminal error:")
                        || msg.starts_with("Local model error:")
                        || msg.starts_with("app launch failed")
                        || msg.starts_with("invalid click_id")
                        || msg.starts_with("vision error:")
                        || msg.starts_with("capture failed:")
                        || msg.starts_with("[INCOMPLETE]")
                        || msg.starts_with("Stopped repeat-click loop")
                        || msg.contains("without confirmed completion");
                    let outcome = if self.cancel_flag.load(Ordering::Acquire) && msg.contains("Stopped") {
                        SubTaskOutcome::Cancelled
                    } else if failed {
                        SubTaskOutcome::Failed(msg.clone())
                    } else {
                        SubTaskOutcome::Done(msg.clone())
                    };
                    self.logger.record(
                        "subtask_done",
                        json!({
                            "index": idx + 1,
                            "total": total,
                            "task": task,
                            "failed": failed,
                            "reply": msg.chars().take(240).collect::<String>(),
                        }),
                    );
                    receipts.push(SubTaskReceipt {
                        index: idx + 1,
                        total,
                        instruction: task.clone(),
                        outcome,
                    });
                }
                LocalTurnOutcome::NeedsCommandApproval { command, reason } => {
                    receipts.push(SubTaskReceipt {
                        index: idx + 1,
                        total,
                        instruction: task.clone(),
                        outcome: SubTaskOutcome::PendingApproval {
                            command: command.clone(),
                            reason: reason.clone(),
                        },
                    });
                    let summary = format_multitask_summary(&receipts);
                    on_progress(summary, idx + 1, total);
                    return LocalTurnOutcome::NeedsCommandApproval {
                        command,
                        reason: format!("Task {}/{total} ('{task}'): {reason}", idx + 1),
                    };
                }
            }
        }

        LocalTurnOutcome::Reply(format_multitask_summary(&receipts))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::agent::vlm_client::{VlmBackend, VlmResponse};
    use crate::error::NodeError;
    use futures_util::future::BoxFuture;
    use paradox_platform::{MockPlatform, RecordedAction};
    use std::time::Duration;

    struct FakeChatBackend {
        reply: String,
    }

    impl VlmBackend for FakeChatBackend {
        fn id(&self) -> &str {
            "fake"
        }
        fn model(&self) -> &str {
            "fake-m"
        }
        fn is_configured(&self) -> bool {
            true
        }
        fn analyze_image<'a>(
            &'a self,
            _p: &'a str,
            _j: &'a [u8],
            tier: VisionTier,
            _t: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            let text = self.reply.clone();
            Box::pin(async move {
                Ok(VlmResponse {
                    text,
                    provider: "fake".into(),
                    model: "fake-m".into(),
                    tier,
                    latency_ms: 1,
                    used_fallback: false,
                })
            })
        }
        fn chat_text<'a>(
            &'a self,
            _s: &'a str,
            _h: &'a [(String, String)],
            tier: VisionTier,
            _t: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            self.analyze_image("", &[], tier, Duration::from_secs(1))
        }
    }

    #[test]
    fn sanitize_and_hallucination_guard_catch_screenshot_fakes() {
        assert_eq!(
            sanitize_history_reply("Stopped repeat-click loop on 'click 372,973' (fast=7 · expert=1)"),
            "Stopped repeat-click loop on 'click 372,973'"
        );
        assert!(looks_like_hallucinated_action(
            "The volume has been increased to 100%. (fast=3 · expert=1)"
        ));
        assert!(looks_like_hallucinated_action(
            "I can see MS Paint is open with a blank canvas."
        ));
        assert!(looks_like_hallucinated_action(
            "The file has been saved as \"Untitled.png\" on the desktop."
        ));
        assert!(!looks_like_hallucinated_action("Rust is a systems programming language."));
    }

    #[tokio::test]
    async fn local_agent_blocks_hallucinated_chat_and_runs_native_volume() {
        let mock = Arc::new(MockPlatform::new(100, 100));
        let backend: Arc<dyn VlmBackend> = Arc::new(FakeChatBackend {
            reply: "I can see MS Paint is open. The volume has been increased to 100%. (fast=3 · expert=1)".into(),
        });
        let router = Arc::new(TwoBrainRouter::new(backend, None, None));
        let dir = std::env::temp_dir().join(format!("paradox-agent-test-{}", uuid::Uuid::new_v4()));
        let forge = Arc::new(ToolForge::new(dir.clone(), vec![ToolCapability::FsRead]));
        let agent = LocalAgent::new(
            Arc::clone(&mock) as Arc<dyn PlatformBackend>,
            router,
            CommandPolicyMode::AutonomousSafe,
            forge,
        )
        .with_memory(MemoryStore::load(dir.join("memory.json")));

        // Native volume max presses volume_up without touching VLM!
        let out = agent.handle_chat("increse the volume to full", |_, _, _| {}).await;
        match out {
            LocalTurnOutcome::Reply(msg) => assert!(msg.contains("100%")),
            _ => panic!("expected reply"),
        }
        let presses = mock
            .recorded_actions()
            .iter()
            .filter(|a| matches!(a, RecordedAction::PressKey { chord } if chord == "volume_up"))
            .count();
        assert_eq!(presses, 50);

        // Pure chat that tries to hallucinate gets replaced by honest message.
        let chat_out = agent.handle_chat("tell me a joke", |_, _, _| {}).await;
        match chat_out {
            LocalTurnOutcome::Reply(msg) => assert!(msg.contains("No desktop action ran")),
            _ => panic!("expected honest fallback"),
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn local_agent_executes_multitask_prompt_and_gates_destructive_sys_controls() {
        let mock = Arc::new(MockPlatform::new(1280, 720));
        let backend: Arc<dyn VlmBackend> = Arc::new(FakeChatBackend {
            reply: "ok".into(),
        });
        let router = Arc::new(TwoBrainRouter::new(backend, None, None));
        let dir = std::env::temp_dir().join(format!("paradox-mt-test-{}", uuid::Uuid::new_v4()));
        let forge = Arc::new(ToolForge::new(dir.clone(), vec![ToolCapability::FsRead]));
        let agent = LocalAgent::new(
            Arc::clone(&mock) as Arc<dyn PlatformBackend>,
            router,
            CommandPolicyMode::AutonomousSafe,
            forge,
        )
        .with_memory(MemoryStore::load(dir.join("memory.json")));

        let mut progress = Vec::new();
        let out = agent
            .handle_chat(
                "open chrome and increase volume to full; snap left",
                |txt, i, n| progress.push((i, n, txt)),
            )
            .await;
        match out {
            LocalTurnOutcome::Reply(summary) => {
                assert!(summary.contains("[1/3]"), "missing task 1: {summary}");
                assert!(summary.contains("[2/3]"), "missing task 2: {summary}");
                assert!(summary.contains("[3/3]"), "missing task 3: {summary}");
            }
            _ => panic!("expected multitask summary reply"),
        }
        assert_eq!(progress.len(), 3);
        assert_eq!(progress[0].0, 1);
        assert_eq!(progress[2].0, 3);
        assert!(mock
            .recorded_actions()
            .contains(&RecordedAction::PressKey {
                chord: "win+left".into(),
            }));

        // Disruptive system controls must pause for confirmation in AutonomousSafe.
        match agent.handle_chat("sleep pc", |_, _, _| {}).await {
            LocalTurnOutcome::NeedsCommandApproval { reason, .. } => {
                assert!(reason.contains("sleep"));
            }
            _ => panic!("expected approval gate for sleep"),
        }
        match agent.handle_chat("empty recycle bin", |_, _, _| {}).await {
            LocalTurnOutcome::NeedsCommandApproval { reason, .. } => {
                assert!(reason.contains("Recycle Bin"));
            }
            _ => panic!("expected approval gate for empty recycle bin"),
        }

        // Offline helper handles safe volume/snap without requiring an unlocked model vault.
        let p: Arc<dyn PlatformBackend> = Arc::clone(&mock) as Arc<dyn PlatformBackend>;
        assert!(execute_offline_host_action(&p, &HostAction::SystemControl(SystemCommand::WindowSnap(SnapDir::Right))).is_some());
        assert!(execute_offline_host_action(&p, &HostAction::SystemControl(SystemCommand::Sleep)).is_none());

        // Regression: brightness/wallpaper hallucinations must be blocked in plain Chat.
        assert!(looks_like_hallucinated_action("Brightness set to 100%."));
        assert!(looks_like_hallucinated_action("Wallpaper changed to tuf.jpg"));
        assert!(looks_like_hallucinated_action("$m.WmiSetBrightness(1, 15)"));

        // Persistent memory commands work directly.
        match agent.handle_chat("remember that music app is Apple Music", |_, _, _| {}).await {
            LocalTurnOutcome::Reply(msg) => assert!(msg.contains("Saved to local memory")),
            _ => panic!("expected memory confirmation"),
        }
        match agent.handle_chat("show memory", |_, _, _| {}).await {
            LocalTurnOutcome::Reply(msg) => assert!(msg.contains("Apple Music")),
            _ => panic!("expected memory listing"),
        }

        let _ = std::fs::remove_dir_all(&dir);
    }
}
