//! Full-Rust `eframe`/`egui` desktop companion UI for PARADOX.

use std::collections::VecDeque;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use egui::{Align, Color32, CornerRadius, Frame, Key, Layout, Margin, RichText, ScrollArea, Stroke};
use paradox_node::{
    default_vault_path, is_insecure_loopback_url, validate_transport_url, ApprovalRequest,
    NodeEvent, NodeProfile, PairedDevice, ServerKeyInfo, TotpSetupResponse,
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
const DOUBLE_ESC_WINDOW: Duration = Duration::from_millis(450);
const WINDOW_RESTORE_SAFETY_TIMEOUT: Duration = Duration::from_secs(4);
const PTT_HOLD_THRESHOLD: Duration = Duration::from_millis(350);
const ORB_SIZE: egui::Vec2 = egui::vec2(580.0, 108.0);
const ORB_MIN_SIZE: egui::Vec2 = egui::vec2(420.0, 96.0);
const DECK_SIZE: egui::Vec2 = egui::vec2(980.0, 680.0);
const DECK_MIN_SIZE: egui::Vec2 = egui::vec2(720.0, 520.0);
const DEFAULT_VOICE_LANG: &str = "en-IN";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AuthTab {
    SignIn,
    Bootstrap,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DeckTab {
    Deck,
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

    // Fluid spring animation state (critically damped, zero idle CPU)
    nav_indicator_idx: SpringValue,
    approval_anim: SpringValue,
    orb_anim: SpringValue,

    // Phase 2 & 3: Floating Chat Bar, Cursor Overlay, Auto-Hide & Always-On Voice
    orb_mode: bool,
    cursor_overlay_enabled: bool,
    auto_speak: bool,
    always_on_mic: bool,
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
            server_url: "http://127.0.0.1:8787".to_string(),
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

            nav_indicator_idx: SpringValue::ui_default(0.0),
            approval_anim: SpringValue::new(0.0, 1.0, 0.24),
            orb_anim: SpringValue::new(0.0, 1.0, 0.26),

            orb_mode: false,
            cursor_overlay_enabled: true,
            auto_speak: true,
            always_on_mic: true,
            capture_exclusion_attempts: 0,
            capture_excluded: false,
            voice_state: VoiceUiState::Idle,
            voice_lang: DEFAULT_VOICE_LANG.to_string(),
            audio_status: "Ready".to_string(),
            last_caption: "Auto-mic ON — talk or type".to_string(),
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
        Self {
            state: ParadoxAppState::new_default(),
            overlay,
            worker,
            last_frame_at: None,
        }
    }

    fn set_orb_mode(&mut self, ctx: &egui::Context, enabled: bool) {
        self.state.orb_mode = enabled;
        if enabled {
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(ORB_MIN_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(ORB_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::WindowLevel(
                egui::WindowLevel::AlwaysOnTop,
            ));
        } else {
            ctx.send_viewport_cmd(egui::ViewportCommand::WindowLevel(
                egui::WindowLevel::Normal,
            ));
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(DECK_MIN_SIZE));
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
        if self.state.profile.is_none() || self.state.pending_approval.is_some() {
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
                UiEvent::ChatReplyResult(res) => match res {
                    Ok(reply) => {
                        self.state.last_caption = reply.clone();
                        self.state.push_log(LogLevel::Success, "CHAT", reply);
                    }
                    Err(e) => self.state.push_log(LogLevel::Error, "CHAT", e),
                },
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
        // Double-Escape triggers global barge-in STOP when signed in;
        // a single Escape while recording cancels the active voice clip immediately.
        if self.state.profile.is_some() {
            if self.state.voice_state == VoiceUiState::Recording {
                self.worker.send(UiCommand::CancelVoiceRecord);
            }
            let now = Instant::now();
            if let Some(prev) = self.state.last_escape_at {
                if now.duration_since(prev) <= DOUBLE_ESC_WINDOW {
                    self.state.last_escape_at = None;
                    self.worker.send(UiCommand::SendBargeIn {
                        reason: "double_escape".into(),
                    });
                    return;
                }
            }
            self.state.last_escape_at = Some(now);
        }
    }

    fn render_login(&mut self, ctx: &egui::Context) {
        egui::CentralPanel::default()
            .frame(Frame::central_panel(&ctx.style()).fill(BG_OBSIDIAN))
            .show(ctx, |ui| {
                ScrollArea::vertical().show(ui, |ui| {
                    ui.add_space(24.0);
                    ui.vertical_centered(|ui| {
                        ui.label(
                            RichText::new("Paradox")
                                .size(30.0)
                                .strong()
                                .color(TEXT_PRIMARY),
                        );
                        ui.add_space(2.0);
                        ui.label(
                            RichText::new("End-to-end encrypted desktop companion · pnp/1")
                                .size(13.0)
                                .color(TEXT_MUTED),
                        );
                    });
                    ui.add_space(20.0);

                    let card_width = 520.0_f32.min(ui.available_width() - 32.0);
                    ui.vertical_centered(|ui| {
                        Frame::group(ui.style())
                            .fill(BG_SURFACE)
                            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                            .corner_radius(CornerRadius::same(12))
                            .inner_margin(Margin::same(20))
                            .show(ui, |ui| {
                                ui.set_width(card_width);
                                ui.set_max_width(card_width);

                                // Server URL + TLS indicator
                                ui.label(RichText::new("Server URL").strong().size(13.0));
                                ui.horizontal(|ui| {
                                    ui.add(
                                        egui::TextEdit::singleline(&mut self.state.server_url)
                                            .desired_width(card_width - 140.0)
                                            .hint_text("https://paradox.example.com"),
                                    );
                                    if ui
                                        .add_enabled(
                                            !self.state.auth_busy,
                                            egui::Button::new("Fetch Key"),
                                        )
                                        .clicked()
                                    {
                                        self.state.auth_busy = true;
                                        self.state.auth_error = None;
                                        self.worker.send(UiCommand::FetchServerKey {
                                            url: self.state.server_url.trim().to_string(),
                                        });
                                    }
                                });

                                let url_valid = validate_transport_url(&self.state.server_url);
                                match url_valid {
                                    Ok(_) if is_insecure_loopback_url(&self.state.server_url) => {
                                        banner(
                                            ui,
                                            BG_AMBER_TINT,
                                            ACCENT_AMBER,
                                            "⚠ Loopback plaintext HTTP/WS allowed for local dev only. Use HTTPS/WSS for remote hosts.",
                                        );
                                    }
                                    Ok(_) => {
                                        banner(
                                            ui,
                                            BG_EMERALD_TINT,
                                            ACCENT_EMERALD,
                                            "🔒 TLS transport enforced (HTTPS / WSS + pnp/1 E2EE).",
                                        );
                                    }
                                    Err(err) => {
                                        banner(ui, BG_RED_TINT, ACCENT_RED, &format!("⛔ {err}"));
                                    }
                                }

                                // Server Ed25519 Fingerprint Pinning Box
                                if let Some(key) = &self.state.server_key {
                                    ui.add_space(6.0);
                                    Frame::new()
                                        .fill(BG_ELEVATED)
                                        .stroke(Stroke::new(
                                            1.0_f32,
                                            if self.state.pinned_key_conflict.is_some() {
                                                ACCENT_RED
                                            } else {
                                                ACCENT_CYAN
                                            },
                                        ))
                                        .corner_radius(CornerRadius::same(8))
                                        .inner_margin(Margin::same(10))
                                        .show(ui, |ui| {
                                            ui.label(
                                                RichText::new(format!(
                                                    "Server Ed25519 Fingerprint ({})",
                                                    key.protocol
                                                ))
                                                .small()
                                                .color(TEXT_MUTED),
                                            );
                                            ui.label(
                                                RichText::new(&key.fingerprint)
                                                    .monospace()
                                                    .size(11.5)
                                                    .color(ACCENT_CYAN),
                                            );
                                            ui.checkbox(
                                                &mut self.state.fingerprint_trusted,
                                                "I verify and pin this server Ed25519 fingerprint",
                                            );
                                        });
                                }

                                if let Some(conflict) = &self.state.pinned_key_conflict {
                                    banner(
                                        ui,
                                        BG_RED_TINT,
                                        ACCENT_RED,
                                        &format!("⛔ KEY MISMATCH — BLOCKED: {conflict}"),
                                    );
                                }

                                ui.add_space(8.0);
                                ui.separator();

                                // Sign In / First-Run Bootstrap toggle
                                ui.horizontal(|ui| {
                                    ui.selectable_value(
                                        &mut self.state.auth_tab,
                                        AuthTab::SignIn,
                                        "Sign In",
                                    );
                                    ui.selectable_value(
                                        &mut self.state.auth_tab,
                                        AuthTab::Bootstrap,
                                        "First-Run Bootstrap",
                                    );
                                });

                                ui.label("Username");
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.state.username)
                                        .desired_width(f32::INFINITY),
                                );

                                ui.label("Password");
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.state.password)
                                        .password(true)
                                        .desired_width(f32::INFINITY),
                                );

                                if self.state.auth_tab == AuthTab::SignIn {
                                    ui.label("TOTP Code (optional unless 2FA enabled)");
                                    ui.add(
                                        egui::TextEdit::singleline(&mut self.state.totp_code)
                                            .desired_width(160.0)
                                            .hint_text("123456"),
                                    );
                                }

                                ui.label("Device Name");
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.state.device_name)
                                        .desired_width(f32::INFINITY),
                                );

                                ui.label("Vault Passphrase (Argon2id + ChaCha20-Poly1305)");
                                ui.add(
                                    egui::TextEdit::singleline(&mut self.state.vault_passphrase)
                                        .password(true)
                                        .desired_width(f32::INFINITY),
                                );
                                ui.label(
                                    RichText::new(format!(
                                        "Vault: {}",
                                        self.state.vault_path.display()
                                    ))
                                    .small()
                                    .color(TEXT_MUTED),
                                );

                                if let Some(err) = &self.state.auth_error {
                                    banner(ui, BG_RED_TINT, ACCENT_RED, err);
                                }

                                ui.add_space(6.0);
                                let can_submit = !self.state.auth_busy
                                    && validate_transport_url(&self.state.server_url).is_ok()
                                    && self.state.pinned_key_conflict.is_none()
                                    && self.state.server_key.is_some()
                                    && self.state.fingerprint_trusted
                                    && !self.state.username.trim().is_empty()
                                    && !self.state.password.is_empty()
                                    && !self.state.vault_passphrase.is_empty();

                                ui.horizontal(|ui| {
                                    let btn_label = if self.state.auth_tab == AuthTab::Bootstrap {
                                        "Bootstrap, Pair & Connect"
                                    } else {
                                        "Sign In, Pair & Connect"
                                    };
                                    let primary = egui::Button::new(
                                        RichText::new(btn_label).strong().color(BG_OBSIDIAN),
                                    )
                                    .fill(if can_submit { ACCENT_CYAN } else { BG_ELEVATED });
                                    if ui.add_enabled(can_submit, primary).clicked() {
                                        if let Some(key) = &self.state.server_key {
                                            self.state.auth_busy = true;
                                            self.state.auth_error = None;
                                            self.worker.send(UiCommand::Authenticate {
                                                url: self.state.server_url.trim().to_string(),
                                                username: self.state.username.trim().to_string(),
                                                password: self.state.password.clone(),
                                                totp_code: self.state.totp_code.trim().to_string(),
                                                vault_passphrase: self
                                                    .state
                                                    .vault_passphrase
                                                    .clone(),
                                                vault_path: self.state.vault_path.clone(),
                                                bootstrap: self.state.auth_tab
                                                    == AuthTab::Bootstrap,
                                                pinned_pub_b64: key.server_ed25519_pub_b64.clone(),
                                                expected_fingerprint: key.fingerprint.clone(),
                                                device_name: self
                                                    .state
                                                    .device_name
                                                    .trim()
                                                    .to_string(),
                                            });
                                        }
                                    }

                                    // Quick unlock saved vault flow when vault file exists on disk.
                                    if self.state.vault_path.exists() {
                                        let can_unlock = !self.state.auth_busy
                                            && !self.state.vault_passphrase.is_empty();
                                        if ui
                                            .add_enabled(
                                                can_unlock,
                                                egui::Button::new("Unlock Saved Vault"),
                                            )
                                            .clicked()
                                        {
                                            self.state.auth_busy = true;
                                            self.state.auth_error = None;
                                            self.worker.send(UiCommand::UnlockVault {
                                                vault_path: self.state.vault_path.clone(),
                                                passphrase: self.state.vault_passphrase.clone(),
                                            });
                                        }
                                    }
                                });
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
                    // E2EE pnp/1 status pill
                    let (badge_bg, badge_fg, badge_text) = match self.state.conn_state {
                        ConnState::Connected => (BG_EMERALD_TINT, ACCENT_EMERALD, "Protected · pnp/1"),
                        ConnState::Connecting => (BG_AMBER_TINT, ACCENT_AMBER, "Connecting…"),
                        ConnState::Disconnected => (BG_RED_TINT, ACCENT_RED, "Disconnected"),
                    };
                    pill(ui, badge_bg, badge_fg, badge_text);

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

        // Side navigation rail with animated spring active indicator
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
                    (DeckTab::Devices, "Devices"),
                    (DeckTab::Security, "Security"),
                ];
                let row_h = 34.0_f32;
                let row_gap = 4.0_f32;
                let first_rect = ui.cursor();
                let indicator_y =
                    first_rect.top() + self.state.nav_indicator_idx.value() * (row_h + row_gap);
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
                    let txt_color = if selected {
                        TEXT_PRIMARY
                    } else if resp.hovered() {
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
                        }
                    }
                    ui.add_space(row_gap);
                }
            });

        // Active tab body
        egui::CentralPanel::default()
            .frame(Frame::central_panel(&ctx.style()).fill(BG_OBSIDIAN))
            .show(ctx, |ui| match self.state.deck_tab {
                DeckTab::Deck => self.render_deck_tab(ui),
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

            ui.label(
                RichText::new(format!("Voice · {}", self.state.audio_status))
                    .small()
                    .color(TEXT_MUTED),
            );
        });

        ui.add_space(10.0);

        // Quick prompt / command bar with voice button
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
                    let input_w = (ui.available_width() - 190.0).max(160.0);
                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut self.state.prompt_input)
                            .desired_width(input_w)
                            .hint_text("Message Paradox…"),
                    );
                    let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    let send_clicked = ui.button("Send").clicked();
                    if (enter || send_clicked) && !self.state.prompt_input.trim().is_empty() {
                        let msg = std::mem::take(&mut self.state.prompt_input);
                        self.state
                            .push_log(LogLevel::Info, "You", msg.clone());
                        self.worker.send(UiCommand::SendChat { message: msg });
                    }
                    let mic_btn = voice_mic_button(self.state.voice_state, ui.input(|i| i.time));
                    if ui.add(mic_btn).clicked() {
                        self.toggle_voice_record();
                    }
                });
            });

        ui.add_space(10.0);
        ui.label(RichText::new("Activity").strong());
        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(12))
            .inner_margin(Margin::same(12))
            .show(ui, |ui| {
                ScrollArea::vertical()
                    .stick_to_bottom(true)
                    .max_height(ui.available_height())
                    .show(ui, |ui| {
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
                                ui.label(RichText::new(&entry.text).size(12.5).color(TEXT_PRIMARY));
                            });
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

    fn render_security_tab(&mut self, ui: &mut egui::Ui) {
        ui.heading("Security & Identity");
        ui.add_space(6.0);

        if let Some(p) = &self.state.profile {
            Frame::new()
                .fill(BG_SURFACE)
                .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                .corner_radius(CornerRadius::same(8))
                .inner_margin(Margin::same(14))
                .show(ui, |ui| {
                    kv_row(ui, "Server URL", &p.server_url);
                    kv_row(ui, "Username", &p.username);
                    kv_row(ui, "Device ID", &p.device_id);
                    kv_row(ui, "Device Name", &p.device_name);
                    kv_row(ui, "Pinned Server FP", &p.server_fingerprint);
                    kv_row(
                        ui,
                        "Vault Path",
                        &self.state.vault_path.display().to_string(),
                    );
                    kv_row(ui, "Protocol", "pnp/1 (Ed25519 + X25519 + ChaCha20-Poly1305)");
                    kv_row(ui, "Heartbeat", &format!("{} ms", self.state.heartbeat_ms));
                });
        }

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

        ui.add_space(12.0);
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
    }

    fn render_orb(&mut self, ctx: &egui::Context) {
        let border_color = match self.state.conn_state {
            ConnState::Connected => Color32::from_rgba_unmultiplied(0x3B, 0x93, 0xFF, 110),
            ConnState::Connecting => ACCENT_AMBER.gamma_multiply(0.65),
            ConnState::Disconnected => ACCENT_RED.gamma_multiply(0.65),
        };
        egui::CentralPanel::default()
            .frame(
                Frame::new()
                    .fill(Color32::from_rgba_unmultiplied(0x11, 0x15, 0x1D, 242))
                    .stroke(Stroke::new(1.0_f32, border_color))
                    .corner_radius(CornerRadius::same(16))
                    .inner_margin(Margin::symmetric(14, 9)),
            )
            .show(ctx, |ui| {
                // Row 1: Calm status halo + Paradox + Live/Paused + Cursor + Auto-mic + Expand
                ui.horizontal(|ui| {
                    let dot_color = match self.state.conn_state {
                        ConnState::Connected => ACCENT_EMERALD,
                        ConnState::Connecting => ACCENT_AMBER,
                        ConnState::Disconnected => ACCENT_RED,
                    };
                    let (dot_rect, _) =
                        ui.allocate_exact_size(egui::vec2(12.0, 12.0), egui::Sense::hover());
                    ui.painter()
                        .circle_filled(dot_rect.center(), 6.0, dot_color.gamma_multiply(0.24));
                    ui.painter()
                        .circle_filled(dot_rect.center(), 3.6, dot_color);
                    ui.label(
                        RichText::new("Paradox")
                            .strong()
                            .size(13.5)
                            .color(TEXT_PRIMARY),
                    );
                    let live_txt = if self.state.streaming { "Live" } else { "Paused" };
                    let live_btn = egui::Button::new(
                        RichText::new(live_txt)
                            .small()
                            .strong()
                            .color(if self.state.streaming { ACCENT_EMERALD } else { TEXT_MUTED }),
                    )
                    .fill(if self.state.streaming { BG_EMERALD_TINT } else { BG_ELEVATED })
                    .corner_radius(CornerRadius::same(99));
                    if ui.add(live_btn).clicked() {
                        self.state.streaming = !self.state.streaming;
                        self.worker.send(UiCommand::SetStreaming {
                            enabled: self.state.streaming,
                        });
                    }
                    let cur_btn = egui::Button::new(
                        RichText::new("Cursor")
                            .small()
                            .color(if self.state.cursor_overlay_enabled { ACCENT_CYAN } else { TEXT_MUTED }),
                    )
                    .fill(if self.state.cursor_overlay_enabled { BG_CYAN_TINT } else { BG_ELEVATED })
                    .corner_radius(CornerRadius::same(99));
                    if ui.add(cur_btn).clicked() {
                        self.toggle_cursor_overlay();
                    }
                    let auto_mic_txt = if self.state.always_on_mic {
                        "Auto-mic"
                    } else {
                        "Mic off"
                    };
                    let auto_mic_btn = egui::Button::new(
                        RichText::new(auto_mic_txt)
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
                    if ui.add(auto_mic_btn).clicked() {
                        self.toggle_always_on_mic();
                    }
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui.button(RichText::new("Expand").small()).clicked() {
                            self.set_orb_mode(ctx, false);
                        }
                    });
                });

                ui.add_space(6.0);

                // Row 2: Inline fluid chat bar + Send + Mic + Stop
                ui.horizontal(|ui| {
                    let input_w = (ui.available_width() - 224.0).max(150.0);
                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut self.state.prompt_input)
                            .desired_width(input_w)
                            .hint_text("Ask or give a command…"),
                    );
                    let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    let send_btn = egui::Button::new(
                        RichText::new("Send").strong().color(Color32::WHITE),
                    )
                    .fill(ACCENT_CYAN)
                    .corner_radius(CornerRadius::same(8))
                    .min_size(egui::vec2(54.0, 27.0));
                    let send_clicked = ui.add(send_btn).clicked();
                    if (enter || send_clicked) && !self.state.prompt_input.trim().is_empty() {
                        let msg = std::mem::take(&mut self.state.prompt_input);
                        self.state.last_caption = msg.clone();
                        self.state.push_log(LogLevel::Info, "You", msg.clone());
                        self.worker.send(UiCommand::SendChat { message: msg });
                    }
                    let mic_btn =
                        voice_mic_button_sized(self.state.voice_state, ui.input(|i| i.time), [82.0, 27.0]);
                    if ui.add(mic_btn).clicked() {
                        self.toggle_voice_record();
                    }
                    let stop_btn = egui::Button::new(
                        RichText::new("Stop").strong().color(ACCENT_RED),
                    )
                    .fill(BG_RED_TINT)
                    .stroke(Stroke::new(1.0_f32, ACCENT_RED.gamma_multiply(0.5)))
                    .corner_radius(CornerRadius::same(8))
                    .min_size(egui::vec2(54.0, 27.0));
                    if ui.add(stop_btn).clicked() {
                        self.worker.send(UiCommand::SendBargeIn {
                            reason: "orb_stop_button".into(),
                        });
                    }
                });

                ui.add_space(5.0);

                // Row 3: Single-line calm status / transcript + stream efficiency
                let caption = truncate_caption(&self.state.last_caption, 66);
                let tele = match self.state.rtt_ms {
                    Some(ms) => format!("{ms:.0} ms · {:.0}% saved · {caption}", self.state.byte_savings_pct),
                    None => caption,
                };
                ui.label(
                    RichText::new(truncate_caption(&tele, 78))
                        .small()
                        .color(TEXT_MUTED),
                );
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
            DeckTab::Devices => 1.0,
            DeckTab::Security => 2.0,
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

        if self.state.profile.is_none() {
            self.render_login(ctx);
        } else if self.state.orb_mode {
            self.render_orb(ctx);
        } else {
            self.render_control_deck(ctx);
        }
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

fn kv_row(ui: &mut egui::Ui, key: &str, val: &str) {
    ui.horizontal_wrapped(|ui| {
        ui.label(RichText::new(format!("{key}:")).strong().color(TEXT_MUTED));
        ui.label(RichText::new(val).monospace().color(TEXT_PRIMARY));
    });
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
        assert!(st.always_on_mic);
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
}
