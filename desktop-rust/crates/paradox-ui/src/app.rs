//! Full-Rust `eframe`/`egui` desktop companion UI for PARADOX.

use std::collections::{HashMap, VecDeque};
use std::path::PathBuf;
use std::time::{Duration, Instant};

use egui::{Align, Color32, CornerRadius, Frame, Key, Layout, Margin, RichText, ScrollArea, Stroke};
use paradox_node::agent::{
    default_model_vault_path, validate_model_url, BloodToolchain, CommandPolicyMode,
    LocalTtsStatus, ModelEndpointConfig, ModelVaultConfig, ProviderKind, TinyAsrPack,
    TinyAsrStatus, ToolManifest,
};
use paradox_node::{
    default_vault_path, ApprovalRequest, NodeEvent, NodeProfile, PairedDevice, ServerKeyInfo,
    TotpSetupResponse,
};
use zeroize::Zeroize;

use crate::overlay::CursorOverlayHandle;
use crate::theme::{
    self, SpringValue, ACCENT_AMBER, ACCENT_CYAN, ACCENT_EMERALD, ACCENT_RED, BG_AMBER_TINT,
    BG_CYAN_TINT, BG_ELEVATED, BG_EMERALD_TINT, BG_OBSIDIAN, BG_RED_TINT, BG_SURFACE,
    BORDER_SLATE, SCRIM_DIM, TEXT_MUTED, TEXT_PRIMARY,
};
use crate::worker::{UiCommand, UiEvent, VoiceUiState, WorkerHandle};

const MAX_LOG_ENTRIES: usize = 200;
pub const HARDCODED_API_URL: &str = "https://8787-agrhu4dmxkbw3xlawnatjc4caq.instabox.tech";
const DOUBLE_ESC_WINDOW: Duration = Duration::from_millis(450);
const WINDOW_RESTORE_SAFETY_TIMEOUT: Duration = Duration::from_secs(4);
const PTT_HOLD_THRESHOLD: Duration = Duration::from_millis(350);
const ORB_CIRCLE_SIZE: egui::Vec2 = egui::vec2(92.0, 92.0);
const ORB_CHAT_SIZE: egui::Vec2 = egui::vec2(380.0, 300.0);
const ORB_CHAT_MIN_SIZE: egui::Vec2 = egui::vec2(320.0, 220.0);
const ORB_CHAT_MAX_SIZE: egui::Vec2 = egui::vec2(440.0, 420.0);
const DECK_SIZE: egui::Vec2 = egui::vec2(980.0, 680.0);
const DECK_MIN_SIZE: egui::Vec2 = egui::vec2(720.0, 520.0);
const DEFAULT_VOICE_LANG: &str = "en-IN";

#[allow(dead_code)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AuthTab {
    SignIn,
    Bootstrap,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DeckTab {
    Deck,
    Models,
    Forge,
    Devices,
    Security,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum LogLevel {
    Info,
    Success,
    Warn,
    Error,
}

#[derive(Debug, Clone)]
struct LogEntry {
    level: LogLevel,
    tag: &'static str,
    text: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ConnState {
    Disconnected,
    Connecting,
    Connected,
}

/// Core UI state separated from OS window creation so `--self-test` can verify init headlessly.
pub struct ParadoxAppState {
    // Login / Setup fields
    server_url: String,
    username: String,
    password: String,
    totp_code: String,
    device_name: String,
    vault_passphrase: String,
    vault_path: PathBuf,
    auth_tab: AuthTab,
    server_key: Option<ServerKeyInfo>,
    server_key_url: Option<String>,
    fingerprint_trusted: bool,
    pinned_key_conflict: Option<String>,
    auth_busy: bool,
    auth_error: Option<String>,

    // Active session state
    profile: Option<NodeProfile>,
    conn_state: ConnState,
    session_id: String,
    heartbeat_ms: u64,
    rtt_ms: Option<f64>,
    streaming: bool,
    frames_sent: u64,
    frames_skipped: u64,
    byte_savings_pct: f64,
    last_change_pct: f64,
    target_local: bool,
    prompt_input: String,
    deck_tab: DeckTab,
    logs: VecDeque<LogEntry>,

    // Devices & TOTP management
    devices: Vec<PairedDevice>,
    devices_error: Option<String>,
    totp_setup: Option<TotpSetupResponse>,
    totp_enable_code: String,
    totp_status: Option<String>,

    // Safety / approval modal
    pending_approval: Option<ApprovalRequest>,
    approval_focus_set: bool,
    last_escape_at: Option<Instant>,

    // Local-first native Rust AI engine state
    model_vault_cfg: ModelVaultConfig,
    model_vault_path: PathBuf,
    model_vault_passphrase: String,
    model_vault_unlocked: bool,
    model_vault_status: Option<(bool, String)>,
    model_test_status: HashMap<String, String>,
    policy_mode: CommandPolicyMode,
    remote_plugin_enabled: bool,
    pending_local_cmd: Option<(String, String)>,
    forge_blood: Option<BloodToolchain>,
    forge_tools: Vec<ToolManifest>,
    forge_run_inputs: HashMap<String, String>,
    forge_status: Option<String>,

    // Offline Voice (Bundled Telegram TinyASR STT + Piper Neural TTS · zero API key)
    tinyasr_status: Option<TinyAsrStatus>,
    tts_status: Option<LocalTtsStatus>,
    tinyasr_pack: TinyAsrPack,
    tinyasr_installing: bool,
    tinyasr_message: Option<String>,

    // Fluid spring animation state (critically damped, zero idle CPU)
    nav_indicator_idx: SpringValue,
    approval_anim: SpringValue,
    orb_anim: SpringValue,

    // Phase 2 & 3: Floating Chat Bar, Cursor Overlay, Auto-Hide & Always-On Voice
    orb_mode: bool,
    orb_chat_open: bool,
    chat_busy: bool,
    cursor_overlay_enabled: bool,
    auto_speak: bool,
    always_on_mic: bool,
    prompt_focused: bool,
    capture_exclusion_attempts: u8,
    capture_excluded: bool,
    voice_state: VoiceUiState,
    voice_lang: String,
    audio_status: String,
    last_caption: String,
    overlay_hidden_since: Option<Instant>,
    ptt_key_held: bool,
    ptt_started_on_press: bool,
    ptt_pressed_at: Option<Instant>,
}

impl ParadoxAppState {
    pub fn new_default() -> Self {
        let host_label = std::env::var("COMPUTERNAME")
            .or_else(|_| std::env::var("HOSTNAME"))
            .unwrap_or_else(|_| format!("{}-pc", std::env::consts::OS));
        Self {
            server_url: std::env::var("PARADOX_SERVER_URL")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| HARDCODED_API_URL.to_string()),
            username: "owner".to_string(),
            password: String::new(),
            totp_code: String::new(),
            device_name: host_label,
            vault_passphrase: String::new(),
            vault_path: default_vault_path(),
            auth_tab: AuthTab::SignIn,
            server_key: None,
            server_key_url: None,
            fingerprint_trusted: false,
            pinned_key_conflict: None,
            auth_busy: false,
            auth_error: None,

            profile: None,
            conn_state: ConnState::Disconnected,
            session_id: String::new(),
            heartbeat_ms: 15_000,
            rtt_ms: None,
            streaming: true,
            frames_sent: 0,
            frames_skipped: 0,
            byte_savings_pct: 0.0,
            last_change_pct: 0.0,
            target_local: true,
            prompt_input: String::new(),
            deck_tab: DeckTab::Deck,
            logs: VecDeque::new(),

            devices: Vec::new(),
            devices_error: None,
            totp_setup: None,
            totp_enable_code: String::new(),
            totp_status: None,

            pending_approval: None,
            approval_focus_set: false,
            last_escape_at: None,

            model_vault_cfg: ModelVaultConfig::default(),
            model_vault_path: default_model_vault_path(),
            model_vault_passphrase: String::new(),
            model_vault_unlocked: false,
            model_vault_status: None,
            model_test_status: HashMap::new(),
            policy_mode: CommandPolicyMode::AutonomousSafe,
            remote_plugin_enabled: false,
            pending_local_cmd: None,
            forge_blood: None,
            forge_tools: Vec::new(),
            forge_run_inputs: HashMap::new(),
            forge_status: None,

            tinyasr_status: None,
            tts_status: None,
            tinyasr_pack: TinyAsrPack::Auto,
            tinyasr_installing: false,
            tinyasr_message: None,

            nav_indicator_idx: SpringValue::ui_default(0.0),
            approval_anim: SpringValue::new(0.0, 1.0, 0.24),
            orb_anim: SpringValue::new(0.0, 1.0, 0.26),

            orb_mode: false,
            orb_chat_open: false,
            chat_busy: false,
            cursor_overlay_enabled: true,
            auto_speak: true,
            always_on_mic: false,
            prompt_focused: false,
            capture_exclusion_attempts: 0,
            capture_excluded: false,
            voice_state: VoiceUiState::Idle,
            voice_lang: DEFAULT_VOICE_LANG.to_string(),
            audio_status: "Ready".to_string(),
            last_caption: "Ready — type or press Ctrl+Space".to_string(),
            overlay_hidden_since: None,
            ptt_key_held: false,
            ptt_started_on_press: false,
            ptt_pressed_at: None,
        }
    }

    fn push_log(&mut self, level: LogLevel, tag: &'static str, text: String) {
        if self.logs.len() >= MAX_LOG_ENTRIES {
            self.logs.pop_front();
        }
        self.logs.push_back(LogEntry { level, tag, text });
    }

    fn clear_sensitive_inputs(&mut self) {
        self.password.zeroize();
        self.totp_code.zeroize();
        self.vault_passphrase.zeroize();
        self.totp_enable_code.zeroize();
        self.model_vault_passphrase.zeroize();
    }

    /// Toggle the optional Remote Cloud VM plugin without mutating local models or policy.
    pub fn set_remote_plugin_enabled_local(&mut self, enabled: bool) {
        self.remote_plugin_enabled = enabled;
    }

    /// Validate configured model endpoint URLs and required keys before saving encrypted vault.
    pub fn validate_models_before_save(&self) -> Result<(), String> {
        self.model_vault_cfg.validate().map_err(|e| e.to_string())
    }
}

impl Drop for ParadoxAppState {
    fn drop(&mut self) {
        self.clear_sensitive_inputs();
    }
}

/// Top-level `eframe::App` wrapping [`ParadoxAppState`], [`CursorOverlayHandle`], and [`WorkerHandle`].
pub struct ParadoxApp {
    state: ParadoxAppState,
    overlay: CursorOverlayHandle,
    worker: WorkerHandle,
    last_frame_at: Option<Instant>,
}

impl ParadoxApp {
    pub fn new(cc: &eframe::CreationContext<'_>) -> Self {
        theme::apply_theme(&cc.egui_ctx);
        let overlay = CursorOverlayHandle::new();
        let worker = WorkerHandle::spawn(cc.egui_ctx.clone(), overlay.clone());
        worker.send(UiCommand::ForgeListTools);
        worker.send(UiCommand::CheckTinyAsr);
        Self {
            state: ParadoxAppState::new_default(),
            overlay,
            worker,
            last_frame_at: None,
        }
    }

    fn position_bottom_right(&self, ctx: &egui::Context, size: egui::Vec2) {
        let mon = ctx
            .input(|i| i.viewport().monitor_size)
            .unwrap_or(egui::vec2(1920.0, 1080.0));
        let x = (mon.x - size.x - 20.0).max(16.0);
        let y = (mon.y - size.y - 68.0).max(16.0);
        ctx.send_viewport_cmd(egui::ViewportCommand::OuterPosition(egui::pos2(x, y)));
    }

    fn set_orb_chat_open(&mut self, ctx: &egui::Context, open: bool) {
        self.state.orb_chat_open = open;
        if !self.state.orb_mode {
            return;
        }
        if open {
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(ORB_CHAT_MIN_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::MaxInnerSize(ORB_CHAT_MAX_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(ORB_CHAT_SIZE));
            self.position_bottom_right(ctx, ORB_CHAT_SIZE);
        } else {
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(ORB_CIRCLE_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::MaxInnerSize(ORB_CIRCLE_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(ORB_CIRCLE_SIZE));
            self.position_bottom_right(ctx, ORB_CIRCLE_SIZE);
        }
    }

    fn set_orb_mode(&mut self, ctx: &egui::Context, enabled: bool) {
        self.state.orb_mode = enabled;
        // Re-apply WDA_EXCLUDEFROMCAPTURE after resizing/switching between Deck and Orb.
        self.state.capture_excluded = false;
        self.state.capture_exclusion_attempts = 0;
        if enabled {
            self.state.orb_chat_open = false;
            ctx.send_viewport_cmd(egui::ViewportCommand::Decorations(false));
            ctx.send_viewport_cmd(egui::ViewportCommand::WindowLevel(
                egui::WindowLevel::AlwaysOnTop,
            ));
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(ORB_CIRCLE_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::MaxInnerSize(ORB_CIRCLE_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(ORB_CIRCLE_SIZE));
            self.position_bottom_right(ctx, ORB_CIRCLE_SIZE);
        } else {
            ctx.send_viewport_cmd(egui::ViewportCommand::Decorations(true));
            ctx.send_viewport_cmd(egui::ViewportCommand::WindowLevel(
                egui::WindowLevel::Normal,
            ));
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(DECK_MIN_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::MaxInnerSize(egui::vec2(
                4096.0, 4096.0,
            )));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(DECK_SIZE));
        }
    }

    fn toggle_cursor_overlay(&mut self) {
        self.state.cursor_overlay_enabled = !self.state.cursor_overlay_enabled;
        self.overlay.set_enabled(self.state.cursor_overlay_enabled);
        let label = if self.state.cursor_overlay_enabled {
            "Cursor overlay enabled"
        } else {
            "Cursor overlay disabled"
        };
        self.state.push_log(LogLevel::Info, "OVERLAY", label.into());
    }

    fn toggle_auto_speak(&mut self) {
        self.state.auto_speak = !self.state.auto_speak;
        self.worker
            .send(UiCommand::SetAutoSpeak(self.state.auto_speak));
    }

    fn toggle_always_on_mic(&mut self) {
        self.state.always_on_mic = !self.state.always_on_mic;
        self.worker
            .send(UiCommand::SetAlwaysOnMic(self.state.always_on_mic));
    }

    fn toggle_voice_record(&mut self) {
        if self.state.voice_state == VoiceUiState::Recording {
            self.worker.send(UiCommand::StopVoiceRecordAndSend);
        } else {
            self.worker.send(UiCommand::StartVoiceRecord {
                lang: self.state.voice_lang.clone(),
            });
        }
    }

    fn handle_ptt_shortcut(&mut self, ctx: &egui::Context) {
        let ready = self.state.model_vault_unlocked
            || self.state.profile.is_some()
            || self
                .state
                .tinyasr_status
                .as_ref()
                .map(|s| s.installed)
                .unwrap_or(false)
            || cfg!(windows);
        if !ready || self.state.pending_approval.is_some() || self.state.pending_local_cmd.is_some() {
            self.state.ptt_key_held = false;
            self.state.ptt_started_on_press = false;
            self.state.ptt_pressed_at = None;
            return;
        }
        let ctrl_space_down = ctx.input(|i| i.modifiers.ctrl && i.key_down(Key::Space));
        if ctrl_space_down && !self.state.ptt_key_held {
            self.state.ptt_key_held = true;
            if self.state.voice_state == VoiceUiState::Recording {
                self.state.ptt_started_on_press = false;
                self.state.ptt_pressed_at = None;
                self.worker.send(UiCommand::StopVoiceRecordAndSend);
            } else {
                self.state.ptt_started_on_press = true;
                self.state.ptt_pressed_at = Some(Instant::now());
                self.worker.send(UiCommand::StartVoiceRecord {
                    lang: self.state.voice_lang.clone(),
                });
            }
        } else if !ctrl_space_down && self.state.ptt_key_held {
            self.state.ptt_key_held = false;
            let held_long = self
                .state
                .ptt_pressed_at
                .map(|t| t.elapsed() >= PTT_HOLD_THRESHOLD)
                .unwrap_or(false);
            let should_stop = self.state.ptt_started_on_press && held_long;
            self.state.ptt_started_on_press = false;
            self.state.ptt_pressed_at = None;
            if should_stop && self.state.voice_state == VoiceUiState::Recording {
                self.worker.send(UiCommand::StopVoiceRecordAndSend);
            }
        }
    }

    fn enforce_visibility_safety_timer(&mut self, ctx: &egui::Context) {
        if let Some(since) = self.state.overlay_hidden_since {
            if since.elapsed() >= WINDOW_RESTORE_SAFETY_TIMEOUT {
                self.state.overlay_hidden_since = None;
                ctx.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
                self.state.push_log(
                    LogLevel::Warn,
                    "WIN",
                    "Auto-restored window after 4s safety timeout".into(),
                );
            } else {
                ctx.request_repaint_after(Duration::from_millis(250));
            }
        }
    }

    fn drain_events(&mut self, ctx: &egui::Context) {
        while let Ok(ev) = self.worker.ev_rx.try_recv() {
            match ev {
                UiEvent::ServerKeyFetched(res) => {
                    self.state.auth_busy = false;
                    match res {
                        Ok(info) => {
                            if !info.bootstrapped {
                                self.state.auth_tab = AuthTab::Bootstrap;
                            } else {
                                self.state.auth_tab = AuthTab::SignIn;
                            }
                            self.state.pinned_key_conflict = None;
                            let current_url = self.state.server_url.trim().trim_end_matches('/').to_string();
                            // Detect mismatch if the server key changed unexpectedly for the same URL.
                            if let (Some(prev), Some(prev_url)) =
                                (&self.state.server_key, &self.state.server_key_url)
                            {
                                if prev_url == &current_url
                                    && !prev.fingerprint.eq_ignore_ascii_case(&info.fingerprint)
                                {
                                    self.state.pinned_key_conflict = Some(format!(
                                        "Server key changed! Previous {} != new {}",
                                        short_fp(&prev.fingerprint),
                                        short_fp(&info.fingerprint)
                                    ));
                                    self.state.fingerprint_trusted = false;
                                }
                            }
                            self.state.auth_error = None;
                            self.state.server_key_url = Some(current_url);
                            self.state.server_key = Some(info);
                        }
                        Err(e) => {
                            self.state.auth_error = Some(e);
                        }
                    }
                }
                UiEvent::AuthSuccess { profile } => {
                    self.state.auth_busy = false;
                    self.state.auth_error = None;
                    self.state.clear_sensitive_inputs();
                    self.state.push_log(
                        LogLevel::Success,
                        "AUTH",
                        format!("Paired device '{}' ({})", profile.device_name, profile.device_id),
                    );
                    self.state.profile = Some(profile);
                    self.state.conn_state = ConnState::Connecting;
                }
                UiEvent::AuthError(e) => {
                    self.state.auth_busy = false;
                    if e.to_ascii_lowercase().contains("mismatch")
                        || e.to_ascii_lowercase().contains("key changed")
                    {
                        self.state.pinned_key_conflict = Some(e.clone());
                    }
                    self.state.auth_error = Some(e);
                }
                UiEvent::Node(node_ev) => match node_ev {
                    NodeEvent::Connecting => {
                        self.state.conn_state = ConnState::Connecting;
                        self.state
                            .push_log(LogLevel::Info, "NET", "Opening E2EE pnp/1 session...".into());
                    }
                    NodeEvent::Connected {
                        session_id,
                        server_fingerprint,
                        heartbeat_ms,
                    } => {
                        self.state.conn_state = ConnState::Connected;
                        self.state.session_id = session_id.clone();
                        self.state.heartbeat_ms = heartbeat_ms;
                        self.state.push_log(
                            LogLevel::Success,
                            "E2EE",
                            format!(
                                "Connected session {} (fp {}...)",
                                &session_id[..session_id.len().min(8)],
                                short_fp(&server_fingerprint)
                            ),
                        );
                    }
                    NodeEvent::FrameSent {
                        skipped,
                        bytes,
                        byte_savings_rate,
                        change_ratio,
                    } => {
                        if skipped {
                            self.state.frames_skipped += 1;
                        } else {
                            self.state.frames_sent += 1;
                        }
                        self.state.byte_savings_pct = byte_savings_rate * 100.0;
                        self.state.last_change_pct = change_ratio * 100.0;
                        // Only log every 20th sent frame to avoid a self-repaint feedback loop inside the Activity Log.
                        if !skipped && (self.state.frames_sent == 1 || self.state.frames_sent % 20 == 0) {
                            self.state.push_log(
                                LogLevel::Info,
                                "DELTA",
                                format!(
                                    "Sent frame #{} ({} B, saved {:.1}%, Δ {:.2}%)",
                                    self.state.frames_sent,
                                    bytes,
                                    self.state.byte_savings_pct,
                                    self.state.last_change_pct
                                ),
                            );
                        }
                    }
                    NodeEvent::RpcHandled {
                        req_id,
                        action,
                        ok,
                        latency_ms,
                        denied,
                    } => {
                        let (lvl, status) = if denied {
                            (LogLevel::Warn, "DENIED")
                        } else if ok {
                            (LogLevel::Success, "OK")
                        } else {
                            (LogLevel::Error, "ERR")
                        };
                        self.state.push_log(
                            lvl,
                            "RPC",
                            format!(
                                "{action} [{status}] {:.1} ms ({})",
                                latency_ms,
                                &req_id[..req_id.len().min(8)]
                            ),
                        );
                    }
                    NodeEvent::BargeIn { reason } => {
                        self.state.voice_state = VoiceUiState::Idle;
                        self.state.last_caption = format!("Stopped: {reason}");
                        self.state.push_log(
                            LogLevel::Warn,
                            "STOP",
                            format!("Barge-in triggered: {reason}"),
                        );
                    }
                    NodeEvent::OverlayCursor { .. }
                    | NodeEvent::OverlayTrail { .. }
                    | NodeEvent::VoiceTranscript { .. }
                    | NodeEvent::ChatReply { .. }
                    | NodeEvent::AgentProgress { .. }
                    | NodeEvent::AudioReceived { .. } => {}
                    NodeEvent::WindowVisibility { visible, reason } => {
                        let msg = if visible {
                            format!("Window restored ({reason})")
                        } else {
                            format!("Window hidden for capture ({reason})")
                        };
                        self.state.push_log(LogLevel::Info, "WIN", msg);
                    }
                    NodeEvent::LatencyMs(ms) => {
                        self.state.rtt_ms = Some(ms);
                    }
                    NodeEvent::Disconnected { reason } => {
                        self.state.conn_state = ConnState::Disconnected;
                        self.state
                            .push_log(LogLevel::Warn, "NET", format!("Disconnected: {reason}"));
                    }
                    NodeEvent::Error(e) => {
                        self.state.push_log(LogLevel::Error, "ERR", e);
                    }
                },
                UiEvent::ApprovalNeeded(req) => {
                    self.state.pending_approval = Some(req);
                    self.state.approval_focus_set = false;
                }
                UiEvent::ApprovalCleared { req_id } => {
                    if self
                        .state
                        .pending_approval
                        .as_ref()
                        .map(|r| r.req_id == req_id)
                        .unwrap_or(false)
                    {
                        self.state.pending_approval = None;
                        self.state.approval_focus_set = false;
                    }
                }
                UiEvent::TargetUpdated(res) => match res {
                    Ok(t) => {
                        self.state.target_local = t != "cloud";
                        self.state
                            .push_log(LogLevel::Info, "TARGET", format!("Active target: {t}"));
                    }
                    Err(e) => self
                        .state
                        .push_log(LogLevel::Error, "TARGET", format!("Switch failed: {e}")),
                },
                UiEvent::ChatReplyResult(res) => {
                    self.state.chat_busy = false;
                    match res {
                        Ok(reply) => {
                            self.state.last_caption = reply.clone();
                            self.state.push_log(LogLevel::Success, "CHAT", reply);
                        }
                        Err(e) => {
                            self.state.last_caption = format!("Error: {e}");
                            self.state.push_log(LogLevel::Error, "CHAT", e);
                        }
                    }
                }
                UiEvent::VoiceState(st) => {
                    self.state.voice_state = st;
                }
                UiEvent::VoiceTranscript {
                    text,
                    language,
                    stopped,
                } => {
                    if !text.trim().is_empty() {
                        self.state.last_caption = text.clone();
                        let display = if language.trim().is_empty() {
                            text
                        } else {
                            format!("{text} ({language})")
                        };
                        self.state.push_log(
                            if stopped { LogLevel::Warn } else { LogLevel::Info },
                            "VOICE YOU",
                            display,
                        );
                    }
                    if stopped {
                        self.state.push_log(
                            LogLevel::Warn,
                            "STOP",
                            "Voice stop phrase detected".into(),
                        );
                    }
                }
                UiEvent::ChatReply { text, language } => {
                    if !text.trim().is_empty() {
                        self.state.last_caption = text.clone();
                        let display = if language.trim().is_empty() {
                            text
                        } else {
                            format!("{text} ({language})")
                        };
                        self.state.push_log(LogLevel::Success, "CHAT", display);
                    }
                }
                UiEvent::AgentProgress {
                    text,
                    step: _,
                    max_steps: _,
                } => {
                    if !text.trim().is_empty() {
                        self.state.last_caption = text.clone();
                        self.state.push_log(LogLevel::Info, "STEP", text);
                    }
                    // Keep the companion visible as the animated bottom-right circle (never blocking
                    // top-left toolbars or center canvas, and never hidden completely).
                    if !self.state.orb_mode {
                        self.set_orb_mode(ctx, true);
                    } else if self.state.orb_chat_open {
                        self.set_orb_chat_open(ctx, false);
                    }
                }
                UiEvent::AudioStatus(msg) => {
                    if msg != "Ready" && msg != "Listening (hands-free)..." {
                        self.state.last_caption = msg.clone();
                    }
                    self.state.audio_status = msg;
                }
                UiEvent::AlwaysOnMicChanged(enabled) => {
                    self.state.always_on_mic = enabled;
                }
                UiEvent::OverlayHidden(hidden) => {
                    if hidden {
                        self.state.overlay_hidden_since = Some(Instant::now());
                        ctx.request_repaint_after(Duration::from_millis(250));
                    } else {
                        self.state.overlay_hidden_since = None;
                    }
                }
                UiEvent::DevicesLoaded(res) => match res {
                    Ok(list) => {
                        self.state.devices = list;
                        self.state.devices_error = None;
                    }
                    Err(e) => {
                        self.state.devices_error = Some(e);
                    }
                },
                UiEvent::DeviceRevoked(res) => match res {
                    Ok(dev_id) => {
                        self.state
                            .push_log(LogLevel::Warn, "DEV", format!("Revoked device {dev_id}"));
                        self.worker.send(UiCommand::RefreshDevices);
                    }
                    Err(e) => {
                        self.state.devices_error = Some(e);
                    }
                },
                UiEvent::TotpSetup(res) => match res {
                    Ok(setup) => {
                        self.state.totp_status = Some("Scan URI or enter secret, then verify 6-digit code.".into());
                        self.state.totp_setup = Some(setup);
                    }
                    Err(e) => {
                        self.state.totp_status = Some(format!("TOTP setup failed: {e}"));
                    }
                },
                UiEvent::TotpEnabled(res) => match res {
                    Ok(true) => {
                        self.state.totp_status = Some("TOTP 2FA enabled.".into());
                        self.state.totp_setup = None;
                        self.state.totp_enable_code.zeroize();
                    }
                    Ok(false) => {
                        self.state.totp_status = Some("TOTP not enabled.".into());
                    }
                    Err(e) => {
                        self.state.totp_status = Some(format!("TOTP verification failed: {e}"));
                    }
                },
                UiEvent::ModelVaultLoaded(cfg) => {
                    self.state.policy_mode = cfg.policy_mode;
                    self.state.remote_plugin_enabled = cfg.remote_plugin_enabled;
                    self.state.model_vault_cfg = cfg;
                    self.state.model_vault_unlocked = true;
                    self.state.model_vault_status = Some((
                        false,
                        "Local model vault unlocked — Two-Brain native engine active.".into(),
                    ));
                    self.state
                        .push_log(LogLevel::Success, "MODELS", "Encrypted model vault loaded.".into());
                }
                UiEvent::ModelVaultSaved => {
                    self.state.model_vault_status =
                        Some((false, "Saved encrypted vault (Argon2id + ChaCha20-Poly1305).".into()));
                    self.state.model_vault_passphrase.zeroize();
                }
                UiEvent::ModelVaultError(err) => {
                    self.state.model_vault_status = Some((true, err.clone()));
                    self.state.push_log(LogLevel::Error, "MODELS", err);
                }
                UiEvent::ModelTestResult { id, result } => match result {
                    Ok(ms) => {
                        self.state
                            .model_test_status
                            .insert(id, format!("OK · {ms} ms"));
                    }
                    Err(err) => {
                        self.state
                            .model_test_status
                            .insert(id, format!("ERR · {err}"));
                    }
                },
                UiEvent::RemotePluginStateChanged(enabled) => {
                    self.state.remote_plugin_enabled = enabled;
                    if !enabled {
                        self.state.conn_state = ConnState::Disconnected;
                    }
                    self.state.push_log(
                        LogLevel::Info,
                        "REMOTE",
                        if enabled {
                            "Optional Remote Cloud VM plugin enabled.".into()
                        } else {
                            "Remote Cloud VM plugin disabled (running local-first).".into()
                        },
                    );
                }
                UiEvent::LocalCommandApproval { command, reason } => {
                    self.state.pending_local_cmd = Some((command, reason));
                }
                UiEvent::ForgeToolsLoaded { blood, tools } => {
                    self.state.forge_blood = blood;
                    self.state.forge_tools = tools;
                }
                UiEvent::ForgeToolOutput { name, result } => match result {
                    Ok(out) => {
                        let msg = format!("{name} OK:\n{out}");
                        self.state.forge_status = Some(msg.clone());
                        self.state.push_log(LogLevel::Success, "FORGE", format!("{name} executed OK"));
                    }
                    Err(err) => {
                        let msg = format!("{name} error: {err}");
                        self.state.forge_status = Some(msg.clone());
                        self.state.push_log(LogLevel::Error, "FORGE", msg);
                    }
                },
                UiEvent::TinyAsrStatusChanged(st) => {
                    self.state.tinyasr_status = Some(st);
                }
                UiEvent::LocalTtsStatusChanged(st) => {
                    self.state.tts_status = Some(st);
                }
                UiEvent::TinyAsrInstallResult(res) => {
                    self.state.tinyasr_installing = false;
                    match res {
                        Ok(st) => {
                            let msg = format!("TinyASR ready ({})", st.runtime);
                            self.state.tinyasr_status = Some(st);
                            self.state.tinyasr_message = Some(msg.clone());
                            self.state.push_log(LogLevel::Success, "VOICE", msg);
                        }
                        Err(err) => {
                            self.state.tinyasr_message = Some(format!("Install failed: {err}"));
                            self.state.push_log(LogLevel::Error, "VOICE", format!("TinyASR install failed: {err}"));
                        }
                    }
                }
                UiEvent::LoggedOut => {
                    if self.state.orb_mode {
                        self.set_orb_mode(ctx, false);
                    }
                    self.overlay.hide();
                    self.state.profile = None;
                    self.state.conn_state = ConnState::Disconnected;
                    self.state.pending_approval = None;
                    self.state.devices.clear();
                    self.state.totp_setup = None;
                    self.state.streaming = false;
                    self.state.rtt_ms = None;
                    self.state.voice_state = VoiceUiState::Idle;
                    self.state.audio_status = "Ready".to_string();
                    self.state.last_caption = "Signed out".to_string();
                    self.state.overlay_hidden_since = None;
                    self.state.clear_sensitive_inputs();
                }
                UiEvent::Info(msg) => {
                    self.state.push_log(LogLevel::Info, "INFO", msg);
                }
            }
        }
    }

    fn handle_escape_keys(&mut self, ctx: &egui::Context) {
        let esc_pressed = ctx.input(|i| i.key_pressed(Key::Escape));
        if !esc_pressed {
            return;
        }
        // Single Escape denies an active approval modal immediately.
        if let Some((cmd, _)) = self.state.pending_local_cmd.take() {
            self.state
                .push_log(LogLevel::Warn, "POLICY", format!("Denied command via Esc: {cmd}"));
            return;
        }
        if let Some(req) = self.state.pending_approval.take() {
            self.state.approval_focus_set = false;
            self.worker.send(UiCommand::ApprovalDecision {
                req_id: req.req_id,
                approved: false,
            });
            self.state
                .push_log(LogLevel::Warn, "APPROVAL", format!("Denied '{}' via Esc", req.action));
            return;
        }
        // Double-Escape triggers global barge-in STOP in Local-First or Remote mode;
        // a single Escape while recording cancels the active voice clip immediately.
        if self.state.model_vault_unlocked || self.state.profile.is_some() || self.state.chat_busy {
            if self.state.voice_state == VoiceUiState::Recording {
                self.worker.send(UiCommand::CancelVoiceRecord);
            }
            let now = Instant::now();
            if let Some(prev) = self.state.last_escape_at {
                if now.duration_since(prev) <= DOUBLE_ESC_WINDOW {
                    self.state.last_escape_at = None;
                    self.state.chat_busy = false;
                    self.worker.send(UiCommand::SendBargeIn {
                        reason: "double_escape".into(),
                    });
                    return;
                }
            }
            self.state.last_escape_at = Some(now);
        }
    }

    #[allow(dead_code)]
    fn render_login(&mut self, ctx: &egui::Context) {
        egui::CentralPanel::default()
            .frame(Frame::central_panel(&ctx.style()).fill(BG_OBSIDIAN))
            .show(ctx, |ui| {
                ScrollArea::vertical().show(ui, |ui| {
                    ui.add_space(56.0);
                    ui.vertical_centered(|ui| {
                        ui.label(
                            RichText::new("Paradox")
                                .size(32.0)
                                .strong()
                                .color(TEXT_PRIMARY),
                        );
                        ui.add_space(2.0);
                        ui.label(
                            RichText::new("Encrypted desktop companion · pnp/1")
                                .size(13.0)
                                .color(TEXT_MUTED),
                        );
                    });
                    ui.add_space(24.0);

                    let card_width = 400.0_f32.min((ui.available_width() - 48.0).max(260.0));
                    ui.vertical_centered(|ui| {
                        Frame::group(ui.style())
                            .fill(BG_SURFACE)
                            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                            .corner_radius(CornerRadius::same(14))
                            .inner_margin(Margin::same(22))
                            .show(ui, |ui| {
                                ui.set_width(card_width);
                                ui.set_max_width(card_width);

                                ui.label(RichText::new("Username").strong().size(13.0));
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.state.username)
                                        .desired_width(f32::INFINITY)
                                        .hint_text("Username"),
                                );

                                ui.add_space(10.0);
                                ui.label(RichText::new("Password").strong().size(13.0));
                                let pass_resp = ui.add(
                                    egui::TextEdit::singleline(&mut self.state.password)
                                        .password(true)
                                        .desired_width(f32::INFINITY)
                                        .hint_text("Password"),
                                );

                                if let Some(err) = &self.state.auth_error {
                                    ui.add_space(8.0);
                                    banner(ui, BG_RED_TINT, ACCENT_RED, err);
                                }

                                ui.add_space(14.0);
                                let can_submit = !self.state.auth_busy
                                    && !self.state.username.trim().is_empty()
                                    && !self.state.password.is_empty();

                                let enter_submit = can_submit
                                    && pass_resp.lost_focus()
                                    && ui.input(|i| i.key_pressed(Key::Enter));

                                let btn_label = if self.state.auth_busy {
                                    "Signing in…"
                                } else {
                                    "Sign in"
                                };
                                let primary = egui::Button::new(
                                    RichText::new(btn_label).strong().color(if can_submit {
                                        Color32::WHITE
                                    } else {
                                        TEXT_MUTED
                                    }),
                                )
                                .corner_radius(CornerRadius::same(8))
                                .min_size(egui::vec2(ui.available_width(), 36.0))
                                .fill(if can_submit { ACCENT_CYAN } else { BG_ELEVATED });

                                if ui.add_enabled(can_submit, primary).clicked() || enter_submit {
                                    self.state.auth_busy = true;
                                    self.state.auth_error = None;
                                    self.worker.send(UiCommand::Authenticate {
                                        url: self.state.server_url.trim().to_string(),
                                        username: self.state.username.trim().to_string(),
                                        password: self.state.password.clone(),
                                        totp_code: String::new(),
                                        vault_passphrase: self.state.password.clone(),
                                        vault_path: self.state.vault_path.clone(),
                                        bootstrap: false,
                                        pinned_pub_b64: String::new(),
                                        expected_fingerprint: String::new(),
                                        device_name: self.state.device_name.trim().to_string(),
                                    });
                                }
                            });
                    });
                });
            });
    }

    fn render_control_deck(&mut self, ctx: &egui::Context) {
        // Top HUD bar
        egui::TopBottomPanel::top("hud_top")
            .frame(
                Frame::new()
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .inner_margin(Margin::symmetric(14, 10)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    // Status pill: Local-First by default, or Remote Cloud VM pnp/1 status when enabled.
                    let (badge_bg, badge_fg, badge_text) = if !self.state.remote_plugin_enabled {
                        if self.state.model_vault_unlocked {
                            (BG_EMERALD_TINT, ACCENT_EMERALD, "Local-First · Ready")
                        } else {
                            (BG_CYAN_TINT, ACCENT_CYAN, "Local-First · Setup Models")
                        }
                    } else {
                        match self.state.conn_state {
                            ConnState::Connected => (BG_EMERALD_TINT, ACCENT_EMERALD, "Remote · pnp/1"),
                            ConnState::Connecting => (BG_AMBER_TINT, ACCENT_AMBER, "Remote · Connecting…"),
                            ConnState::Disconnected => (BG_RED_TINT, ACCENT_RED, "Remote · Disconnected"),
                        }
                    };
                    pill(ui, badge_bg, badge_fg, badge_text);
                    pill(
                        ui,
                        BG_ELEVATED,
                        TEXT_MUTED,
                        self.state.policy_mode.label(),
                    );

                    if let Some(rtt) = self.state.rtt_ms {
                        ui.label(
                            RichText::new(format!("{rtt:.0} ms"))
                                .monospace()
                                .small()
                                .color(TEXT_MUTED),
                        );
                    }
                    ui.label(
                        RichText::new(format!("{:.1}% saved", self.state.byte_savings_pct))
                            .monospace()
                            .small()
                            .color(TEXT_MUTED),
                    );

                    ui.separator();

                    // Laptop-only target indicator (Cloud VM handles AI/planning; all desktop actions run on This PC).
                    let target_label = if self.state.target_local {
                        "This PC"
                    } else {
                        "Waiting for PC…"
                    };
                    ui.label(RichText::new(target_label).small().strong().color(TEXT_PRIMARY));

                    // Right-aligned Stop & Float bar toggle
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        let stop_btn = egui::Button::new(
                            RichText::new("Stop").strong().color(ACCENT_RED),
                        )
                        .fill(BG_RED_TINT)
                        .stroke(Stroke::new(1.0_f32, ACCENT_RED.gamma_multiply(0.55)));
                        if ui.add(stop_btn).on_hover_text("Interrupt immediately (Esc×2)").clicked() {
                            self.state.chat_busy = false;
                            self.worker.send(UiCommand::SendBargeIn {
                                reason: "ui_stop_button".into(),
                            });
                        }
                        if ui.button("Float bar").clicked() {
                            self.set_orb_mode(ctx, true);
                        }
                    });
                });
            });

        // Side navigation rail with exact-stride spring active indicator
        egui::SidePanel::left("nav_rail")
            .resizable(false)
            .exact_width(156.0)
            .frame(
                Frame::new()
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .inner_margin(Margin::same(12)),
            )
            .show(ctx, |ui| {
                ui.label(RichText::new("Paradox").strong().size(17.0).color(TEXT_PRIMARY));
                if let Some(p) = &self.state.profile {
                    ui.label(RichText::new(&p.device_name).small().color(TEXT_MUTED));
                }
                ui.add_space(14.0);

                let tab_items = [
                    (DeckTab::Deck, "Deck"),
                    (DeckTab::Models, "Models"),
                    (DeckTab::Forge, "Forge"),
                    (DeckTab::Devices, "Devices"),
                    (DeckTab::Security, "Security"),
                ];
                let row_h = 34.0_f32;
                let row_gap = 4.0_f32;
                ui.scope(|ui| {
                    // Use exact row spacing so the sliding pill aligns pixel-for-pixel with every tab.
                    ui.spacing_mut().item_spacing.y = row_gap;
                    let first_rect = ui.cursor();
                    let indicator_y = nav_pill_y(
                        first_rect.top(),
                        self.state.nav_indicator_idx.value(),
                        row_h,
                        row_gap,
                    );
                    let pill_rect = egui::Rect::from_min_size(
                        egui::pos2(first_rect.left(), indicator_y),
                        egui::vec2(ui.available_width(), row_h),
                    );
                    ui.painter().rect_filled(pill_rect, CornerRadius::same(8), BG_CYAN_TINT);
                    ui.painter().rect_stroke(
                        pill_rect,
                        CornerRadius::same(8),
                        Stroke::new(1.0_f32, ACCENT_CYAN.gamma_multiply(0.45)),
                        egui::StrokeKind::Inside,
                    );

                    for (tab, label) in tab_items {
                        let selected = self.state.deck_tab == tab;
                        let (rect, resp) = ui.allocate_exact_size(
                            egui::vec2(ui.available_width(), row_h),
                            egui::Sense::click(),
                        );
                        if resp.hovered() && !selected {
                            ui.painter().rect_filled(
                                rect,
                                CornerRadius::same(8),
                                Color32::from_rgba_unmultiplied(0xFF, 0xFF, 0xFF, 10),
                            );
                        }
                        let txt_color = if selected || resp.hovered() {
                            TEXT_PRIMARY
                        } else {
                            TEXT_MUTED
                        };
                        ui.painter().text(
                            egui::pos2(rect.left() + 12.0, rect.center().y),
                            egui::Align2::LEFT_CENTER,
                            label,
                            egui::FontId::proportional(13.5),
                            txt_color,
                        );
                        if resp.clicked() {
                            self.state.deck_tab = tab;
                            if tab == DeckTab::Devices {
                                self.worker.send(UiCommand::RefreshDevices);
                            } else if tab == DeckTab::Forge {
                                self.worker.send(UiCommand::ForgeListTools);
                            }
                        }
                    }
                });
            });

        // Active tab body
        egui::CentralPanel::default()
            .frame(Frame::central_panel(&ctx.style()).fill(BG_OBSIDIAN))
            .show(ctx, |ui| match self.state.deck_tab {
                DeckTab::Deck => self.render_deck_tab(ui),
                DeckTab::Models => self.render_models_tab(ui),
                DeckTab::Forge => self.render_forge_tab(ui),
                DeckTab::Devices => self.render_devices_tab(ui),
                DeckTab::Security => self.render_security_tab(ui),
            });
    }

    fn render_deck_tab(&mut self, ui: &mut egui::Ui) {
        ui.heading("Control deck");
        ui.add_space(6.0);

        // Screen share toggle + telemetry cards
        ui.horizontal(|ui| {
            let stream_label = if self.state.streaming {
                "Stop screen share"
            } else {
                "Share screen"
            };
            let stream_btn = egui::Button::new(
                RichText::new(stream_label)
                    .strong()
                    .color(if self.state.streaming {
                        ACCENT_AMBER
                    } else {
                        Color32::WHITE
                    }),
            )
            .fill(if self.state.streaming {
                BG_AMBER_TINT
            } else {
                ACCENT_EMERALD
            })
            .stroke(Stroke::new(
                1.0_f32,
                if self.state.streaming {
                    ACCENT_AMBER.gamma_multiply(0.55)
                } else {
                    Color32::from_rgba_unmultiplied(255, 255, 255, 34)
                },
            ))
            .corner_radius(CornerRadius::same(8));
            if ui.add(stream_btn).clicked() {
                self.state.streaming = !self.state.streaming;
                self.worker.send(UiCommand::SetStreaming {
                    enabled: self.state.streaming,
                });
            }

            stat_card(ui, "Frames sent", &self.state.frames_sent.to_string(), TEXT_PRIMARY);
            stat_card(
                ui,
                "Skipped",
                &self.state.frames_skipped.to_string(),
                ACCENT_EMERALD,
            );
            stat_card(
                ui,
                "Saved",
                &format!("{:.1}%", self.state.byte_savings_pct),
                ACCENT_CYAN,
            );
            stat_card(
                ui,
                "Last change",
                &format!("{:.2}%", self.state.last_change_pct),
                TEXT_PRIMARY,
            );
        });

        ui.add_space(8.0);
        ui.horizontal(|ui| {
            let ov_btn = egui::Button::new(
                RichText::new("Cursor overlay").small().color(
                    if self.state.cursor_overlay_enabled {
                        ACCENT_CYAN
                    } else {
                        TEXT_MUTED
                    },
                ),
            )
            .fill(if self.state.cursor_overlay_enabled {
                BG_CYAN_TINT
            } else {
                BG_ELEVATED
            })
            .corner_radius(CornerRadius::same(99));
            if ui.add(ov_btn).clicked() {
                self.toggle_cursor_overlay();
            }

            let speak_btn = egui::Button::new(
                RichText::new("Auto-speak").small().color(
                    if self.state.auto_speak {
                        ACCENT_EMERALD
                    } else {
                        TEXT_MUTED
                    },
                ),
            )
            .fill(if self.state.auto_speak {
                BG_EMERALD_TINT
            } else {
                BG_ELEVATED
            })
            .corner_radius(CornerRadius::same(99));
            if ui.add(speak_btn).clicked() {
                self.toggle_auto_speak();
            }

            let mic_auto_btn = egui::Button::new(
                RichText::new("Auto-mic").small().color(
                    if self.state.always_on_mic {
                        ACCENT_EMERALD
                    } else {
                        TEXT_MUTED
                    },
                ),
            )
            .fill(if self.state.always_on_mic {
                BG_EMERALD_TINT
            } else {
                BG_ELEVATED
            })
            .corner_radius(CornerRadius::same(99));
            if ui.add(mic_auto_btn).clicked() {
                self.toggle_always_on_mic();
            }

            let voice_label = if self.state.audio_status != "Ready" {
                format!("Voice · {}", self.state.audio_status)
            } else if self
                .state
                .tinyasr_status
                .as_ref()
                .map(|s| s.bundled)
                .unwrap_or(false)
                && self
                    .state
                    .tts_status
                    .as_ref()
                    .map(|s| s.bundled)
                    .unwrap_or(false)
            {
                "Bundled Voice (TinyASR + Piper) · Mic / Ctrl+Space".to_string()
            } else if self
                .state
                .tinyasr_status
                .as_ref()
                .map(|s| s.installed)
                .unwrap_or(false)
            {
                "TinyASR offline voice · Mic / Ctrl+Space".to_string()
            } else if cfg!(windows) {
                "Offline voice (Windows SAPI) · Mic / Ctrl+Space".to_string()
            } else {
                "Install TinyASR in Models (no API key needed)".to_string()
            };
            ui.label(RichText::new(voice_label).small().color(TEXT_MUTED));
        });

        if !self.state.model_vault_unlocked {
            ui.add_space(8.0);
            Frame::new()
                .fill(BG_CYAN_TINT)
                .stroke(Stroke::new(1.0_f32, ACCENT_CYAN.gamma_multiply(0.45)))
                .corner_radius(CornerRadius::same(10))
                .inner_margin(Margin::symmetric(12, 8))
                .show(ui, |ui| {
                    ui.horizontal(|ui| {
                        let msg = if self.state.model_vault_path.exists() {
                            "Encrypted model vault found — unlock it to activate Local-First AI."
                        } else {
                            "No local model vault yet — configure your API endpoints to activate Local-First AI."
                        };
                        ui.label(RichText::new(msg).small().color(TEXT_PRIMARY));
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if ui.button(if self.state.model_vault_path.exists() { "Unlock Models" } else { "Open Models" }).clicked() {
                                self.state.deck_tab = DeckTab::Models;
                            }
                        });
                    });
                });
        }

        ui.add_space(10.0);

        // Quick prompt / command bar with exact right-to-left button alignment
        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                ui.label(
                    RichText::new("Ask or run a command  ·  Ctrl+Space for voice")
                        .small()
                        .color(TEXT_MUTED),
                );
                ui.add_space(4.0);
                ui.horizontal(|ui| {
                    let row_w = ui.available_width();
                    let spacing = ui.spacing().item_spacing.x;
                    let mic_w = 96.0_f32;
                    let send_w = 64.0_f32;
                    let input_w = (row_w - mic_w - send_w - spacing * 2.0).max(120.0);
                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut self.state.prompt_input)
                            .desired_width(input_w)
                            .hint_text("Message Paradox…"),
                    );
                    let focused = resp.has_focus();
                    if focused != self.state.prompt_focused {
                        self.state.prompt_focused = focused;
                        self.worker.send(UiCommand::SetTypingActive(focused));
                    }
                    let send_btn = egui::Button::new(
                        RichText::new(if self.state.chat_busy { "…" } else { "Send" })
                            .strong()
                            .color(Color32::WHITE),
                    )
                    .fill(ACCENT_CYAN)
                    .corner_radius(CornerRadius::same(8))
                    .min_size(egui::vec2(send_w, 27.0));
                    let send_clicked = ui.add_enabled(!self.state.chat_busy, send_btn).clicked();
                    let mic_btn = voice_mic_button_sized(
                        self.state.voice_state,
                        ui.input(|i| i.time),
                        [mic_w, 27.0],
                    );
                    if ui.add(mic_btn).clicked() {
                        self.toggle_voice_record();
                    }
                    let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    if (enter || send_clicked)
                        && !self.state.chat_busy
                        && !self.state.prompt_input.trim().is_empty()
                    {
                        let msg = std::mem::take(&mut self.state.prompt_input);
                        self.state.chat_busy = true;
                        self.state.last_caption = msg.clone();
                        self.state.push_log(LogLevel::Info, "You", msg.clone());
                        self.worker.send(UiCommand::SendChat { message: msg });
                    }
                });
            });

        ui.add_space(10.0);
        ui.horizontal(|ui| {
            ui.label(RichText::new("Activity").strong());
            if self.state.chat_busy {
                pill(ui, BG_AMBER_TINT, ACCENT_AMBER, "Working…");
            }
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if ui.small_button("Clear").clicked() {
                    self.state.logs.clear();
                }
                if ui.small_button("Logs").on_hover_text("Open persistent JSONL trace logs").clicked() {
                    self.worker.send(UiCommand::OpenLogsFolder);
                }
            });
        });
        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                let panel_w = ui.available_width();
                ScrollArea::vertical()
                    .stick_to_bottom(true)
                    .auto_shrink([false, false])
                    .max_height(ui.available_height())
                    .show(ui, |ui| {
                        ui.set_width((panel_w - 14.0).max(160.0));
                        if self.state.logs.is_empty() {
                            ui.label(RichText::new("No events yet.").color(TEXT_MUTED));
                        }
                        for entry in &self.state.logs {
                            let color = match entry.level {
                                LogLevel::Info => ACCENT_CYAN,
                                LogLevel::Success => ACCENT_EMERALD,
                                LogLevel::Warn => ACCENT_AMBER,
                                LogLevel::Error => ACCENT_RED,
                            };
                            ui.horizontal_wrapped(|ui| {
                                ui.label(
                                    RichText::new(entry.tag)
                                        .small()
                                        .strong()
                                        .color(color),
                                );
                                ui.add(
                                    egui::Label::new(
                                        RichText::new(&entry.text)
                                            .size(12.5)
                                            .color(TEXT_PRIMARY),
                                    )
                                    .wrap(),
                                );
                            });
                            ui.add_space(2.0);
                        }
                    });
            });
    }

    fn render_devices_tab(&mut self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            ui.heading("Paired Devices");
            if ui.button("Refresh").clicked() {
                self.worker.send(UiCommand::RefreshDevices);
            }
        });
        if let Some(err) = &self.state.devices_error {
            banner(ui, BG_RED_TINT, ACCENT_RED, err);
        }

        ScrollArea::vertical()
            .max_height(260.0)
            .show(ui, |ui| {
                for dev in &self.state.devices {
                    Frame::new()
                        .fill(BG_SURFACE)
                        .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                        .corner_radius(CornerRadius::same(8))
                        .inner_margin(Margin::same(10))
                        .show(ui, |ui| {
                            ui.horizontal(|ui| {
                                ui.vertical(|ui| {
                                    ui.label(RichText::new(&dev.device_name).strong());
                                    ui.label(
                                        RichText::new(format!(
                                            "{}/{} • fp {}",
                                            dev.os,
                                            dev.arch,
                                            short_fp(&dev.fingerprint)
                                        ))
                                        .small()
                                        .monospace()
                                        .color(TEXT_MUTED),
                                    );
                                });
                                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                    if dev.revoked {
                                        pill(ui, BG_RED_TINT, ACCENT_RED, "REVOKED");
                                    } else if ui
                                        .add(
                                            egui::Button::new(
                                                RichText::new("Revoke").color(Color32::WHITE),
                                            )
                                            .fill(ACCENT_RED),
                                        )
                                        .clicked()
                                    {
                                        self.worker.send(UiCommand::RevokeDevice {
                                            device_id: dev.device_id.clone(),
                                        });
                                    }
                                });
                            });
                        });
                }
            });

        ui.add_space(12.0);
        ui.separator();
        ui.heading("TOTP 2FA Helper");
        if ui.button("Setup TOTP").clicked() {
            self.worker.send(UiCommand::SetupTotp);
        }
        if let Some(setup) = &self.state.totp_setup {
            Frame::new()
                .fill(BG_ELEVATED)
                .stroke(Stroke::new(1.0_f32, ACCENT_AMBER))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    ui.label(RichText::new("Provisioning Secret:").small().color(TEXT_MUTED));
                    ui.label(RichText::new(&setup.secret).monospace().color(ACCENT_AMBER));
                    ui.label(RichText::new(&setup.otpauth_uri).monospace().small());
                    ui.horizontal(|ui| {
                        ui.add(
                            egui::TextEdit::singleline(&mut self.state.totp_enable_code)
                                .desired_width(140.0)
                                .hint_text("6-digit code"),
                        );
                        if ui.button("Enable 2FA").clicked() {
                            self.worker.send(UiCommand::EnableTotp {
                                code: self.state.totp_enable_code.trim().to_string(),
                            });
                        }
                    });
                });
        }
        if let Some(status) = &self.state.totp_status {
            ui.label(RichText::new(status).color(TEXT_MUTED));
        }
    }

    fn render_models_tab(&mut self, ui: &mut egui::Ui) {
        ui.heading("Models & Encrypted Vault");
        ui.label(
            RichText::new("API keys are masked in UI, zeroized in memory, and stored solely via Argon2id + ChaCha20-Poly1305.")
                .small()
                .color(TEXT_MUTED),
        );
        ui.add_space(8.0);

        // Zero-API Offline Voice (Bundled Telegram TinyASR STT + Piper Neural TTS)
        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                let stt_bundled = self
                    .state
                    .tinyasr_status
                    .as_ref()
                    .map(|s| s.bundled)
                    .unwrap_or(false);
                let tts_bundled = self
                    .state
                    .tts_status
                    .as_ref()
                    .map(|s| s.bundled)
                    .unwrap_or(false);
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new("Offline Voice · TinyASR (STT) + Piper Neural Voice (TTS)")
                            .strong()
                            .size(14.0),
                    );
                    let (bg, fg, txt) = if stt_bundled && tts_bundled {
                        (BG_EMERALD_TINT, ACCENT_EMERALD, "Bundled & Ready")
                    } else if self
                        .state
                        .tinyasr_status
                        .as_ref()
                        .map(|s| s.installed)
                        .unwrap_or(false)
                    {
                        (BG_EMERALD_TINT, ACCENT_EMERALD, "TinyASR Ready")
                    } else if cfg!(windows) {
                        (BG_CYAN_TINT, ACCENT_CYAN, "Windows SAPI Fallback")
                    } else {
                        (BG_AMBER_TINT, ACCENT_AMBER, "Not Installed")
                    };
                    pill(ui, bg, fg, txt);
                });
                ui.label(
                    RichText::new(
                        "Telegram TinyASR is STT-only (Apache-2.0, EN + TA). For clear offline voice replies, Piper neural TTS (MIT, en_US-lessac-medium) is bundled directly in the desktop package (Tamil script falls back to OS speech) — zero API keys needed.",
                    )
                    .small()
                    .color(TEXT_MUTED),
                );
                if let Some(st) = &self.state.tinyasr_status {
                    ui.horizontal_wrapped(|ui| {
                        ui.label(
                            RichText::new(format!("STT: {}", st.runtime))
                                .small()
                                .monospace()
                                .color(TEXT_MUTED),
                        );
                        if st.en_pack_cached {
                            pill(ui, BG_EMERALD_TINT, ACCENT_EMERALD, "EN STT");
                        }
                        if st.ta_pack_cached {
                            pill(ui, BG_EMERALD_TINT, ACCENT_EMERALD, "TA STT");
                        }
                    });
                }
                if let Some(tts) = &self.state.tts_status {
                    ui.horizontal_wrapped(|ui| {
                        ui.label(
                            RichText::new(format!("TTS: {}", tts.runtime))
                                .small()
                                .monospace()
                                .color(TEXT_MUTED),
                        );
                        if tts.en_voice_ready {
                            pill(ui, BG_EMERALD_TINT, ACCENT_EMERALD, "EN Lessac");
                        }
                        if tts.ta_voice_ready {
                            pill(ui, BG_EMERALD_TINT, ACCENT_EMERALD, "TA Google");
                        }
                    });
                }
                ui.add_space(6.0);
                ui.horizontal(|ui| {
                    ui.label(RichText::new("Voice Pack").small().color(TEXT_MUTED));
                    let prev_pack = self.state.tinyasr_pack;
                    egui::ComboBox::from_id_salt("tinyasr_pack_combo")
                        .selected_text(self.state.tinyasr_pack.label())
                        .show_ui(ui, |ui| {
                            for p in [TinyAsrPack::Auto, TinyAsrPack::En, TinyAsrPack::Ta] {
                                ui.selectable_value(&mut self.state.tinyasr_pack, p, p.label());
                            }
                        });
                    if self.state.tinyasr_pack != prev_pack {
                        self.worker
                            .send(UiCommand::SetTinyAsrPack(self.state.tinyasr_pack));
                    }
                    if !stt_bundled {
                        let install_lbl = if self.state.tinyasr_installing {
                            "Installing…"
                        } else {
                            "Install / Download TinyASR"
                        };
                        let install_btn = egui::Button::new(
                            RichText::new(install_lbl).strong().color(Color32::WHITE),
                        )
                        .fill(ACCENT_CYAN);
                        if ui
                            .add_enabled(!self.state.tinyasr_installing, install_btn)
                            .clicked()
                        {
                            self.state.tinyasr_installing = true;
                            self.state.tinyasr_message =
                                Some("Downloading pack & installing tinyasr…".into());
                            self.worker.send(UiCommand::InstallTinyAsr {
                                pack: self.state.tinyasr_pack,
                            });
                        }
                    }
                    if ui.button("Check").clicked() {
                        self.worker.send(UiCommand::CheckTinyAsr);
                    }
                });
                if let Some(msg) = &self.state.tinyasr_message {
                    ui.add_space(4.0);
                    let is_err = msg.starts_with("Install failed");
                    banner(
                        ui,
                        if is_err { BG_RED_TINT } else { BG_EMERALD_TINT },
                        if is_err { ACCENT_RED } else { ACCENT_EMERALD },
                        msg,
                    );
                }
            });
        ui.add_space(8.0);

        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(RichText::new("Vault Passphrase").small().strong());
                    ui.add(
                        egui::TextEdit::singleline(&mut self.state.model_vault_passphrase)
                            .password(true)
                            .desired_width(220.0)
                            .hint_text("Passphrase"),
                    );
                    let has_pass = !self.state.model_vault_passphrase.is_empty();
                    if ui.add_enabled(has_pass, egui::Button::new("Unlock Vault")).clicked() {
                        self.worker.send(UiCommand::UnlockModelVault {
                            path: self.state.model_vault_path.clone(),
                            passphrase: self.state.model_vault_passphrase.clone(),
                        });
                    }
                    let save_btn = egui::Button::new(
                        RichText::new("Save Encrypted Vault").strong().color(Color32::WHITE),
                    )
                    .fill(ACCENT_CYAN);
                    if ui.add_enabled(has_pass, save_btn).clicked() {
                        match self.state.validate_models_before_save() {
                            Ok(()) => {
                                self.worker.send(UiCommand::SaveModelVault {
                                    path: self.state.model_vault_path.clone(),
                                    passphrase: self.state.model_vault_passphrase.clone(),
                                    config: self.state.model_vault_cfg.clone(),
                                });
                            }
                            Err(err) => {
                                self.state.model_vault_status = Some((true, err));
                            }
                        }
                    }
                });
                ui.label(
                    RichText::new(format!(
                        "Vault path: {}",
                        self.state.model_vault_path.display()
                    ))
                    .small()
                    .monospace()
                    .color(TEXT_MUTED),
                );
                if let Some((is_err, msg)) = &self.state.model_vault_status {
                    ui.add_space(4.0);
                    if *is_err {
                        banner(ui, BG_RED_TINT, ACCENT_RED, msg);
                    } else {
                        banner(ui, BG_EMERALD_TINT, ACCENT_EMERALD, msg);
                    }
                }
            });

        ui.add_space(10.0);

        ScrollArea::vertical().show(ui, |ui| {
            let mut test_req: Option<(String, ModelEndpointConfig)> = None;
            if let Some(req) = render_model_endpoint_card(
                ui,
                "System-1 Fast (Cursor Grounder)",
                &mut self.state.model_vault_cfg.fast,
                self.state.model_test_status.get("fast"),
            ) {
                test_req = Some(req);
            }
            ui.add_space(8.0);

            if self.state.model_vault_cfg.expert.is_none() {
                self.state.model_vault_cfg.expert = Some(ModelEndpointConfig::default_expert());
            }
            if let Some(exp) = self.state.model_vault_cfg.expert.as_mut() {
                if let Some(req) = render_model_endpoint_card(
                    ui,
                    "System-2 Expert (Planner & QA Auditor)",
                    exp,
                    self.state.model_test_status.get("expert"),
                ) {
                    test_req = Some(req);
                }
            }
            ui.add_space(8.0);

            if self.state.model_vault_cfg.fallback.is_none() {
                self.state.model_vault_cfg.fallback = Some(ModelEndpointConfig::default_fallback());
            }
            if let Some(fb) = self.state.model_vault_cfg.fallback.as_mut() {
                if let Some(req) = render_model_endpoint_card(
                    ui,
                    "Fallback Model",
                    fb,
                    self.state.model_test_status.get("fallback"),
                ) {
                    test_req = Some(req);
                }
            }

            if let Some((id, cfg)) = test_req {
                self.state
                    .model_test_status
                    .insert(id.clone(), "Testing…".into());
                self.worker.send(UiCommand::TestModelEndpoint { id, config: cfg });
            }
        });
    }

    fn render_forge_tab(&mut self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            ui.heading("Tool Forge (Blood + Sandbox)");
            if ui.button("Refresh").clicked() {
                self.worker.send(UiCommand::ForgeListTools);
            }
        });
        ui.add_space(4.0);
        if let Some(tc) = &self.state.forge_blood {
            pill(
                ui,
                BG_EMERALD_TINT,
                ACCENT_EMERALD,
                &format!("Blood CLI Detected · {} ({})", tc.mode, tc.version),
            );
        } else {
            pill(
                ui,
                BG_AMBER_TINT,
                ACCENT_AMBER,
                "Fallback Script Mode (Python / PowerShell / Node) — install Blood for native verification",
            );
        }

        if let Some(status) = &self.state.forge_status {
            ui.add_space(8.0);
            Frame::new()
                .fill(BG_OBSIDIAN)
                .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(10))
                .show(ui, |ui| {
                    ui.label(RichText::new(status).monospace().small().color(TEXT_PRIMARY));
                });
        }

        ui.add_space(10.0);
        ScrollArea::vertical().show(ui, |ui| {
            if self.state.forge_tools.is_empty() {
                Frame::new()
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .corner_radius(CornerRadius::same(12))
                    .inner_margin(Margin::same(14))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new("No forged tools registered yet. Paradox saves verified Blood/Python/PowerShell/Node tools here with explicit capability badges.")
                                .color(TEXT_MUTED),
                        );
                    });
                return;
            }

            let mut run_req: Option<(String, String)> = None;
            let mut del_req: Option<String> = None;
            for tool in &self.state.forge_tools {
                let input_buf = self
                    .state
                    .forge_run_inputs
                    .entry(tool.name.clone())
                    .or_insert_with(|| "{}".to_string());
                Frame::new()
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .corner_radius(CornerRadius::same(10))
                    .inner_margin(Margin::same(12))
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new(&tool.name).strong().size(14.5));
                            pill(ui, BG_CYAN_TINT, ACCENT_CYAN, tool.runtime.label());
                            ui.label(
                                RichText::new(format!("{} ms timeout", tool.timeout_ms))
                                    .small()
                                    .monospace()
                                    .color(TEXT_MUTED),
                            );
                        });
                        if !tool.description.is_empty() {
                            ui.label(RichText::new(&tool.description).small().color(TEXT_MUTED));
                        }
                        if !tool.capabilities.is_empty() {
                            ui.horizontal_wrapped(|ui| {
                                ui.label(RichText::new("needs {").small().monospace().color(TEXT_MUTED));
                                for cap in &tool.capabilities {
                                    pill(ui, BG_AMBER_TINT, ACCENT_AMBER, cap.badge());
                                }
                                ui.label(RichText::new("}").small().monospace().color(TEXT_MUTED));
                            });
                        }
                        ui.add_space(4.0);
                        ui.horizontal(|ui| {
                            ui.add(
                                egui::TextEdit::singleline(input_buf)
                                    .desired_width(240.0)
                                    .hint_text("{\"key\": \"value\"}"),
                            );
                            if ui.button("Run").clicked() {
                                run_req = Some((tool.name.clone(), input_buf.clone()));
                            }
                            if ui
                                .add(
                                    egui::Button::new(RichText::new("Delete").color(Color32::WHITE))
                                        .fill(ACCENT_RED),
                                )
                                .clicked()
                            {
                                del_req = Some(tool.name.clone());
                            }
                        });
                    });
                ui.add_space(6.0);
            }
            if let Some((name, input_json)) = run_req {
                self.worker
                    .send(UiCommand::ForgeRunTool { name, input_json });
            }
            if let Some(name) = del_req {
                self.worker.send(UiCommand::ForgeDeleteTool { name });
            }
        });
    }

    fn render_security_tab(&mut self, ui: &mut egui::Ui) {
        ScrollArea::vertical().show(ui, |ui| {
            ui.heading("Security, Autonomy & Remote Plugin");
            ui.add_space(6.0);

            // 1. 3-tier Command Policy selector (stops approval fatigue while keeping hard-blocks)
            Frame::new()
                .fill(BG_SURFACE)
                .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                .corner_radius(CornerRadius::same(12))
                .inner_margin(Margin::same(14))
                .show(ui, |ui| {
                    ui.label(RichText::new("Command Policy").strong().size(14.5));
                    ui.label(
                        RichText::new("Catastrophic disk/boot/root-delete & pipe-to-shell commands stay hard-blocked in every mode.")
                            .small()
                            .color(TEXT_MUTED),
                    );
                    ui.add_space(6.0);
                    ui.horizontal(|ui| {
                        for mode in [
                            CommandPolicyMode::AutonomousSafe,
                            CommandPolicyMode::ConfirmMutating,
                            CommandPolicyMode::TrustedSession,
                        ] {
                            let active = self.state.policy_mode == mode;
                            let btn = egui::Button::new(RichText::new(mode.label()).strong().color(
                                if active {
                                    Color32::WHITE
                                } else {
                                    TEXT_MUTED
                                },
                            ))
                            .fill(if active { ACCENT_CYAN } else { BG_ELEVATED })
                            .corner_radius(CornerRadius::same(8));
                            if ui.add(btn).clicked() {
                                self.state.policy_mode = mode;
                                self.worker.send(UiCommand::SetCommandPolicyMode(mode));
                            }
                        }
                    });
                });

            ui.add_space(10.0);

            // 2. Optional Remote Cloud VM Plugin (InstaBox) — OFF by default
            Frame::new()
                .fill(BG_SURFACE)
                .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                .corner_radius(CornerRadius::same(12))
                .inner_margin(Margin::same(14))
                .show(ui, |ui| {
                    let mut enabled = self.state.remote_plugin_enabled;
                    if ui
                        .checkbox(
                            &mut enabled,
                            RichText::new("Enable Remote Cloud VM Plugin (InstaBox · Sleep/Mobile Relay)")
                                .strong(),
                        )
                        .changed()
                    {
                        self.state.remote_plugin_enabled = enabled;
                        self.worker.send(UiCommand::SetRemotePluginEnabled(enabled));
                    }
                    if !self.state.remote_plugin_enabled {
                        ui.label(
                            RichText::new("Local-first mode active — no cloud VM required. Toggle ON only when you want remote sleep-mode or future phone relay.")
                                .small()
                                .color(TEXT_MUTED),
                        );
                    } else if let Some(p) = &self.state.profile {
                        ui.add_space(8.0);
                        egui::Grid::new("security_kv_grid")
                            .num_columns(2)
                            .spacing([18.0, 8.0])
                            .show(ui, |ui| {
                                kv_row(ui, "Server URL", &p.server_url);
                                kv_row(ui, "Username", &p.username);
                                kv_row(ui, "Device ID", &p.device_id);
                                kv_row(ui, "Device name", &p.device_name);
                                kv_row(ui, "Pinned server FP", &p.server_fingerprint);
                                kv_row(
                                    ui,
                                    "Vault path",
                                    &self.state.vault_path.display().to_string(),
                                );
                                kv_row(ui, "Protocol", "pnp/1 (Ed25519 + X25519 + ChaCha20-Poly1305)");
                                kv_row(ui, "Heartbeat", &format!("{} ms", self.state.heartbeat_ms));
                            });
                        ui.add_space(8.0);
                        ui.horizontal(|ui| {
                            if self.state.conn_state != ConnState::Disconnected
                                && ui.button("Disconnect Node").clicked()
                            {
                                self.worker.send(UiCommand::DisconnectNode);
                            }
                            if ui
                                .add(
                                    egui::Button::new(RichText::new("Logout").strong().color(Color32::WHITE))
                                        .fill(ACCENT_RED),
                                )
                                .clicked()
                            {
                                self.worker.send(UiCommand::Logout);
                            }
                        });
                    } else {
                        ui.add_space(8.0);
                        ui.label(RichText::new("Sign in to optional InstaBox Cloud VM:").small().color(TEXT_MUTED));
                        ui.horizontal(|ui| {
                            ui.add(
                                egui::TextEdit::singleline(&mut self.state.username)
                                    .desired_width(140.0)
                                    .hint_text("Username"),
                            );
                            ui.add(
                                egui::TextEdit::singleline(&mut self.state.password)
                                    .password(true)
                                    .desired_width(160.0)
                                    .hint_text("Password"),
                            );
                            let can_submit = !self.state.auth_busy
                                && !self.state.username.trim().is_empty()
                                && !self.state.password.is_empty();
                            if ui
                                .add_enabled(
                                    can_submit,
                                    egui::Button::new(if self.state.auth_busy {
                                        "Signing in…"
                                    } else {
                                        "Connect VM"
                                    })
                                    .fill(ACCENT_CYAN),
                                )
                                .clicked()
                            {
                                self.state.auth_busy = true;
                                self.state.auth_error = None;
                                self.worker.send(UiCommand::Authenticate {
                                    url: self.state.server_url.trim().to_string(),
                                    username: self.state.username.trim().to_string(),
                                    password: self.state.password.clone(),
                                    totp_code: String::new(),
                                    vault_passphrase: self.state.password.clone(),
                                    vault_path: self.state.vault_path.clone(),
                                    bootstrap: false,
                                    pinned_pub_b64: String::new(),
                                    expected_fingerprint: String::new(),
                                    device_name: self.state.device_name.trim().to_string(),
                                });
                            }
                        });
                        if let Some(err) = &self.state.auth_error {
                            ui.add_space(4.0);
                            banner(ui, BG_RED_TINT, ACCENT_RED, err);
                        }
                    }
                });

            ui.add_space(10.0);
            ui.horizontal(|ui| {
                let ov_label = if self.state.cursor_overlay_enabled {
                    "Cursor Overlay: ON"
                } else {
                    "Cursor Overlay: OFF"
                };
                if ui.button(ov_label).clicked() {
                    self.toggle_cursor_overlay();
                }
                let speak_label = if self.state.auto_speak {
                    "Auto-Speak: ON"
                } else {
                    "Auto-Speak: OFF"
                };
                if ui.button(speak_label).clicked() {
                    self.toggle_auto_speak();
                }
                let mic_auto_label = if self.state.always_on_mic {
                    "Auto-Mic: ON"
                } else {
                    "Auto-Mic: OFF"
                };
                if ui.button(mic_auto_label).clicked() {
                    self.toggle_always_on_mic();
                }
            });
        });
    }

    fn render_local_cmd_approval_modal(&mut self, ctx: &egui::Context) {
        let Some((cmd, reason)) = self.state.pending_local_cmd.clone() else {
            return;
        };
        let mut choice: Option<(bool, bool)> = None; // (approved, allow_prefix)
        egui::Window::new("Confirm local command")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, 0.0))
            .fixed_size(egui::vec2(480.0, 220.0))
            .frame(
                Frame::window(&ctx.style())
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.5_f32, ACCENT_AMBER))
                    .corner_radius(CornerRadius::same(14))
                    .inner_margin(Margin::same(16)),
            )
            .show(ctx, |ui| {
                pill(ui, BG_AMBER_TINT, ACCENT_AMBER, "Mutating Command");
                ui.add_space(6.0);
                ui.label(RichText::new(&reason).small().color(TEXT_MUTED));
                ui.add_space(6.0);
                Frame::new()
                    .fill(BG_OBSIDIAN)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::same(8))
                    .show(ui, |ui| {
                        ui.label(RichText::new(&cmd).monospace().size(12.5).color(TEXT_PRIMARY));
                    });
                ui.add_space(12.0);
                ui.horizontal(|ui| {
                    if ui
                        .add(
                            egui::Button::new(RichText::new("Deny").strong().color(Color32::WHITE))
                                .fill(ACCENT_RED),
                        )
                        .clicked()
                    {
                        choice = Some((false, false));
                    }
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("Allow Prefix (Session)")
                                        .strong()
                                        .color(BG_OBSIDIAN),
                                )
                                .fill(ACCENT_EMERALD),
                            )
                            .clicked()
                        {
                            choice = Some((true, true));
                        }
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("Allow Once").strong().color(BG_OBSIDIAN),
                                )
                                .fill(ACCENT_AMBER),
                            )
                            .clicked()
                        {
                            choice = Some((true, false));
                        }
                    });
                });
            });
        if let Some((approved, allow_prefix)) = choice {
            self.state.pending_local_cmd = None;
            if approved {
                self.worker.send(UiCommand::ApprovePendingLocalCommand {
                    command: cmd,
                    allow_prefix,
                });
            } else {
                self.state
                    .push_log(LogLevel::Warn, "POLICY", format!("Denied command: {cmd}"));
            }
        }
    }

    fn render_orb(&mut self, ctx: &egui::Context) {
        let time_s = ctx.input(|i| i.time);
        ctx.request_repaint_after(Duration::from_millis(16));
        let visual_conn = if !self.state.remote_plugin_enabled {
            if self.state.model_vault_unlocked {
                ConnState::Connected
            } else {
                ConnState::Connecting
            }
        } else {
            self.state.conn_state
        };

        // Mode A: Compact bottom-right Siri / Gemini / GPT animated glowing circle.
        if !self.state.orb_chat_open {
            egui::CentralPanel::default()
                .frame(Frame::new().fill(Color32::TRANSPARENT))
                .show(ctx, |ui| {
                    let rect = ui.max_rect();
                    let resp = ui.allocate_rect(rect, egui::Sense::click_and_drag());
                    let hovered = resp.hovered();

                    draw_siri_gemini_orb(
                        ui.painter(),
                        rect.center(),
                        33.0,
                        time_s,
                        self.state.chat_busy,
                        self.state.voice_state,
                        visual_conn,
                        hovered,
                    );

                    if resp.drag_started() {
                        ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                    } else if resp.clicked() {
                        self.set_orb_chat_open(ctx, true);
                    } else if resp.secondary_clicked() {
                        self.set_orb_mode(ctx, false);
                    }

                    let tip = if self.state.chat_busy {
                        format!(
                            "Paradox working: {}\nClick to open mini-chat · Right-click for Deck",
                            truncate_caption(&self.state.last_caption, 60)
                        )
                    } else {
                        "Paradox · Click for mini-chat · Drag to move · Right-click for Deck"
                            .to_string()
                    };
                    resp.on_hover_text(tip);
                });
            return;
        }

        // Mode B: Compact bottom-right frosted mini-chat popover (max 440x420, never stretches full screen).
        let border_color = match visual_conn {
            ConnState::Connected => Color32::from_rgba_unmultiplied(0x5B, 0x8C, 0xFF, 130),
            ConnState::Connecting => ACCENT_AMBER.gamma_multiply(0.65),
            ConnState::Disconnected => ACCENT_RED.gamma_multiply(0.65),
        };
        egui::CentralPanel::default()
            .frame(
                Frame::new()
                    .fill(Color32::from_rgba_unmultiplied(0x0E, 0x12, 0x1A, 244))
                    .stroke(Stroke::new(1.0_f32, border_color))
                    .corner_radius(CornerRadius::same(18))
                    .inner_margin(Margin::symmetric(12, 10)),
            )
            .show(ctx, |ui| {
                // Header row (drag handle + mini animated orb + compact controls)
                let hdr = ui.horizontal(|ui| {
                    let (orb_rect, orb_resp) =
                        ui.allocate_exact_size(egui::vec2(24.0, 24.0), egui::Sense::click());
                    draw_siri_gemini_orb(
                        ui.painter(),
                        orb_rect.center(),
                        10.5,
                        time_s,
                        self.state.chat_busy,
                        self.state.voice_state,
                        visual_conn,
                        orb_resp.hovered(),
                    );
                    if orb_resp.clicked() {
                        self.set_orb_chat_open(ctx, false);
                    }
                    ui.label(
                        RichText::new("Paradox")
                            .strong()
                            .size(13.5)
                            .color(TEXT_PRIMARY),
                    );
                    let live_txt = if self.state.streaming { "Live" } else { "Off" };
                    let live_btn = egui::Button::new(
                        RichText::new(live_txt)
                            .small()
                            .strong()
                            .color(if self.state.streaming {
                                ACCENT_EMERALD
                            } else {
                                TEXT_MUTED
                            }),
                    )
                    .fill(if self.state.streaming {
                        BG_EMERALD_TINT
                    } else {
                        BG_ELEVATED
                    })
                    .corner_radius(CornerRadius::same(99));
                    if ui.add(live_btn).clicked() {
                        self.state.streaming = !self.state.streaming;
                        self.worker.send(UiCommand::SetStreaming {
                            enabled: self.state.streaming,
                        });
                    }
                    let auto_mic_btn = egui::Button::new(
                        RichText::new(if self.state.always_on_mic { "Auto" } else { "Mic" })
                            .small()
                            .color(if self.state.always_on_mic {
                                ACCENT_EMERALD
                            } else {
                                TEXT_MUTED
                            }),
                    )
                    .fill(if self.state.always_on_mic {
                        BG_EMERALD_TINT
                    } else {
                        BG_ELEVATED
                    })
                    .corner_radius(CornerRadius::same(99));
                    if ui
                        .add(auto_mic_btn)
                        .on_hover_text("Toggle hands-free auto-mic")
                        .clicked()
                    {
                        self.toggle_always_on_mic();
                    }

                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        let min_btn = egui::Button::new(RichText::new("●").small().color(ACCENT_CYAN))
                            .fill(BG_CYAN_TINT)
                            .corner_radius(CornerRadius::same(99));
                        if ui
                            .add(min_btn)
                            .on_hover_text("Collapse to floating orb")
                            .clicked()
                        {
                            self.set_orb_chat_open(ctx, false);
                        }
                        if ui.button(RichText::new("Deck").small()).clicked() {
                            self.set_orb_mode(ctx, false);
                        }
                    });
                });
                if hdr.response.interact(egui::Sense::drag()).drag_started() {
                    ctx.send_viewport_cmd(egui::ViewportCommand::StartDrag);
                }

                ui.add_space(6.0);

                // Compact scrollable chat + live cursor step feed
                Frame::new()
                    .fill(BG_OBSIDIAN)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .corner_radius(CornerRadius::same(12))
                    .inner_margin(Margin::same(8))
                    .show(ui, |ui| {
                        let chat_h = (ui.available_height() - 56.0).clamp(88.0, 260.0);
                        ScrollArea::vertical()
                            .max_height(chat_h)
                            .stick_to_bottom(true)
                            .show(ui, |ui| {
                                ui.set_width(ui.available_width());
                                let mut shown = 0usize;
                                for entry in self.state.logs.iter().filter(|e| {
                                    let t = e.tag.to_ascii_lowercase();
                                    matches!(
                                        t.as_str(),
                                        "you" | "voice you" | "chat" | "voice ai" | "step" | "err" | "error"
                                    )
                                }) {
                                    shown += 1;
                                    let t_low = entry.tag.to_ascii_lowercase();
                                    let is_user = matches!(t_low.as_str(), "you" | "voice you");
                                    let is_step = t_low == "step";
                                    let is_err = matches!(t_low.as_str(), "err" | "error");
                                    let tag_color = if is_user {
                                        ACCENT_CYAN
                                    } else if is_step {
                                        Color32::from_rgb(0xA7, 0x8B, 0xFA)
                                    } else if is_err {
                                        ACCENT_RED
                                    } else {
                                        ACCENT_EMERALD
                                    };
                                    let speaker = if is_user {
                                        "You"
                                    } else if is_step {
                                        "Step"
                                    } else if is_err {
                                        "Error"
                                    } else {
                                        "Paradox"
                                    };
                                    ui.horizontal_wrapped(|ui| {
                                        ui.label(
                                            RichText::new(format!("{speaker}:"))
                                                .small()
                                                .strong()
                                                .color(tag_color),
                                        );
                                        ui.add(
                                            egui::Label::new(
                                                RichText::new(&entry.text)
                                                    .small()
                                                    .color(if is_step { TEXT_MUTED } else { TEXT_PRIMARY }),
                                            )
                                            .wrap(),
                                        );
                                    });
                                    ui.add_space(3.0);
                                }
                                if shown == 0 {
                                    ui.label(
                                        RichText::new("Ask or command Paradox — collapses to the glowing corner orb while working.")
                                            .small()
                                            .color(TEXT_MUTED),
                                    );
                                }
                                if self.state.chat_busy {
                                    ui.label(
                                        RichText::new("Paradox is working…")
                                            .small()
                                            .italics()
                                            .color(ACCENT_AMBER),
                                    );
                                }
                            });
                    });

                ui.add_space(6.0);

                // Compact input row: right-to-left layout guarantees Stop/Mic/Send NEVER clip even when Mic says "Thinking".
                ui.horizontal(|ui| {
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        let stop_btn = egui::Button::new(
                            RichText::new("Stop").small().strong().color(ACCENT_RED),
                        )
                        .fill(BG_RED_TINT)
                        .stroke(Stroke::new(1.0_f32, ACCENT_RED.gamma_multiply(0.5)))
                        .corner_radius(CornerRadius::same(8))
                        .min_size(egui::vec2(42.0, 26.0));
                        if ui.add(stop_btn).clicked() {
                            self.state.chat_busy = false;
                            self.worker.send(UiCommand::SendBargeIn {
                                reason: "orb_stop_button".into(),
                            });
                        }

                        let mic_btn = voice_mic_button_sized(
                            self.state.voice_state,
                            time_s,
                            [46.0, 26.0],
                        );
                        if ui.add(mic_btn).clicked() {
                            self.toggle_voice_record();
                        }

                        let send_btn = egui::Button::new(
                            RichText::new(if self.state.chat_busy { "…" } else { "Send" })
                                .small()
                                .strong()
                                .color(Color32::WHITE),
                        )
                        .fill(ACCENT_CYAN)
                        .corner_radius(CornerRadius::same(8))
                        .min_size(egui::vec2(46.0, 26.0));
                        let send_clicked = ui.add_enabled(!self.state.chat_busy, send_btn).clicked();

                        let resp = ui.add(
                            egui::TextEdit::singleline(&mut self.state.prompt_input)
                                .desired_width(ui.available_width().max(80.0))
                                .hint_text("Message Paradox…"),
                        );
                        let focused = resp.has_focus();
                        if focused != self.state.prompt_focused {
                            self.state.prompt_focused = focused;
                            self.worker.send(UiCommand::SetTypingActive(focused));
                        }

                        let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                        if (enter || send_clicked)
                            && !self.state.chat_busy
                            && !self.state.prompt_input.trim().is_empty()
                        {
                            let msg = std::mem::take(&mut self.state.prompt_input);
                            self.state.chat_busy = true;
                            self.state.last_caption = msg.clone();
                            self.state.push_log(LogLevel::Info, "You", msg.clone());
                            self.worker.send(UiCommand::SendChat { message: msg });
                        }
                    });
                });
            });
    }

    fn render_approval_modal(&mut self, ctx: &egui::Context) {
        let Some(req) = self.state.pending_approval.clone() else {
            return;
        };

        // Dim background layer to focus attention (§12 Dim to focus)
        let scrim_t = self.state.approval_anim.value().clamp(0.0, 1.0);
        let scrim_alpha = (SCRIM_DIM.a() as f32 * scrim_t).round() as u8;
        let scrim = Color32::from_rgba_unmultiplied(SCRIM_DIM.r(), SCRIM_DIM.g(), SCRIM_DIM.b(), scrim_alpha);
        let screen_rect = ctx.screen_rect();
        egui::Area::new(egui::Id::new("approval_scrim"))
            .order(egui::Order::Middle)
            .fixed_pos(screen_rect.min)
            .show(ctx, |ui| {
                ui.allocate_exact_size(screen_rect.size(), egui::Sense::click());
                ui.painter().rect_filled(screen_rect, CornerRadius::ZERO, scrim);
            });

        let pretty_args = serde_json::to_string_pretty(&req.args)
            .unwrap_or_else(|_| req.args.to_string());

        let y_offset = (1.0 - scrim_t) * 14.0;
        let mut decision: Option<bool> = None;
        egui::Window::new("Confirm action")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, y_offset))
            .fixed_size(egui::vec2(480.0, 320.0))
            .frame(
                Frame::window(&ctx.style())
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.5_f32, ACCENT_AMBER.gamma_multiply(0.85)))
                    .corner_radius(CornerRadius::same(14))
                    .inner_margin(Margin::same(18)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    pill(ui, BG_AMBER_TINT, ACCENT_AMBER, "Approval required");
                    pill(
                        ui,
                        BG_RED_TINT,
                        ACCENT_RED,
                        &format!("RISK: {}", req.risk_tier.to_ascii_uppercase()),
                    );
                });
                ui.add_space(6.0);
                ui.label(
                    RichText::new(format!("Action: {}", req.action))
                        .size(16.0)
                        .strong(),
                );
                if !req.reason.is_empty() {
                    ui.label(RichText::new(&req.reason).color(TEXT_MUTED));
                }
                ui.add_space(6.0);
                Frame::new()
                    .fill(BG_OBSIDIAN)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .corner_radius(CornerRadius::same(6))
                    .inner_margin(Margin::same(8))
                    .show(ui, |ui| {
                        ScrollArea::vertical().max_height(140.0).show(ui, |ui| {
                            ui.label(RichText::new(pretty_args).monospace().size(12.0));
                        });
                    });
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    let deny_btn = ui.add(
                        egui::Button::new(RichText::new("Deny (Esc)").strong().color(Color32::WHITE))
                            .fill(ACCENT_RED),
                    );
                    // Keep initial focus on Deny, never on Allow once.
                    if !self.state.approval_focus_set {
                        deny_btn.request_focus();
                        self.state.approval_focus_set = true;
                    }
                    if deny_btn.clicked() {
                        decision = Some(false);
                    }
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new("Allow once").strong().color(BG_OBSIDIAN),
                                )
                                .fill(ACCENT_AMBER),
                            )
                            .clicked()
                        {
                            decision = Some(true);
                        }
                    });
                });
            });

        if let Some(approved) = decision {
            self.state.pending_approval = None;
            self.state.approval_focus_set = false;
            self.worker.send(UiCommand::ApprovalDecision {
                req_id: req.req_id,
                approved,
            });
        }
    }
}

impl eframe::App for ParadoxApp {
    fn clear_color(&self, visuals: &egui::Visuals) -> [f32; 4] {
        if self.state.orb_mode {
            egui::Rgba::TRANSPARENT.to_array()
        } else {
            visuals.window_fill().to_normalized_gamma_f32()
        }
    }

    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        if !self.state.capture_excluded && self.state.capture_exclusion_attempts < 5 {
            self.state.capture_exclusion_attempts += 1;
            if crate::overlay::apply_main_window_capture_exclusion() {
                self.state.capture_excluded = true;
                self.state.push_log(
                    LogLevel::Info,
                    "WIN",
                    "Main window excluded from screenshots & live stream (WDA_EXCLUDEFROMCAPTURE)."
                        .into(),
                );
            }
        }
        self.drain_events(ctx);
        self.enforce_visibility_safety_timer(ctx);
        self.handle_escape_keys(ctx);
        self.handle_ptt_shortcut(ctx);

        // Advance critically-damped UI springs; request frames only while animating.
        let now = Instant::now();
        let dt = self
            .last_frame_at
            .map(|prev| now.duration_since(prev).as_secs_f32())
            .unwrap_or(1.0 / 60.0)
            .clamp(0.0, 0.05);
        self.last_frame_at = Some(now);

        let nav_target = match self.state.deck_tab {
            DeckTab::Deck => 0.0,
            DeckTab::Models => 1.0,
            DeckTab::Forge => 2.0,
            DeckTab::Devices => 3.0,
            DeckTab::Security => 4.0,
        };
        self.state.nav_indicator_idx.set_target(nav_target);
        self.state.nav_indicator_idx.step(dt);

        self.state
            .approval_anim
            .set_target(if self.state.pending_approval.is_some() { 1.0 } else { 0.0 });
        self.state.approval_anim.step(dt);

        self.state
            .orb_anim
            .set_target(if self.state.orb_mode { 1.0 } else { 0.0 });
        self.state.orb_anim.step(dt);

        let animating = !self.state.nav_indicator_idx.is_settled(0.005)
            || !self.state.approval_anim.is_settled(0.005)
            || !self.state.orb_anim.is_settled(0.005);
        if animating || self.state.voice_state == VoiceUiState::Recording {
            ctx.request_repaint_after(Duration::from_millis(if animating { 16 } else { 60 }));
        }

        // Boot directly into local-first Control Deck or Orb without forcing cloud login.
        if self.state.orb_mode {
            self.render_orb(ctx);
        } else {
            self.render_control_deck(ctx);
        }
        self.render_local_cmd_approval_modal(ctx);
        self.render_approval_modal(ctx);
    }
}

fn voice_mic_button(state: VoiceUiState, time_s: f64) -> egui::Button<'static> {
    voice_mic_button_sized(state, time_s, [92.0, 27.0])
}

fn voice_mic_button_sized(
    state: VoiceUiState,
    time_s: f64,
    size: [f32; 2],
) -> egui::Button<'static> {
    let (label, fill, stroke_c, fg) = match state {
        VoiceUiState::Idle | VoiceUiState::Error => {
            ("Mic", ACCENT_CYAN, Color32::from_rgba_unmultiplied(255, 255, 255, 34), Color32::WHITE)
        }
        VoiceUiState::Recording => {
            // Calm breathing warmth instead of harsh strobe.
            let pulse = (time_s * 3.0).sin() * 0.5 + 0.5;
            let r = (0xD2 as f64 + pulse * (0xFF - 0xD2) as f64) as u8;
            let g = (0x3A as f64 + pulse * (0x4F - 0x3A) as f64) as u8;
            let b = (0x34 as f64 + pulse * (0x45 - 0x34) as f64) as u8;
            ("Listening", Color32::from_rgb(r, g, b), Color32::from_rgba_unmultiplied(255, 255, 255, 45), Color32::WHITE)
        }
        VoiceUiState::Transcribing => {
            ("Thinking", BG_AMBER_TINT, ACCENT_AMBER, ACCENT_AMBER)
        }
        VoiceUiState::Speaking => {
            ("Speaking", BG_EMERALD_TINT, ACCENT_EMERALD, ACCENT_EMERALD)
        }
    };
    egui::Button::new(RichText::new(label).strong().color(fg))
        .fill(fill)
        .stroke(Stroke::new(1.0_f32, stroke_c))
        .corner_radius(CornerRadius::same(8))
        .min_size(egui::vec2(size[0], size[1]))
}

fn truncate_caption(text: &str, max_chars: usize) -> String {
    let single_line: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if single_line.chars().count() <= max_chars {
        single_line
    } else {
        let mut s: String = single_line.chars().take(max_chars.saturating_sub(1)).collect();
        s.push('…');
        s
    }
}

fn short_fp(fp: &str) -> &str {
    let n = fp.len().min(16);
    &fp[..n]
}

#[allow(clippy::too_many_arguments)]
fn draw_siri_gemini_orb(
    painter: &egui::Painter,
    center: egui::Pos2,
    radius: f32,
    time_s: f64,
    busy: bool,
    voice: VoiceUiState,
    conn: ConnState,
    hovered: bool,
) {
    let t = time_s as f32;
    let active = busy || matches!(voice, VoiceUiState::Recording | VoiceUiState::Transcribing | VoiceUiState::Speaking);
    let speed = if active { 3.2 } else { 1.05 };
    let pulse = 1.0 + (t * speed * 1.4).sin() * if active { 0.08 } else { 0.035 };
    let r = radius * if hovered { 1.06 } else { 1.0 } * pulse;

    // Gemini / Apple Siri / ChatGPT-inspired aurora palette
    let (c1, c2, c3) = if conn == ConnState::Disconnected {
        (
            Color32::from_rgb(0xEF, 0x44, 0x44),
            Color32::from_rgb(0xF5, 0x9E, 0x0B),
            Color32::from_rgb(0x99, 0x1B, 0x1B),
        )
    } else if voice == VoiceUiState::Recording {
        (
            Color32::from_rgb(0x10, 0xB9, 0x81),
            Color32::from_rgb(0x06, 0xB6, 0xD4),
            Color32::from_rgb(0x34, 0xD3, 0x99),
        )
    } else if busy || voice == VoiceUiState::Transcribing {
        (
            Color32::from_rgb(0x4F, 0x8E, 0xFF), // Gemini blue
            Color32::from_rgb(0xA8, 0x55, 0xF7), // Siri violet
            Color32::from_rgb(0xEC, 0x48, 0x99), // Siri magenta
        )
    } else {
        (
            Color32::from_rgb(0x38, 0xBD, 0xF8), // Cyan
            Color32::from_rgb(0x63, 0x66, 0xF1), // Indigo
            Color32::from_rgb(0xA8, 0x55, 0xF7), // Violet
        )
    };

    // Soft outer breathing aura
    painter.circle_filled(center, r * 1.32, c1.gamma_multiply(0.10));
    painter.circle_filled(center, r * 1.15, c2.gamma_multiply(0.18));

    // Dark obsidian glass sphere base
    painter.circle_filled(center, r, Color32::from_rgba_unmultiplied(0x0B, 0x0F, 0x1A, 245));

    // 3 orbiting fluid plasma blobs inside the sphere (Siri/Gemini fluid energy look)
    let blobs = [
        (0.0_f32, 0.34_f32, 0.62_f32, c1),
        (2.094_f32, 0.36_f32, 0.58_f32, c2),
        (4.188_f32, 0.32_f32, 0.54_f32, c3),
    ];
    for (phase, orbit_frac, blob_frac, col) in blobs {
        let ang = t * speed + phase;
        let ox = ang.cos() * r * orbit_frac;
        let oy = (ang * 1.25).sin() * r * orbit_frac;
        let pos = egui::pos2(center.x + ox, center.y + oy);
        painter.circle_filled(pos, r * blob_frac, col.gamma_multiply(0.46));
    }

    // Bright luminous inner core
    painter.circle_filled(
        center,
        r * 0.42,
        Color32::from_rgba_unmultiplied(255, 255, 255, if active { 115 } else { 75 }),
    );

    // Specular glass highlight (top-left)
    painter.circle_filled(
        egui::pos2(center.x - r * 0.28, center.y - r * 0.30),
        r * 0.22,
        Color32::from_rgba_unmultiplied(255, 255, 255, 95),
    );

    // Rotating luminous rim ring
    let segs = 28;
    let ring_r = r * 0.98;
    for i in 0..segs {
        let a0 = t * (speed * 1.1) + (i as f32 / segs as f32) * std::f32::consts::TAU;
        let a1 = a0 + (std::f32::consts::TAU / segs as f32) * 0.92;
        let p0 = egui::pos2(center.x + a0.cos() * ring_r, center.y + a0.sin() * ring_r);
        let p1 = egui::pos2(center.x + a1.cos() * ring_r, center.y + a1.sin() * ring_r);
        let col = match i % 3 {
            0 => c1,
            1 => c2,
            _ => c3,
        };
        painter.line_segment([p0, p1], Stroke::new(if active { 2.4 } else { 1.6 }, col.gamma_multiply(0.85)));
    }
}

fn banner(ui: &mut egui::Ui, bg: Color32, fg: Color32, msg: &str) {
    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, fg))
        .corner_radius(CornerRadius::same(6))
        .inner_margin(Margin::symmetric(10, 6))
        .show(ui, |ui| {
            ui.label(RichText::new(msg).small().color(fg));
        });
}

fn pill(ui: &mut egui::Ui, bg: Color32, fg: Color32, text: &str) {
    Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, fg.gamma_multiply(0.38)))
        .corner_radius(CornerRadius::same(99))
        .inner_margin(Margin::symmetric(10, 4))
        .show(ui, |ui| {
            ui.label(RichText::new(text).small().strong().color(fg));
        });
}

fn stat_card(ui: &mut egui::Ui, label: &str, value: &str, color: Color32) {
    Frame::new()
        .fill(BG_SURFACE)
        .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::symmetric(14, 10))
        .show(ui, |ui| {
            ui.vertical(|ui| {
                ui.label(RichText::new(label).small().color(TEXT_MUTED));
                ui.label(RichText::new(value).size(17.0).strong().monospace().color(color));
            });
        });
}

fn nav_pill_y(top: f32, index: f32, row_h: f32, row_gap: f32) -> f32 {
    top + index * (row_h + row_gap)
}

fn render_model_endpoint_card(
    ui: &mut egui::Ui,
    title: &str,
    cfg: &mut ModelEndpointConfig,
    test_status: Option<&String>,
) -> Option<(String, ModelEndpointConfig)> {
    let mut trigger_test = None;
    Frame::new()
        .fill(BG_SURFACE)
        .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::same(12))
        .show(ui, |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new(title).strong().size(14.0));
                if let Some(status) = test_status {
                    let is_err = status.starts_with("ERR");
                    pill(
                        ui,
                        if is_err { BG_RED_TINT } else { BG_EMERALD_TINT },
                        if is_err { ACCENT_RED } else { ACCENT_EMERALD },
                        status,
                    );
                }
            });
            ui.add_space(6.0);
            egui::Grid::new(format!("model_grid_{}", cfg.id))
                .num_columns(2)
                .spacing([12.0, 6.0])
                .show(ui, |ui| {
                    ui.label(RichText::new("Provider").small().color(TEXT_MUTED));
                    egui::ComboBox::from_id_salt(format!("prov_{}", cfg.id))
                        .selected_text(cfg.kind.label())
                        .show_ui(ui, |ui| {
                            for kind in [
                                ProviderKind::ModalQwen,
                                ProviderKind::Gemini,
                                ProviderKind::OpenAiCompat,
                            ] {
                                if ui.selectable_value(&mut cfg.kind, kind, kind.label()).changed()
                                    && cfg.base_url.trim().is_empty()
                                {
                                    cfg.base_url = kind.default_base_url().to_string();
                                }
                            }
                        });
                    ui.end_row();

                    ui.label(RichText::new("Base URL").small().color(TEXT_MUTED));
                    ui.add(
                        egui::TextEdit::singleline(&mut cfg.base_url)
                            .desired_width(360.0)
                            .hint_text("https://... (or http://localhost:...)"),
                    );
                    ui.end_row();

                    ui.label(RichText::new("Model ID").small().color(TEXT_MUTED));
                    ui.add(
                        egui::TextEdit::singleline(&mut cfg.model)
                            .desired_width(360.0)
                            .hint_text("e.g. qwen4-35b-a3b / gemini-3-flash-preview"),
                    );
                    ui.end_row();

                    ui.label(RichText::new("API Key").small().color(TEXT_MUTED));
                    ui.add(
                        egui::TextEdit::singleline(&mut cfg.api_key)
                            .password(true)
                            .desired_width(360.0)
                            .hint_text("Masked & encrypted in vault"),
                    );
                    ui.end_row();

                    if cfg.kind == ProviderKind::ModalQwen {
                        ui.label(RichText::new("Modal Key ID").small().color(TEXT_MUTED));
                        ui.add(
                            egui::TextEdit::singleline(&mut cfg.proxy_token_id)
                                .password(true)
                                .desired_width(360.0)
                                .hint_text("Optional Modal-Key"),
                        );
                        ui.end_row();

                        ui.label(RichText::new("Modal Secret").small().color(TEXT_MUTED));
                        ui.add(
                            egui::TextEdit::singleline(&mut cfg.proxy_token_secret)
                                .password(true)
                                .desired_width(360.0)
                                .hint_text("Optional Modal-Secret"),
                        );
                        ui.end_row();
                    }
                });
            if !cfg.base_url.trim().is_empty() {
                if let Err(err) = validate_model_url(&cfg.base_url) {
                    ui.add_space(4.0);
                    banner(ui, BG_RED_TINT, ACCENT_RED, &err.to_string());
                }
            }
            ui.add_space(6.0);
            if ui.button("Test Connection").clicked() {
                trigger_test = Some((cfg.id.clone(), cfg.clone()));
            }
        });
    trigger_test
}

fn kv_row(ui: &mut egui::Ui, key: &str, val: &str) {
    ui.label(RichText::new(key).small().strong().color(TEXT_MUTED));
    ui.label(RichText::new(val).small().monospace().color(TEXT_PRIMARY));
    ui.end_row();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_state_has_phase2_and_phase3_defaults() {
        let st = ParadoxAppState::new_default();
        assert!(!st.orb_mode);
        assert!(st.cursor_overlay_enabled);
        assert!(st.auto_speak);
        assert!(!st.always_on_mic);
        assert_eq!(st.voice_state, VoiceUiState::Idle);
        assert_eq!(st.voice_lang, "en-IN");
        assert!(st.overlay_hidden_since.is_none());
        assert!(!st.ptt_key_held);
    }

    #[test]
    fn truncate_caption_collapses_whitespace_and_ellipsizes() {
        assert_eq!(truncate_caption("hello\n  world", 20), "hello world");
        let long = "abcdefghijklmnopqrstuvwxyz";
        let truncated = truncate_caption(long, 10);
        assert_eq!(truncated.chars().count(), 10);
        assert!(truncated.ends_with('…'));
    }

    #[test]
    fn nav_pill_y_uses_exact_row_stride() {
        assert_eq!(nav_pill_y(100.0, 0.0, 34.0, 4.0), 100.0);
        assert_eq!(nav_pill_y(100.0, 1.0, 34.0, 4.0), 138.0);
        assert_eq!(nav_pill_y(100.0, 2.0, 34.0, 4.0), 176.0);
    }

    #[test]
    fn voice_mic_button_builds_all_states_without_panic() {
        for state in [
            VoiceUiState::Idle,
            VoiceUiState::Recording,
            VoiceUiState::Transcribing,
            VoiceUiState::Speaking,
            VoiceUiState::Error,
        ] {
            let _ = voice_mic_button(state, 1.25);
        }
    }

    #[test]
    fn local_first_defaults_remote_toggle_and_url_validation() {
        let mut st = ParadoxAppState::new_default();
        assert!(!st.remote_plugin_enabled);
        assert_eq!(st.policy_mode, CommandPolicyMode::AutonomousSafe);
        assert!(!st.model_vault_unlocked);
        assert_eq!(st.tinyasr_pack, TinyAsrPack::Auto);
        assert!(!st.tinyasr_installing);

        // Configure local state, toggle remote ON then OFF, verify local state stays untouched.
        st.model_vault_cfg.fast.base_url = "https://example.modal.direct".into();
        st.model_vault_cfg.fast.model = "qwen4-35b-a3b".into();
        st.model_vault_unlocked = true;
        st.policy_mode = CommandPolicyMode::ConfirmMutating;
        st.set_remote_plugin_enabled_local(true);
        assert!(st.remote_plugin_enabled);
        st.set_remote_plugin_enabled_local(false);
        assert!(!st.remote_plugin_enabled);
        assert!(st.model_vault_unlocked);
        assert_eq!(st.policy_mode, CommandPolicyMode::ConfirmMutating);
        assert_eq!(st.model_vault_cfg.fast.model, "qwen4-35b-a3b");

        // Invalid non-HTTPS remote URL must be refused before save.
        st.model_vault_cfg.fast.base_url = "http://evil.example/v1".into();
        assert!(st.validate_models_before_save().is_err());
    }
}
