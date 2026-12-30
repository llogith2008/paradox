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

use crate::theme::{
    self, ACCENT_AMBER, ACCENT_CYAN, ACCENT_EMERALD, ACCENT_RED, BG_AMBER_TINT, BG_CYAN_TINT,
    BG_ELEVATED, BG_EMERALD_TINT, BG_OBSIDIAN, BG_RED_TINT, BG_SURFACE, BORDER_SLATE, TEXT_MUTED,
    TEXT_PRIMARY,
};
use crate::worker::{UiCommand, UiEvent, WorkerHandle};

const MAX_LOG_ENTRIES: usize = 200;
const DOUBLE_ESC_WINDOW: Duration = Duration::from_millis(450);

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
            streaming: false,
            frames_sent: 0,
            frames_skipped: 0,
            byte_savings_pct: 0.0,
            last_change_pct: 0.0,
            target_local: false,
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

/// Top-level `eframe::App` wrapping [`ParadoxAppState`] and [`WorkerHandle`].
pub struct ParadoxApp {
    state: ParadoxAppState,
    worker: WorkerHandle,
}

impl ParadoxApp {
    pub fn new(cc: &eframe::CreationContext<'_>) -> Self {
        theme::apply_theme(&cc.egui_ctx);
        let worker = WorkerHandle::spawn(cc.egui_ctx.clone());
        Self {
            state: ParadoxAppState::new_default(),
            worker,
        }
    }

    fn drain_events(&mut self) {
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
                        if !skipped {
                            self.state.push_log(
                                LogLevel::Info,
                                "DELTA",
                                format!(
                                    "Sent {} B (saved {:.1}%, Δ {:.2}%)",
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
                        self.state.push_log(
                            LogLevel::Warn,
                            "STOP",
                            format!("Barge-in triggered: {reason}"),
                        );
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
                UiEvent::ChatReply(res) => match res {
                    Ok(reply) => self.state.push_log(LogLevel::Success, "CHAT", reply),
                    Err(e) => self.state.push_log(LogLevel::Error, "CHAT", e),
                },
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
                    self.state.profile = None;
                    self.state.conn_state = ConnState::Disconnected;
                    self.state.pending_approval = None;
                    self.state.devices.clear();
                    self.state.totp_setup = None;
                    self.state.streaming = false;
                    self.state.rtt_ms = None;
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
        // Double-Escape triggers global barge-in STOP when signed in.
        if self.state.profile.is_some() {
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
                            RichText::new("PARADOX")
                                .size(30.0)
                                .strong()
                                .color(ACCENT_CYAN),
                        );
                        ui.label(
                            RichText::new("Zero-Trust Encrypted Desktop Companion (pnp/1)")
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
                    // E2EE pnp/1 lock badge
                    let (badge_bg, badge_fg, badge_text) = match self.state.conn_state {
                        ConnState::Connected => (BG_EMERALD_TINT, ACCENT_EMERALD, "🔒 E2EE pnp/1"),
                        ConnState::Connecting => (BG_AMBER_TINT, ACCENT_AMBER, "◐ Handshaking..."),
                        ConnState::Disconnected => (BG_RED_TINT, ACCENT_RED, "○ Disconnected"),
                    };
                    pill(ui, badge_bg, badge_fg, badge_text);

                    if let Some(rtt) = self.state.rtt_ms {
                        ui.label(
                            RichText::new(format!("RTT {rtt:.0} ms"))
                                .monospace()
                                .color(TEXT_MUTED),
                        );
                    }
                    ui.label(
                        RichText::new(format!(
                            "Saved {:.1}%",
                            self.state.byte_savings_pct
                        ))
                        .monospace()
                        .color(ACCENT_CYAN),
                    );

                    ui.separator();

                    // Target Toggle: This PC vs Cloud VM
                    let pc_btn = egui::Button::new(
                        RichText::new("This PC").color(if self.state.target_local {
                            BG_OBSIDIAN
                        } else {
                            TEXT_PRIMARY
                        }),
                    )
                    .fill(if self.state.target_local {
                        ACCENT_CYAN
                    } else {
                        BG_ELEVATED
                    });
                    if ui.add(pc_btn).clicked() {
                        self.worker.send(UiCommand::SetTarget {
                            target: "local".into(),
                        });
                    }
                    let cloud_btn = egui::Button::new(
                        RichText::new("Cloud VM").color(if !self.state.target_local {
                            BG_OBSIDIAN
                        } else {
                            TEXT_PRIMARY
                        }),
                    )
                    .fill(if !self.state.target_local {
                        ACCENT_CYAN
                    } else {
                        BG_ELEVATED
                    });
                    if ui.add(cloud_btn).clicked() {
                        self.worker.send(UiCommand::SetTarget {
                            target: "cloud".into(),
                        });
                    }

                    // Right-aligned STOP / Esc×2 button
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        let stop_btn = egui::Button::new(
                            RichText::new("STOP / Esc×2").strong().color(Color32::WHITE),
                        )
                        .fill(ACCENT_RED);
                        if ui.add(stop_btn).clicked() {
                            self.worker.send(UiCommand::SendBargeIn {
                                reason: "ui_stop_button".into(),
                            });
                        }
                    });
                });
            });

        // Side navigation rail
        egui::SidePanel::left("nav_rail")
            .resizable(false)
            .exact_width(148.0)
            .frame(
                Frame::new()
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
                    .inner_margin(Margin::same(10)),
            )
            .show(ctx, |ui| {
                ui.label(RichText::new("PARADOX").strong().size(18.0).color(ACCENT_CYAN));
                if let Some(p) = &self.state.profile {
                    ui.label(RichText::new(&p.device_name).small().color(TEXT_MUTED));
                }
                ui.add_space(12.0);
                for (tab, label) in [
                    (DeckTab::Deck, "Deck"),
                    (DeckTab::Devices, "Devices"),
                    (DeckTab::Security, "Security"),
                ] {
                    let selected = self.state.deck_tab == tab;
                    let btn = egui::Button::new(
                        RichText::new(label)
                            .strong()
                            .color(if selected { ACCENT_CYAN } else { TEXT_PRIMARY }),
                    )
                    .fill(if selected { BG_CYAN_TINT } else { BG_ELEVATED })
                    .min_size(egui::vec2(124.0, 32.0));
                    if ui.add(btn).clicked() {
                        self.state.deck_tab = tab;
                        if tab == DeckTab::Devices {
                            self.worker.send(UiCommand::RefreshDevices);
                        }
                    }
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
        ui.heading("Control Deck");
        ui.add_space(6.0);

        // Screen share toggle + telemetry cards
        ui.horizontal(|ui| {
            let stream_label = if self.state.streaming {
                "Stop Live Screen Share"
            } else {
                "Start Live Screen Share"
            };
            let stream_btn = egui::Button::new(
                RichText::new(stream_label)
                    .strong()
                    .color(if self.state.streaming {
                        Color32::WHITE
                    } else {
                        BG_OBSIDIAN
                    }),
            )
            .fill(if self.state.streaming {
                ACCENT_AMBER
            } else {
                ACCENT_EMERALD
            });
            if ui.add(stream_btn).clicked() {
                self.state.streaming = !self.state.streaming;
                self.worker.send(UiCommand::SetStreaming {
                    enabled: self.state.streaming,
                });
            }

            stat_card(ui, "Frames Sent", &self.state.frames_sent.to_string(), ACCENT_CYAN);
            stat_card(
                ui,
                "Static Skipped",
                &self.state.frames_skipped.to_string(),
                ACCENT_EMERALD,
            );
            stat_card(
                ui,
                "Byte Savings",
                &format!("{:.1}%", self.state.byte_savings_pct),
                ACCENT_CYAN,
            );
            stat_card(
                ui,
                "Last Change",
                &format!("{:.2}%", self.state.last_change_pct),
                TEXT_PRIMARY,
            );
        });

        ui.add_space(10.0);

        // Quick prompt / command bar
        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::same(10))
            .show(ui, |ui| {
                ui.label(RichText::new("Quick Prompt / Command").small().color(TEXT_MUTED));
                ui.horizontal(|ui| {
                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut self.state.prompt_input)
                            .desired_width(ui.available_width() - 90.0)
                            .hint_text("Ask PARADOX or issue a command..."),
                    );
                    let enter = resp.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    let send_clicked = ui.button("Send").clicked();
                    if (enter || send_clicked) && !self.state.prompt_input.trim().is_empty() {
                        let msg = std::mem::take(&mut self.state.prompt_input);
                        self.state
                            .push_log(LogLevel::Info, "YOU", msg.clone());
                        self.worker.send(UiCommand::SendChat { message: msg });
                    }
                });
            });

        ui.add_space(10.0);
        ui.label(RichText::new("Activity Log").strong());
        Frame::new()
            .fill(BG_SURFACE)
            .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
            .corner_radius(CornerRadius::same(8))
            .inner_margin(Margin::same(10))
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
                                    RichText::new(format!("[{}]", entry.tag))
                                        .monospace()
                                        .strong()
                                        .color(color),
                                );
                                ui.label(RichText::new(&entry.text).monospace().size(12.0));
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

    fn render_approval_modal(&mut self, ctx: &egui::Context) {
        let Some(req) = self.state.pending_approval.clone() else {
            return;
        };

        let pretty_args = serde_json::to_string_pretty(&req.args)
            .unwrap_or_else(|_| req.args.to_string());

        let mut decision: Option<bool> = None;
        egui::Window::new("Action Approval Required")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, 0.0))
            .fixed_size(egui::vec2(480.0, 320.0))
            .frame(
                Frame::window(&ctx.style())
                    .fill(BG_SURFACE)
                    .stroke(Stroke::new(2.0_f32, ACCENT_AMBER))
                    .corner_radius(CornerRadius::same(12))
                    .inner_margin(Margin::same(16)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    pill(ui, BG_AMBER_TINT, ACCENT_AMBER, "CONFIRMATION REQUIRED");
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
        self.drain_events();
        self.handle_escape_keys(ctx);

        if self.state.profile.is_none() {
            self.render_login(ctx);
        } else {
            self.render_control_deck(ctx);
        }
        self.render_approval_modal(ctx);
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
        .stroke(Stroke::new(1.0_f32, fg))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::symmetric(10, 4))
        .show(ui, |ui| {
            ui.label(RichText::new(text).small().strong().color(fg));
        });
}

fn stat_card(ui: &mut egui::Ui, label: &str, value: &str, color: Color32) {
    Frame::new()
        .fill(BG_SURFACE)
        .stroke(Stroke::new(1.0_f32, BORDER_SLATE))
        .corner_radius(CornerRadius::same(8))
        .inner_margin(Margin::symmetric(12, 8))
        .show(ui, |ui| {
            ui.vertical(|ui| {
                ui.label(RichText::new(label).small().color(TEXT_MUTED));
                ui.label(RichText::new(value).size(16.0).strong().monospace().color(color));
            });
        });
}

fn kv_row(ui: &mut egui::Ui, key: &str, val: &str) {
    ui.horizontal_wrapped(|ui| {
        ui.label(RichText::new(format!("{key}:")).strong().color(TEXT_MUTED));
        ui.label(RichText::new(val).monospace().color(TEXT_PRIMARY));
    });
}
