//! Thin `eframe::App` shell wiring state, overlay, worker events, and modular V1 `views/*`.

use std::time::{Duration, Instant};

use egui::{Frame, Key};
use paradox_node::agent::ReplyLang;
use paradox_node::NodeEvent;

use crate::overlay::CursorOverlayHandle;
use crate::state::{ChatRole, ConnState, DeckTab, LogLevel, ParadoxAppState};
use crate::theme::{self, ThemeId};
use crate::views::deck::{self, DeckAction};
use crate::views::orb::{self, OrbAction, ORB_CHAT_MAX_SIZE, ORB_CHAT_MIN_SIZE, ORB_CHAT_SIZE, ORB_CIRCLE_SIZE};
use crate::views::{forge, memory, modals, models, settings};
use crate::worker::{UiCommand, UiEvent, WorkerHandle};
use crate::worker_voice::VoiceUiState;

const DOUBLE_ESC_WINDOW: Duration = Duration::from_millis(450);
const WINDOW_RESTORE_SAFETY_TIMEOUT: Duration = Duration::from_secs(4);
const DECK_SIZE: egui::Vec2 = egui::vec2(1060.0, 720.0);
const DECK_MIN_SIZE: egui::Vec2 = egui::vec2(720.0, 520.0);

pub struct ParadoxApp {
    state: ParadoxAppState,
    overlay: CursorOverlayHandle,
    worker: WorkerHandle,
    last_frame_at: Option<Instant>,
    typing_pause_until: Option<Instant>,
    typing_paused_sent: bool,
}

impl ParadoxApp {
    pub fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let state = ParadoxAppState::new_default();
        theme::apply_theme(&cc.egui_ctx, state.prefs.theme);
        let overlay = CursorOverlayHandle::new();
        let worker = WorkerHandle::spawn(
            cc.egui_ctx.clone(),
            overlay.clone(),
            state.prefs.always_on_mic,
            state.prefs.auto_speak,
            state.prefs.tone,
            ReplyLang::from_pref(&state.prefs.lang_pref),
        );
        worker.send(UiCommand::ForgeListTools);
        worker.send(UiCommand::RefreshMemory);
        worker.send(UiCommand::CheckTinyAsr);
        Self {
            state,
            overlay,
            worker,
            last_frame_at: None,
            typing_pause_until: None,
            typing_paused_sent: false,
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
        self.state.capture_excluded = false;
        self.state.capture_exclusion_attempts = 0;
        if enabled {
            self.state.orb_chat_open = false;
            ctx.send_viewport_cmd(egui::ViewportCommand::Decorations(false));
            ctx.send_viewport_cmd(egui::ViewportCommand::WindowLevel(egui::WindowLevel::AlwaysOnTop));
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(ORB_CIRCLE_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::MaxInnerSize(ORB_CIRCLE_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(ORB_CIRCLE_SIZE));
            self.position_bottom_right(ctx, ORB_CIRCLE_SIZE);
        } else {
            ctx.send_viewport_cmd(egui::ViewportCommand::Decorations(true));
            ctx.send_viewport_cmd(egui::ViewportCommand::WindowLevel(egui::WindowLevel::Normal));
            ctx.send_viewport_cmd(egui::ViewportCommand::MinInnerSize(DECK_MIN_SIZE));
            ctx.send_viewport_cmd(egui::ViewportCommand::MaxInnerSize(egui::vec2(4096.0, 4096.0)));
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(DECK_SIZE));
        }
    }

    fn apply_theme_and_save(&mut self, ctx: &egui::Context, tid: ThemeId) {
        self.state.prefs.theme = tid;
        theme::apply_theme(ctx, tid);
        self.state.save_prefs();
    }

    fn send_user_prompt(&mut self, msg: String) {
        let lang = ReplyLang::detect(&msg);
        self.state.chat_busy = true;
        self.state.activity_title = "Thinking".into();
        self.state.activity_caption = "Working on your request...".into();
        self.state.push_chat(ChatRole::User, &msg, lang);
        self.worker.send(UiCommand::SendChat { message: msg });
    }

    fn stop_all(&mut self) {
        self.state.chat_busy = false;
        self.state.activity_title = "Ready".into();
        self.state.activity_caption = "Stopped.".into();
        self.worker.send(UiCommand::SendBargeIn {
            reason: "ui_stop_button".into(),
        });
    }

    fn handle_deck_action(&mut self, ctx: &egui::Context, act: DeckAction) {
        match act {
            DeckAction::None => {}
            DeckAction::EnterOrb => self.set_orb_mode(ctx, true),
            DeckAction::ApplyTheme(tid) => self.apply_theme_and_save(ctx, tid),
            DeckAction::ToggleAlwaysOnMic => {
                self.state.prefs.always_on_mic = !self.state.prefs.always_on_mic;
                self.state.save_prefs();
                self.worker
                    .send(UiCommand::SetAlwaysOnMic(self.state.prefs.always_on_mic));
            }
            DeckAction::ToggleAutoSpeak => {
                self.state.prefs.auto_speak = !self.state.prefs.auto_speak;
                self.state.save_prefs();
                self.worker
                    .send(UiCommand::SetAutoSpeak(self.state.prefs.auto_speak));
            }
            DeckAction::StopAll => self.stop_all(),
            DeckAction::SendPrompt(msg) => self.send_user_prompt(msg),
            DeckAction::ToggleFocusTimer => {
                self.state.focus_running = !self.state.focus_running;
                self.state.focus_last_tick = if self.state.focus_running {
                    Some(Instant::now())
                } else {
                    None
                };
            }
            DeckAction::ResetFocusTimer => {
                self.state.focus_running = false;
                self.state.focus_last_tick = None;
                self.state.focus_remaining_secs = 25 * 60;
            }
            DeckAction::SavePrefs => {
                self.state.save_prefs();
                self.worker.send(UiCommand::SetTone(self.state.prefs.tone));
                self.worker
                    .send(UiCommand::SetLangPref(ReplyLang::from_pref(&self.state.prefs.lang_pref)));
            }
        }
    }

    fn tick_focus_timer(&mut self, ctx: &egui::Context) {
        if !self.state.focus_running {
            return;
        }
        let now = Instant::now();
        if let Some(last) = self.state.focus_last_tick {
            let elapsed = now.duration_since(last).as_secs();
            if elapsed >= 1 {
                self.state.focus_remaining_secs =
                    self.state.focus_remaining_secs.saturating_sub(elapsed as u32);
                self.state.focus_last_tick = Some(now);
                if self.state.focus_remaining_secs == 0 {
                    self.state.focus_running = false;
                    self.state.focus_last_tick = None;
                    self.state.activity_caption = "Focus session complete.".into();
                }
            }
        }
        ctx.request_repaint_after(Duration::from_millis(500));
    }

    fn handle_escape_keys(&mut self, ctx: &egui::Context) {
        if !ctx.input(|i| i.key_pressed(Key::Escape)) {
            return;
        }
        if let Some((cmd, _)) = self.state.pending_local_cmd.take() {
            self.state
                .push_diag(LogLevel::Warn, "POLICY", format!("Denied via Esc: {cmd}"));
            return;
        }
        if let Some(req) = self.state.pending_approval.take() {
            self.state.approval_focus_set = false;
            self.worker.send(UiCommand::ApprovalDecision {
                req_id: req.req_id,
                approved: false,
            });
            return;
        }
        let now = Instant::now();
        if let Some(prev) = self.state.last_escape_at {
            if now.duration_since(prev) <= DOUBLE_ESC_WINDOW {
                self.state.last_escape_at = None;
                self.stop_all();
                return;
            }
        }
        self.state.last_escape_at = Some(now);
    }

    fn enforce_visibility_safety_timer(&mut self, ctx: &egui::Context) {
        if let Some(since) = self.state.overlay_hidden_since {
            if since.elapsed() >= WINDOW_RESTORE_SAFETY_TIMEOUT {
                self.state.overlay_hidden_since = None;
                ctx.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
            } else {
                ctx.request_repaint_after(Duration::from_millis(250));
            }
        }
    }

    fn drain_events(&mut self, ctx: &egui::Context) {
        while let Ok(ev) = self.worker.ev_rx.try_recv() {
            match ev {
                UiEvent::ServerKeyFetched(res) => match res {
                    Ok(info) => self.state.server_key = Some(info),
                    Err(e) => self.state.auth_error = Some(e),
                },
                UiEvent::AuthSuccess { profile } => {
                    self.state.auth_busy = false;
                    self.state.auth_error = None;
                    self.state.clear_sensitive_inputs();
                    self.state.profile = Some(profile);
                    self.state.conn_state = ConnState::Connecting;
                }
                UiEvent::AuthError(e) => {
                    self.state.auth_busy = false;
                    self.state.auth_error = Some(e);
                }
                UiEvent::Node(node_ev) => match node_ev {
                    NodeEvent::Connecting => self.state.conn_state = ConnState::Connecting,
                    NodeEvent::Connected {
                        session_id,
                        heartbeat_ms,
                        ..
                    } => {
                        self.state.conn_state = ConnState::Connected;
                        self.state.heartbeat_ms = heartbeat_ms;
                        self.state.push_diag(
                            LogLevel::Success,
                            "E2EE",
                            format!("Connected {}", &session_id[..session_id.len().min(8)]),
                        );
                    }
                    NodeEvent::FrameSent {
                        skipped,
                        byte_savings_rate,
                        change_ratio,
                        ..
                    } => {
                        if skipped {
                            self.state.frames_skipped += 1;
                        } else {
                            self.state.frames_sent += 1;
                        }
                        self.state.byte_savings_pct = byte_savings_rate * 100.0;
                        self.state.last_change_pct = change_ratio * 100.0;
                    }
                    NodeEvent::RpcHandled { action, ok, latency_ms, .. } => {
                        self.state.push_diag(
                            if ok { LogLevel::Success } else { LogLevel::Error },
                            "RPC",
                            format!("{action} ({latency_ms:.1} ms)"),
                        );
                    }
                    NodeEvent::BargeIn { reason } => {
                        self.state.voice_state = VoiceUiState::Idle;
                        self.state.push_diag(LogLevel::Warn, "STOP", reason);
                    }
                    NodeEvent::LatencyMs(ms) => self.state.rtt_ms = Some(ms),
                    NodeEvent::Disconnected { reason } => {
                        self.state.conn_state = ConnState::Disconnected;
                        self.state.push_diag(LogLevel::Warn, "NET", reason);
                    }
                    NodeEvent::Error(e) => self.state.push_diag(LogLevel::Error, "ERR", e),
                    _ => {}
                },
                UiEvent::ApprovalNeeded(req) => {
                    self.state.pending_approval = Some(req);
                    self.state.approval_focus_set = false;
                }
                UiEvent::ApprovalCleared { req_id } => {
                    if self.state.pending_approval.as_ref().map(|r| r.req_id == req_id).unwrap_or(false) {
                        self.state.pending_approval = None;
                        self.state.approval_focus_set = false;
                    }
                }
                UiEvent::ChatRichReply {
                    chat_text,
                    tech_detail,
                    language,
                } => {
                    self.state.chat_busy = false;
                    self.state.activity_title = "Ready".into();
                    self.state.activity_caption = "Listening hands-free — talk or type anytime.".into();
                    self.state.push_chat(ChatRole::Assistant, &chat_text, language);
                    if !tech_detail.trim().is_empty() && tech_detail != chat_text {
                        self.state.push_diag(LogLevel::Info, "DETAIL", tech_detail);
                    }
                }
                UiEvent::VoiceState(st) => {
                    self.state.voice_state = st;
                    self.state.activity_title = match st {
                        VoiceUiState::Recording => "Listening",
                        VoiceUiState::Transcribing => "Thinking",
                        VoiceUiState::Speaking => "Speaking",
                        VoiceUiState::Error => "Mic unavailable",
                        VoiceUiState::Idle => if self.state.chat_busy { "Thinking" } else { "Ready" },
                    }
                    .into();
                }
                UiEvent::VoiceTranscript { text, language, stopped } => {
                    if stopped {
                        self.state.push_diag(LogLevel::Warn, "STOP", "Voice stop phrase detected".into());
                    } else if !text.trim().is_empty() {
                        let lang = ReplyLang::from_pref(&language).unwrap_or_else(|| ReplyLang::detect(&text));
                        self.state.push_chat(ChatRole::User, &text, lang);
                    }
                }
                UiEvent::AgentProgress { text, .. } => {
                    // Technical progress stays strictly in Diagnostics; Orb stays compact if active.
                    self.state.push_diag(LogLevel::Info, "STEP", text);
                    self.state.activity_caption = "Working on your screen...".into();
                    if !self.state.orb_mode {
                        self.set_orb_mode(ctx, true);
                    }
                }
                UiEvent::AudioStatus(msg) => {
                    self.state.audio_status = msg.clone();
                    if !self.state.chat_busy {
                        self.state.activity_caption = msg;
                    }
                }
                UiEvent::AlwaysOnMicChanged(en) => {
                    self.state.prefs.always_on_mic = en;
                }
                UiEvent::LangPrefChanged(lang) => {
                    let pref_str = match lang {
                        ReplyLang::Ta => "ta",
                        ReplyLang::Tanglish => "tanglish",
                        ReplyLang::En => "en",
                    };
                    self.state.prefs.lang_pref = pref_str.to_string();
                    self.state.tinyasr_pack = match lang {
                        ReplyLang::Ta | ReplyLang::Tanglish => paradox_node::agent::TinyAsrPack::Ta,
                        ReplyLang::En => paradox_node::agent::TinyAsrPack::Auto,
                    };
                    self.state.save_prefs();
                    self.worker.send(UiCommand::SetLangPref(Some(lang)));
                }
                UiEvent::OverlayHidden(hidden) => {
                    self.state.overlay_hidden_since = if hidden { Some(Instant::now()) } else { None };
                }
                UiEvent::DevicesLoaded(Ok(list)) => self.state.devices = list,
                UiEvent::DevicesLoaded(Err(e)) => self.state.devices_error = Some(e),
                UiEvent::DeviceRevoked(Ok(_)) => self.worker.send(UiCommand::RefreshDevices),
                UiEvent::DeviceRevoked(Err(e)) => self.state.devices_error = Some(e),
                UiEvent::TotpSetup(Ok(s)) => self.state.totp_setup = Some(s),
                UiEvent::TotpSetup(Err(e)) => self.state.totp_status = Some(e),
                UiEvent::TotpEnabled(Ok(true)) => {
                    self.state.totp_status = Some("2FA enabled.".into());
                    self.state.totp_setup = None;
                }
                UiEvent::TotpEnabled(Ok(false)) => self.state.totp_status = Some("Not enabled.".into()),
                UiEvent::TotpEnabled(Err(e)) => self.state.totp_status = Some(e),
                UiEvent::ModelsReady(cfg) => {
                    self.state.policy_mode = cfg.policy_mode;
                    self.state.remote_plugin_enabled = cfg.remote_plugin_enabled;
                    self.state.model_cfg = cfg;
                    self.state.models_ready = true;
                    self.state.models_status = Some((false, "Models loaded automatically.".into()));
                }
                UiEvent::ModelsSaved => {
                    self.state.clear_sensitive_inputs();
                    self.state.models_status = Some((false, "Saved securely with OS encryption.".into()));
                }
                UiEvent::ModelsError(err) => {
                    self.state.models_status = Some((true, err.clone()));
                    self.state.push_diag(LogLevel::Error, "MODELS", err);
                }
                UiEvent::ModelTestResult { id, result } => {
                    let msg = match result {
                        Ok(ms) => format!("OK · {ms} ms"),
                        Err(e) => format!("ERR · {e}"),
                    };
                    self.state.model_test_status.insert(id, msg);
                }
                UiEvent::RemotePluginStateChanged(en) => {
                    self.state.remote_plugin_enabled = en;
                    if !en {
                        self.state.conn_state = ConnState::Disconnected;
                    }
                }
                UiEvent::LocalCommandApproval { command, reason } => {
                    self.state.pending_local_cmd = Some((command, reason));
                }
                UiEvent::ForgeToolsLoaded { blood, tools } => {
                    self.state.forge_blood = blood;
                    self.state.forge_tools = tools;
                }
                UiEvent::ForgeToolOutput { name, result } => match result {
                    Ok(out) => self.state.forge_status = Some(format!("{name}:\n{out}")),
                    Err(e) => self.state.forge_status = Some(format!("{name} failed: {e}")),
                },
                UiEvent::MemoryUpdated { facts, profile } => {
                    self.state.memory_facts = facts;
                    self.state.profile_snapshot = profile;
                }
                UiEvent::SystemStatsUpdated(stats) => self.state.stats = stats,
                UiEvent::TinyAsrStatusChanged(st) => self.state.tinyasr_status = Some(st),
                UiEvent::LocalTtsStatusChanged(st) => self.state.tts_status = Some(st),
                UiEvent::TinyAsrInstallResult(res) => {
                    self.state.tinyasr_installing = false;
                    match res {
                        Ok(st) => {
                            self.state.tinyasr_status = Some(st);
                            self.state.tinyasr_message = Some("TinyASR installed.".into());
                        }
                        Err(e) => self.state.tinyasr_message = Some(format!("Install failed: {e}")),
                    }
                }
                UiEvent::DiagInfo(tag, msg) => self.state.push_diag(LogLevel::Info, tag, msg),
                UiEvent::DiagError(tag, msg) => self.state.push_diag(LogLevel::Error, tag, msg),
                UiEvent::LoggedOut => {
                    self.state.profile = None;
                    self.state.conn_state = ConnState::Disconnected;
                    self.state.clear_sensitive_inputs();
                }
            }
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
                self.state.push_diag(
                    LogLevel::Info,
                    "WIN",
                    "Excluded main window from capture (WDA_EXCLUDEFROMCAPTURE).".into(),
                );
            }
        }

        self.drain_events(ctx);
        self.enforce_visibility_safety_timer(ctx);
        self.handle_escape_keys(ctx);
        self.tick_focus_timer(ctx);

        let now = Instant::now();
        let dt = self
            .last_frame_at
            .map(|prev| now.duration_since(prev).as_secs_f32())
            .unwrap_or(1.0 / 60.0)
            .clamp(0.0, 0.05);
        self.last_frame_at = Some(now);

        let nav_target = match self.state.deck_tab {
            DeckTab::Chat => 0.0,
            DeckTab::Models => 1.0,
            DeckTab::Forge => 2.0,
            DeckTab::Memory => 3.0,
            DeckTab::Settings => 4.0,
        };
        self.state.nav_indicator_idx.set_target(nav_target);
        self.state.nav_indicator_idx.step(dt);
        self.state
            .approval_anim
            .set_target(if self.state.pending_approval.is_some() { 1.0 } else { 0.0 });
        self.state.approval_anim.step(dt);

        if !self.state.nav_indicator_idx.is_settled(0.005)
            || !self.state.approval_anim.is_settled(0.005)
        {
            ctx.request_repaint_after(Duration::from_millis(16));
        }

        let palette = self.state.prefs.theme.palette();

        if self.state.orb_mode {
            let act = orb::render_orb_view(ctx, &mut self.state, &palette);
            match act {
                OrbAction::None => {}
                OrbAction::ExpandChat => self.set_orb_chat_open(ctx, true),
                OrbAction::CollapseOrb => self.set_orb_chat_open(ctx, false),
                OrbAction::OpenDeck => self.set_orb_mode(ctx, false),
                OrbAction::ToggleAlwaysOnMic => {
                    self.state.prefs.always_on_mic = !self.state.prefs.always_on_mic;
                    self.state.save_prefs();
                    self.worker
                        .send(UiCommand::SetAlwaysOnMic(self.state.prefs.always_on_mic));
                }
                OrbAction::StopAll => self.stop_all(),
                OrbAction::SendPrompt(msg) => self.send_user_prompt(msg),
            }
        } else {
            let top_act = deck::render_topbar(ctx, &mut self.state, &palette);
            self.handle_deck_action(ctx, top_act);
            let side_act = deck::render_sidebar(ctx, &mut self.state, &palette);
            self.handle_deck_action(ctx, side_act);

            let time_s = ctx.input(|i| i.time);
            let mut tab_cmd = None;
            let mut view_cmd = None;
            let mut chat_act = DeckAction::None;

            egui::CentralPanel::default()
                .frame(
                    Frame::central_panel(&ctx.style())
                        .fill(palette.bg)
                        .inner_margin(egui::Margin::same(16)),
                )
                .show(ctx, |ui| {
                    deck::render_activity_and_tabs(ui, &mut self.state, &palette, time_s, &mut tab_cmd);
                    ui.add_space(10.0);
                    match self.state.deck_tab {
                        DeckTab::Chat => chat_act = deck::render_chat_tab(ui, &mut self.state, &palette),
                        DeckTab::Models => view_cmd = models::render_models_tab(ui, &mut self.state, &palette),
                        DeckTab::Forge => view_cmd = forge::render_forge_tab(ui, &mut self.state, &palette),
                        DeckTab::Memory => view_cmd = memory::render_memory_tab(ui, &mut self.state, &palette),
                        DeckTab::Settings => view_cmd = settings::render_settings_tab(ui, &mut self.state, &palette),
                    }
                });
            if let Some(c) = tab_cmd {
                self.worker.send(c);
            }
            if let Some(c) = view_cmd {
                self.worker.send(c);
            }
            self.handle_deck_action(ctx, chat_act);
        }

        let typed_key = self.state.prompt_focused
            && ctx.input(|i| {
                i.events.iter().any(|ev| {
                    matches!(ev, egui::Event::Text(_))
                        || matches!(
                            ev,
                            egui::Event::Key {
                                key: Key::Backspace | Key::Delete,
                                pressed: true,
                                ..
                            }
                        )
                })
            });
        let now = Instant::now();
        if typed_key {
            self.typing_pause_until = Some(now + Duration::from_millis(2500));
        }
        let typing_active = self.state.prompt_focused
            && self
                .typing_pause_until
                .map(|until| now < until)
                .unwrap_or(false);
        if typing_active {
            ctx.request_repaint_after(Duration::from_millis(250));
        }
        if typing_active != self.typing_paused_sent {
            self.typing_paused_sent = typing_active;
            self.worker.send(UiCommand::SetTypingActive(typing_active));
        }
        if let Some(c) = modals::render_modals(ctx, &mut self.state, &palette) {
            self.worker.send(c);
        }
    }
}
