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
pub mod conversational;
pub mod forge;
pub mod host_router;
pub mod memory;
pub mod memory_orchestrator;
pub mod model_vault;
pub mod os_secret;
pub mod policy;
pub mod router;
pub mod self_improve;
pub mod skydive;
pub mod sys_control;
pub mod task_planner;
pub mod tinyasr;
pub mod trace_log;
pub mod verifier;
pub mod vlm_client;
pub mod voice;
pub mod voice_gate;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use chrono::Utc;
use paradox_platform::PlatformBackend;
use serde_json::{json, Value};

pub use action_guard::{
    diff_ui_elements, is_committing_action, normalize_commit_text, verify_action_outcome,
    ActionVerdict, IdempotencyLedger,
};
pub use conversational::{
    format_turn_reply, strip_step_counters, to_spoken_text, ConversationalReply, ReplyLang,
    ToneMode,
};
pub use forge::blood::{BloodToolchain, ToolCapability};
pub use forge::{ToolForge, ToolManifest, ToolRuntime};
pub use host_router::{
    extract_app_from_goal, is_wallpaper_undo_request, looks_actionable, normalize_os_typos,
    resolve_retry_goal, route_host_intent, strip_conversational_prefix, HostAction, MediaAction,
    VolumeAction,
};
pub use memory::{default_memory_path, ContextualRewrite, MemoryStore, TaskDomain, TurnMemory};
pub use memory_orchestrator::{
    default_memory_graph_path, should_extract_memories_llm, MemoryKind, MemoryNode, MemoryOp,
    MemoryOrchestrator, RecallHit,
};
pub use model_vault::{
    default_model_vault_path, normalize_model_id, validate_model_url, ModelEndpointConfig,
    ModelVaultConfig, ProviderKind,
};
pub use os_secret::{
    default_os_models_path, import_from_env_file, load_os_models, migrate_legacy_vault,
    save_os_models,
};
pub use policy::{CommandPolicy, CommandPolicyMode, PolicyDecision};
pub use router::TwoBrainRouter;
pub use self_improve::{
    handle_self_improve_command, is_correction_phrase, ArchiveEntry, LearnedHint, SelfImprover,
    UserProfile,
};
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
pub use voice_gate::{GateDecision, GateReason, VoiceGate};

/// Result of handling one local chat turn through `LocalAgent`.
#[derive(Debug, Clone)]
pub enum LocalTurnOutcome {
    Reply(String),
    NeedsCommandApproval { command: String, reason: String },
}

/// Rich tri-part result keeping UI chat, spoken TTS, and diagnostic detail cleanly separated.
#[derive(Debug, Clone)]
pub enum LocalTurnRichOutcome {
    Reply(ConversationalReply),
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
        "i'll close ",
        "let me close ",
        "i searched for ",
        "let me search for ",
        "i'm not able to see your screen",
        "no visual access",
        "blind to what's on screen",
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
        HostAction::MaximizeWindow(maybe_app) => {
            if let Some(app) = maybe_app {
                let _ = platform.focus_window(app);
                std::thread::sleep(std::time::Duration::from_millis(80));
            }
            Some(execute_system_command(
                &SystemCommand::WindowSnap(crate::agent::sys_control::SnapDir::Maximize),
                platform,
            ))
        }
        HostAction::PressKey(chord) => Some(match platform.press_key(chord) {
            Ok(()) => format!("Pressed {chord}."),
            Err(e) => format!("Could not press {chord}: {e}"),
        }),
        HostAction::KeySequence(chords) => {
            for (i, ch) in chords.iter().enumerate() {
                if let Err(e) = platform.press_key(ch) {
                    return Some(format!("Could not press {ch}: {e}"));
                }
                if i + 1 < chords.len() {
                    std::thread::sleep(std::time::Duration::from_millis(45));
                }
            }
            Some(format!("Pressed {}.", chords.join(" then ")))
        }
        HostAction::TypeText { text, press_enter } => {
            if let Err(e) = platform.type_text(text) {
                return Some(format!("Could not type text: {e}"));
            }
            if *press_enter {
                std::thread::sleep(std::time::Duration::from_millis(90));
                if let Err(e) = platform.press_key("enter") {
                    return Some(format!("Typed text, but could not press enter: {e}"));
                }
            }
            Some(if *press_enter {
                format!("Typed '{text}' and pressed Enter.")
            } else {
                format!("Typed '{text}'.")
            })
        }
        HostAction::CloseApp(app) => Some(match platform.focus_window(app) {
            Ok(win) => {
                std::thread::sleep(std::time::Duration::from_millis(80));
                match platform.press_key("alt+f4") {
                    Ok(()) => format!("Closed '{}'.", win.title),
                    Err(e) => format!("Could not close '{}': {e}", win.title),
                }
            }
            Err(e) => format!("Could not find open window for '{app}': {e}"),
        }),
        HostAction::DescribeScreen(_) => None,
        HostAction::SetLanguage(_) => None,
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
        | HostAction::AutoForgeAndRun(_)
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
    orchestrator: Mutex<MemoryOrchestrator>,
    self_improver: Mutex<SelfImprover>,
    tone: Mutex<ToneMode>,
    lang_pref: Mutex<Option<ReplyLang>>,
    cancel_flag: Arc<AtomicBool>,
    run_lock: tokio::sync::Mutex<()>,
    forge_dirty: AtomicBool,
    lang_dirty: Mutex<Option<ReplyLang>>,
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
        let memory_store = MemoryStore::load_default();
        let si_store = SelfImprover::load_default();
        let orch = MemoryOrchestrator::load_default(
            &memory_store.snapshot_facts(),
            &si_store.profile().aliases,
        );
        Self {
            platform,
            router,
            policy: Mutex::new(CommandPolicy::new(policy_mode)),
            forge,
            logger: Arc::new(TraceLogger::new(default_log_dir())),
            memory: Mutex::new(memory_store),
            orchestrator: Mutex::new(orch),
            self_improver: Mutex::new(si_store),
            tone: Mutex::new(ToneMode::Friend),
            lang_pref: Mutex::new(None),
            cancel_flag: Arc::new(AtomicBool::new(false)),
            run_lock: tokio::sync::Mutex::new(()),
            forge_dirty: AtomicBool::new(false),
            lang_dirty: Mutex::new(None),
            history: Mutex::new(Vec::new()),
            recent_user_msgs: Mutex::new(Vec::new()),
        }
    }

    pub fn with_self_improver(mut self, si: SelfImprover) -> Self {
        self.self_improver = Mutex::new(si);
        self
    }

    pub fn set_tone(&self, tone: ToneMode) {
        if let Ok(mut t) = self.tone.lock() {
            *t = tone;
        }
        if let Ok(mut si) = self.self_improver.lock() {
            si.set_preferred_tone(tone);
        }
    }

    pub fn set_lang_pref(&self, pref: Option<ReplyLang>) {
        if let Ok(mut l) = self.lang_pref.lock() {
            *l = pref;
        }
        if let Ok(mut si) = self.self_improver.lock() {
            si.set_preferred_language(pref);
        }
    }

    /// Consume a pending voice/chat language switch triggered inside `LocalAgent`.
    pub fn take_lang_pref_update(&self) -> Option<ReplyLang> {
        self.lang_dirty.lock().ok().and_then(|mut s| s.take())
    }

    /// If the foreground window is PARADOX itself, focus the last target app (or explicit hint)
    /// so keyboard shortcuts and direct typing land inside the user's app instead of our chatbox.
    fn focus_target_if_paradox_active(&self, explicit_hint: Option<&str>) {
        let active_is_paradox = self
            .platform
            .list_windows()
            .ok()
            .and_then(|wins| wins.into_iter().find(|w| w.is_foreground))
            .map(|w| {
                w.title.to_ascii_lowercase().contains("paradox")
                    || w.app.to_ascii_lowercase().contains("paradox")
            })
            .unwrap_or(false);
        if !active_is_paradox {
            return;
        }
        let target = explicit_hint.map(String::from).or_else(|| {
            self.memory
                .lock()
                .ok()
                .and_then(|m| m.last_app().map(String::from))
        });
        if let Some(app) = target {
            if !app.to_ascii_lowercase().contains("paradox")
                && self.platform.focus_window(&app).is_ok()
            {
                std::thread::sleep(std::time::Duration::from_millis(90));
            }
        }
    }

    pub fn self_improver_snapshot(&self) -> UserProfile {
        self.self_improver
            .lock()
            .map(|si| si.profile().clone())
            .unwrap_or_default()
    }

    pub fn memory_facts_snapshot(&self) -> Vec<(String, String)> {
        let mut out = Vec::new();
        if let Ok(orch) = self.orchestrator.lock() {
            for n in orch.snapshot_active().into_iter().rev().take(24) {
                out.push((format!("[{}] {}", n.kind.tag(), n.subject), n.text));
            }
        }
        if out.is_empty() {
            if let Ok(m) = self.memory.lock() {
                out = m.snapshot_facts();
            }
        }
        out
    }

    pub fn delete_learned_hint(&self, id: &str) -> bool {
        self.self_improver
            .lock()
            .map(|mut si| si.delete_hint(id))
            .unwrap_or(false)
    }

    pub fn clear_learned_hints(&self) {
        if let Ok(mut si) = self.self_improver.lock() {
            si.clear_hints();
        }
    }

    pub fn distill_now(&self) -> bool {
        self.self_improver
            .lock()
            .map(|mut si| si.distill_deterministic())
            .unwrap_or(false)
    }

    pub fn recent_archive_entries(&self, limit: usize) -> Vec<ArchiveEntry> {
        self.self_improver
            .lock()
            .map(|si| si.read_recent_archive(limit))
            .unwrap_or_default()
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
        let catalog = self.forge.catalog_summary(16);
        let hints = self
            .self_improver
            .lock()
            .map(|si| si.render_hints_block())
            .unwrap_or_default();
        let cat_section = if catalog.is_empty() {
            String::new()
        } else {
            format!("\nSaved reusable ToolForge tools (prefer `forge_run` when matching):\n{catalog}\n")
        };
        let hint_section = if hints.is_empty() {
            String::new()
        } else {
            format!("\n{hints}\n")
        };
        let sys = format!(
            "Classify the user's message on Windows/Linux desktop into ONE JSON object.\n\
             Use the recent conversation to resolve pronouns like 'it' or 'that app'.\n\
             Valid actions:\n\
             - {{\"action\":\"gui\",\"arg\":\"<goal>\"}} for clicking, drawing, Paint, playing a song by name, navigating UI\n\
             - {{\"action\":\"open_app\",\"arg\":\"<app name>\"}} for opening a single app\n\
             - {{\"action\":\"open_url\",\"arg\":\"<https://...>\"}} for opening a website\n\
             - {{\"action\":\"press_key\",\"arg\":\"ctrl+m|f5|enter|ctrl+s|...\"}} for keyboard shortcuts (e.g. 'add new slide' in PowerPoint -> ctrl+m)\n\
             - {{\"action\":\"window_snap\",\"arg\":\"<app or empty>\"}} for maximize / full screen / resize window\n\
             - {{\"action\":\"volume\",\"arg\":\"max|up|down|mute|unmute|0..100\"}} for volume control\n\
             - {{\"action\":\"settings\",\"arg\":\"ms-settings:sound|display|network-wifi|bluetooth|\"}} for OS settings\n\
             - {{\"action\":\"forge_run\",\"arg\":\"<saved_tool_name>\",\"input\":{{}}}} to reuse a saved ToolForge tool\n\
             - {{\"action\":\"auto_forge\",\"arg\":\"<goal>\"}} when a small safe script/tool solves the task faster/better than GUI clicking\n\
             - {{\"action\":\"forge_create\",\"arg\":\"<tool description>\"}} when explicitly asked to build/create a reusable tool\n\
             - {{\"action\":\"chat\",\"arg\":\"\"}} for general Q&A only\n\
             {cat_section}{hint_section}Reply ONLY JSON."
        );
        let mut hist = self
            .history
            .lock()
            .map(|h| {
                let start = h.len().saturating_sub(4);
                h[start..].to_vec()
            })
            .unwrap_or_default();
        hist.push(("user".to_string(), message.trim().to_string()));
        let resp = self
            .router
            .chat_text_opts(&sys, &hist, VisionTier::Fast, 0.0, 128, 0.0)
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
            "open_url" if arg.starts_with("http://") || arg.starts_with("https://") => {
                Some(HostAction::OpenUrl(arg.to_string()))
            }
            "press_key" if !arg.is_empty() => Some(HostAction::PressKey(arg.to_ascii_lowercase())),
            "window_snap" => Some(HostAction::MaximizeWindow(if arg.is_empty() {
                None
            } else {
                Some(arg.to_string())
            })),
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
            "forge_run" if !arg.is_empty() => {
                let input_json = v
                    .get("input")
                    .map(|val| val.to_string())
                    .unwrap_or_else(|| "{}".to_string());
                Some(HostAction::ForgeRun {
                    name: arg.to_string(),
                    input_json,
                })
            }
            "auto_forge" if !arg.is_empty() => Some(HostAction::AutoForgeAndRun(arg.to_string())),
            "forge_create" if !arg.is_empty() => Some(HostAction::ForgeCreate(arg.to_string())),
            _ => None,
        }
    }

    async fn run_forge_create(&self, spec: &str, auto_mode: bool) -> String {
        let prefer_blood = self.forge.blood_status().is_some();
        let runtime_hint = if prefer_blood {
            "blood (entrypoint main.blood, include exact `needs { ... }` using only FsRead, FsWrite, Clock, Process, Env)"
        } else {
            "python (entrypoint tool.py, reads JSON object from sys.stdin and prints JSON object to stdout)"
        };
        let mut last_err: Option<String> = None;
        for attempt in 0..2 {
            let repair_note = match &last_err {
                Some(err) => format!("\nPrevious attempt failed verification with stderr/error:\n{err}\nFix the issue and return valid JSON."),
                None => String::new(),
            };
            let sys = format!(
                "You are PARADOX ToolForge. Generate a tiny, safe, self-contained tool matching the user's spec.\n\
                 Preferred runtime: {runtime_hint}.\n\
                 Allowed capabilities ONLY: FsRead, FsWrite, Clock, Process, Env (NO Net!).\n\
                 Reply ONLY JSON with keys:\n\
                 {{\"name\":\"snake_case_name\",\"description\":\"...\",\"runtime\":\"blood|python|powershell|node\",\
                   \"entrypoint\":\"tool.py\",\"capabilities\":[\"FsRead\"],\"source\":\"...\",\"test_input\":{{}}}}{repair_note}"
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
                last_err = Some("Response was not a valid JSON object.".into());
                continue;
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
                last_err = Some("Incomplete tool name or source.".into());
                continue;
            }
            // Enforce CommandPolicy hard-blocks on generated script contents before saving/running.
            if let Ok(pol) = self.policy.lock() {
                if let PolicyDecision::Block { reason, .. } = pol.evaluate(source) {
                    return format!("ToolForge blocked unsafe generated code: {reason}");
                }
            }
            let mut capabilities = Vec::new();
            let mut bad_cap = None;
            if let Some(arr) = v.get("capabilities").and_then(Value::as_array) {
                for item in arr {
                    if let Some(s) = item.as_str() {
                        if let Some(cap) = ToolCapability::from_blood_name(s) {
                            capabilities.push(cap);
                        } else {
                            bad_cap = Some(s.to_string());
                            break;
                        }
                    }
                }
            }
            if let Some(s) = bad_cap {
                return format!("ToolForge blocked unknown capability '{s}'.");
            }
            let test_input = v
                .get("test_input")
                .cloned()
                .unwrap_or_else(|| Value::Object(Default::default()));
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
                .create_and_verify_or_cleanup(manifest, source, test_input.clone())
            {
                Ok(saved) => {
                    self.forge_dirty.store(true, Ordering::Release);
                    let sample = self
                        .forge
                        .execute_tool(&saved.name, test_input)
                        .map(|out| {
                            out.get("message")
                                .and_then(|v| v.as_str())
                                .map(|s| s.to_string())
                                .unwrap_or_else(|| out.to_string())
                        })
                        .unwrap_or_else(|e| format!("smoke error: {e}"));
                    let clean_sample: String = sample.chars().take(300).collect();
                    return if auto_mode {
                        format!(
                            "I built and ran a helper tool called '{}' and got: {}",
                            saved.name, clean_sample
                        )
                    } else {
                        format!(
                            "Saved and verified '{}' in your Forge tab. Result: {}",
                            saved.name, clean_sample
                        )
                    };
                }
                Err(e) => {
                    let msg = redact_secrets(&e.to_string());
                    if attempt == 0 && !msg.contains("not permitted") {
                        last_err = Some(msg.chars().take(240).collect());
                        continue;
                    }
                    return format!("I couldn't verify the helper tool '{name}': {msg}");
                }
            }
        }
        format!(
            "I couldn't build a verified helper tool just now ({}).",
            last_err.unwrap_or_else(|| "unknown error".into())
        )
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
        // 1. Direct local memory orchestrator (natural rules/aliases/prefs/facts) & self-improvement commands.
        if let Some(orch_reply) = self
            .orchestrator
            .lock()
            .ok()
            .and_then(|mut o| o.capture_explicit_memory(message))
        {
            if let Ok(mut m) = self.memory.lock() {
                let _ = m.handle_memory_command(message);
                m.record_turn(message, "MemorySave", TaskDomain::Chat, None, true, &orch_reply);
            }
            return LocalTurnOutcome::Reply(orch_reply);
        }
        if let Some(mem_reply) = self
            .memory
            .lock()
            .ok()
            .and_then(|mut m| m.handle_memory_command(message))
        {
            return LocalTurnOutcome::Reply(mem_reply);
        }
        if let Some(si_reply) = self
            .self_improver
            .lock()
            .ok()
            .and_then(|mut si| handle_self_improve_command(&mut si, message))
        {
            return LocalTurnOutcome::Reply(si_reply);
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
        let mut was_cancelled = false;

        let recent_archive = self
            .self_improver
            .lock()
            .map(|si| si.read_recent_archive(60))
            .unwrap_or_default();
        let tiered_context = self
            .orchestrator
            .lock()
            .map(|o| o.build_tiered_context(effective_msg, &mem_context, &recent_archive))
            .unwrap_or_else(|_| mem_context.clone());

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
            HostAction::MaximizeWindow(maybe_app) => {
                mem_domain = TaskDomain::App;
                if let Some(app) = maybe_app.as_ref() {
                    mem_app = Some(app.clone());
                    let _ = self.platform.focus_window(app);
                    std::thread::sleep(std::time::Duration::from_millis(90));
                }
                let out = execute_system_command(
                    &SystemCommand::WindowSnap(crate::agent::sys_control::SnapDir::Maximize),
                    &self.platform,
                );
                if let Some(app) = maybe_app {
                    format!("Maximized {app} for you.")
                } else {
                    out
                }
            }
            HostAction::PressKey(chord) => {
                mem_domain = TaskDomain::App;
                let hint = if chord == "ctrl+m" {
                    Some("PowerPoint")
                } else {
                    None
                };
                self.focus_target_if_paradox_active(hint);
                match self.platform.press_key(&chord) {
                    Ok(()) => format!("Pressed {chord} for you."),
                    Err(e) => {
                        mem_ok = false;
                        format!("Could not press {chord}: {e}")
                    }
                }
            }
            HostAction::KeySequence(chords) => {
                mem_domain = TaskDomain::App;
                self.focus_target_if_paradox_active(None);
                let mut err_msg = None;
                for (i, ch) in chords.iter().enumerate() {
                    if let Err(e) = self.platform.press_key(ch) {
                        err_msg = Some(format!("Could not press {ch}: {e}"));
                        break;
                    }
                    if i + 1 < chords.len() {
                        std::thread::sleep(std::time::Duration::from_millis(45));
                    }
                }
                match err_msg {
                    Some(e) => {
                        mem_ok = false;
                        e
                    }
                    None => format!("Done — ran {}.", chords.join(" then ")),
                }
            }
            HostAction::TypeText { text, press_enter } => {
                mem_domain = TaskDomain::App;
                self.focus_target_if_paradox_active(None);
                if let Err(e) = self.platform.type_text(&text) {
                    mem_ok = false;
                    format!("Could not type that: {e}")
                } else if press_enter {
                    std::thread::sleep(std::time::Duration::from_millis(90));
                    match self.platform.press_key("enter") {
                        Ok(()) => "Typed that and pressed Enter.".into(),
                        Err(e) => {
                            mem_ok = false;
                            format!("Typed that, but couldn't press Enter: {e}")
                        }
                    }
                } else {
                    "Typed that for you.".into()
                }
            }
            HostAction::SetLanguage(lang) => {
                self.set_lang_pref(Some(lang));
                if let Ok(mut d) = self.lang_dirty.lock() {
                    *d = Some(lang);
                }
                match lang {
                    ReplyLang::Ta => "சரி, இனிமேல் தமிழில் பேசுகிறேன். என்ன உதவி வேண்டும்?".into(),
                    ReplyLang::Tanglish => "சரி, இனிமேல் தமிழில் பேசுகிறேன். என்ன உதவி வேண்டும்?".into(),
                    ReplyLang::En => "Sure, switching back to English. What do you need?".into(),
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
            HostAction::CloseApp(app) => {
                mem_domain = TaskDomain::App;
                let resolved_app = self
                    .orchestrator
                    .lock()
                    .ok()
                    .and_then(|o| o.resolve_alias(&app).map(String::from))
                    .unwrap_or_else(|| app.clone());
                mem_app = Some(resolved_app.clone());
                match self.platform.focus_window(&resolved_app) {
                    Ok(win) => {
                        std::thread::sleep(std::time::Duration::from_millis(80));
                        match self.platform.press_key("alt+f4") {
                            Ok(()) => format!("Closed {} for you.", win.title),
                            Err(e) => {
                                mem_ok = false;
                                format!("Could not close {}: {e}", win.title)
                            }
                        }
                    }
                    Err(e) => {
                        mem_ok = false;
                        format!("I couldn't find an open window for {resolved_app}: {e}")
                    }
                }
            }
            HostAction::DescribeScreen(q) => {
                mem_domain = TaskDomain::App;
                match self.platform.capture_screen() {
                    Ok(f) => {
                        let jpeg = paradox_platform::prepare_vlm_frame_with_diff_rgb(
                            f.width, f.height, &f.raw_rgb, &[], None, 1280, 720, 72,
                        )
                        .map(|(b, _, _)| b)
                        .unwrap_or(f.jpeg_bytes);
                        let p = format!(
                            "Answer the user's question about their CURRENT live desktop screenshot honestly and concisely (1-2 sentences, no emojis/paths/markdown). Question: {q}"
                        );
                        match self.router.analyze_image(&p, &jpeg, VisionTier::Fast).await {
                            Ok(r) => r.text,
                            Err(e) => {
                                mem_ok = false;
                                format!("I took a screenshot, but couldn't analyze it just now: {e}")
                            }
                        }
                    }
                    Err(e) => {
                        mem_ok = false;
                        format!("Couldn't capture your screen just now: {e}")
                    }
                }
            }
            HostAction::OpenApp(app) => {
                mem_domain = TaskDomain::App;
                let resolved_app = self
                    .orchestrator
                    .lock()
                    .ok()
                    .and_then(|o| o.resolve_alias(&app).map(String::from))
                    .unwrap_or_else(|| app.clone());
                mem_app = Some(resolved_app.clone());
                match self.platform.open_app(&resolved_app) {
                    Ok(launched) => format!("Opened '{launched}' natively."),
                    Err(e) => {
                        mem_ok = false;
                        format!("Could not open '{resolved_app}': {e}")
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
                let r = self.run_forge_create(&spec, false).await;
                if r.contains("couldn't") || r.contains("blocked") || r.contains("failed") {
                    mem_ok = false;
                }
                r
            }
            HostAction::AutoForgeAndRun(spec) => {
                mem_domain = TaskDomain::Forge;
                let r = self.run_forge_create(&spec, true).await;
                if r.contains("couldn't") || r.contains("blocked") || r.contains("failed") {
                    mem_ok = false;
                }
                r
            }
            HostAction::ForgeRun { name, input_json } => {
                mem_domain = TaskDomain::Forge;
                let r = self.run_forge_exec(&name, &input_json);
                if r.starts_with("Tool '") && (r.contains("failed:") || r.starts_with("Invalid JSON")) {
                    mem_ok = false;
                }
                r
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
                        &tiered_context,
                        injected_app.as_deref(),
                        &mut *on_progress,
                        &mut *on_overlay,
                    )
                    .await;
                was_cancelled = report.cancelled;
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
                let ctx_section = if tiered_context.trim().is_empty() {
                    String::new()
                } else {
                    format!("\n\nTIERED MEMORY (CORE + WORKING + RECALL):\n{tiered_context}")
                };
                let hints_text = self
                    .self_improver
                    .lock()
                    .map(|si| si.render_hints_block())
                    .unwrap_or_default();
                let hints_section = if hints_text.trim().is_empty() {
                    String::new()
                } else {
                    format!("\n\n{hints_text}")
                };
                let active_tone = self.tone.lock().map(|t| *t).unwrap_or_default();
                let lang_hint = self
                    .lang_pref
                    .lock()
                    .ok()
                    .and_then(|l| *l)
                    .unwrap_or_else(|| ReplyLang::detect(message));
                let lang_rule = match lang_hint {
                    ReplyLang::Ta | ReplyLang::Tanglish => "Reply naturally in everyday spoken Tamil script (பேச்சுத் தமிழ்), NOT stiff literary Tamil and NOT romanized Tanglish, keeping sentences short for clear Tamil neural voice.",
                    ReplyLang::En => "Reply naturally in clear, spoken-friendly English.",
                };
                let sys = format!(
                    "You are PARADOX, a local desktop assistant running on {} ({}) with FULL live screen vision and native OS control (apps, websites, windows, keyboard shortcuts, cursor automation, volume, brightness, wallpaper).\n\
                     STYLE: {} {}\n\
                     STRICT RULES:\n\
                     1. No desktop tool ran in this specific turn (it routed to text chat). NEVER claim you are blind, lack visual access, or lack the ability to launch apps, close windows, resize windows, open websites, or press shortcuts!\n\
                     2. NEVER pretend an action succeeded or invent search results when no tool ran in this turn, NEVER output `(fast=...`, raw paths, JSON, or Siri/macOS shortcuts on Windows.\n\
                     3. Keep answers natural, warm, and short (1-2 sentences). If the user wanted a desktop action, briefly ask them to phrase it directly (e.g. 'open PowerPoint', 'close Chrome', 'what is on my screen', 'press ctrl+m').\n\
                     4. NEVER include emojis, emoticons, file paths, IP/email addresses, URLs, markdown symbols, or error codes.{ctx_section}{hints_section}",
                    friendly_os_name(),
                    std::env::consts::ARCH,
                    active_tone.prompt_directive(),
                    lang_rule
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

        let clean_chat = {
            let tone = self.tone.lock().map(|t| *t).unwrap_or_default();
            let pref = self.lang_pref.lock().ok().and_then(|l| *l);
            format_turn_reply(message, &reply, pref, tone, !mem_ok)
        };
        if let Ok(mut m) = self.memory.lock() {
            m.record_turn(
                message,
                &route_str,
                mem_domain,
                mem_app.clone(),
                mem_ok,
                &sanitize_history_reply(&clean_chat.chat_text),
            );
        }
        // Optional Mem0-style structured fact/rule extraction ONLY on teach/preference/correction turns.
        if mem_ok && should_extract_memories_llm(message) {
            let maybe_prompt = self
                .orchestrator
                .lock()
                .ok()
                .map(|o| o.build_extraction_prompt(message));
            if let Some(prompt) = maybe_prompt {
                let hist = vec![("user".to_string(), prompt)];
                if let Ok(r) = self
                    .router
                    .chat_text_opts("Extract durable memory ops as JSON only.", &hist, VisionTier::Fast, 0.0, 220, 0.0)
                    .await
                {
                    let ops = MemoryOrchestrator::parse_ops_json(&r.text);
                    if !ops.is_empty() {
                        if let Ok(mut o) = self.orchestrator.lock() {
                            o.apply_ops(ops, "llm_extract");
                        }
                    }
                }
            }
        }
        if let Ok(mut si) = self.self_improver.lock() {
            si.record_turn(ArchiveEntry {
                ts: Utc::now().to_rfc3339(),
                user: message.to_string(),
                chat_reply: clean_chat.chat_text.clone(),
                route: route_str.clone(),
                domain: format!("{mem_domain:?}").to_ascii_lowercase(),
                app: mem_app,
                ok: mem_ok,
                language: clean_chat.language,
                error_kind: if was_cancelled {
                    Some("cancelled".into())
                } else if mem_ok {
                    None
                } else {
                    Some("turn_failed".into())
                },
            });
            if !was_cancelled && si.should_distill(message, mem_ok) {
                si.distill_deterministic();
            }
        }

        if store_in_history {
            let clean_reply = sanitize_history_reply(&clean_chat.chat_text);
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
            json!({
                "reply": clean_chat.chat_text.chars().take(500).collect::<String>(),
                "tech": clean_chat.tech_detail.chars().take(500).collect::<String>(),
            }),
        );
        LocalTurnOutcome::Reply(clean_chat.chat_text)
    }

    /// Handle a chat turn returning cleanly separated `(chat_text, spoken_text, tech_detail, language)`.
    pub async fn handle_chat_rich_with_hooks<F, G>(
        &self,
        message: &str,
        on_progress: F,
        on_overlay: G,
    ) -> LocalTurnRichOutcome
    where
        F: FnMut(String, usize, usize),
        G: FnMut(OverlayEvent),
    {
        match self
            .handle_chat_with_hooks(message, on_progress, on_overlay)
            .await
        {
            LocalTurnOutcome::Reply(raw) => {
                let tone = self.tone.lock().map(|t| *t).unwrap_or_default();
                let pref = self.lang_pref.lock().ok().and_then(|l| *l);
                let failed = raw.contains("couldn't") || raw.contains("temporarily busy");
                LocalTurnRichOutcome::Reply(format_turn_reply(message, &raw, pref, tone, failed))
            }
            LocalTurnOutcome::NeedsCommandApproval { command, reason } => {
                LocalTurnRichOutcome::NeedsCommandApproval { command, reason }
            }
        }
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
        // Cancel any prior in-flight task and serialize execution so two Skydive loops never fight over the mouse.
        self.cancel_flag.store(true, Ordering::Release);
        let _run_guard = self.run_lock.lock().await;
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

    #[tokio::test]
    async fn local_agent_returns_clean_chat_and_triggers_auto_forge() {
        struct SeqBackend {
            calls: Mutex<usize>,
        }
        impl VlmBackend for SeqBackend {
            fn id(&self) -> &str { "seq" }
            fn model(&self) -> &str { "seq-m" }
            fn is_configured(&self) -> bool { true }
            fn analyze_image<'a>(
                &'a self,
                _p: &'a str,
                _j: &'a [u8],
                tier: VisionTier,
                _t: Duration,
            ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
                Box::pin(async move {
                    Ok(VlmResponse {
                        text: "ok".into(),
                        provider: "seq".into(),
                        model: "seq-m".into(),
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
                let n = {
                    let mut g = self.calls.lock().unwrap();
                    let cur = *g;
                    *g += 1;
                    cur
                };
                let text = match n {
                    0 => r#"{"action":"auto_forge","arg":"sum two numbers"}"#.to_string(),
                    1 => r#"{"name":"quick_sum","description":"sums a and b","runtime":"python","entrypoint":"tool.py","capabilities":[],"source":"import json,sys\nd=json.load(sys.stdin)\nprint(json.dumps({'sum':d.get('a',0)+d.get('b',0)}))\n","test_input":{"a":4,"b":5}}"#.to_string(),
                    _ => r#"{"action":"forge_run","arg":"quick_sum","input":{"a":10,"b":15}}"#.to_string(),
                };
                Box::pin(async move {
                    Ok(VlmResponse {
                        text,
                        provider: "seq".into(),
                        model: "seq-m".into(),
                        tier,
                        latency_ms: 1,
                        used_fallback: false,
                    })
                })
            }
        }

        let mock = Arc::new(MockPlatform::new(1280, 720));
        let dir = std::env::temp_dir().join(format!("paradox-autoforge-{}", uuid::Uuid::new_v4()));
        let forge = Arc::new(ToolForge::new(dir.join("forge"), vec![ToolCapability::FsRead]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::new(SeqBackend { calls: Mutex::new(0) }),
            None,
            None,
        ));
        let agent = LocalAgent::new(
            mock as Arc<dyn PlatformBackend>,
            router,
            CommandPolicyMode::AutonomousSafe,
            forge,
        )
        .with_memory(MemoryStore::load(dir.join("memory.json")))
        .with_self_improver(SelfImprover::load(dir.join("si")));

        // Turn 1: auto-creates, verifies, and executes quick_sum.
        match agent.handle_chat_rich_with_hooks("calculate sum 4 and 5", |_, _, _| {}, |_| {}).await {
            LocalTurnRichOutcome::Reply(r) => {
                assert!(r.chat_text.contains("quick_sum"));
                assert!(!r.chat_text.contains("(fast="));
                assert!(!r.chat_text.contains("import json"));
                assert!(!r.spoken_text.contains("C:\\"));
            }
            _ => panic!("expected rich reply"),
        }
        assert!(agent.take_forge_updated());
        assert_eq!(agent.recent_archive_entries(5).len(), 1);

        // Turn 2: reuses saved quick_sum directly.
        match agent.handle_chat_rich_with_hooks("calculate sum 10 and 15", |_, _, _| {}, |_| {}).await {
            LocalTurnRichOutcome::Reply(r) => assert!(r.chat_text.contains("25")),
            _ => panic!("expected reused tool output"),
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
}
