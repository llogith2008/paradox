//! Slimmed background Tokio worker: auto-loads OS-bound models, drives `LocalAgent`,
//! delegates hands-free voice to [`crate::worker_voice`], and serves loopback `control_api`.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use paradox_crypto::{fingerprint_hex, DeviceIdentity};
use paradox_node::agent::{
    decompose_prompt, default_log_dir, default_os_models_path, detect_local_tts, detect_tinyasr,
    execute_offline_host_action, execute_system_command, format_multitask_summary,
    format_turn_reply, import_from_env_file, install_tinyasr_offline, is_wallpaper_undo_request,
    load_os_models, migrate_legacy_vault, probe_wallpaper_path, route_host_intent, save_os_models,
    BloodToolchain, CommandPolicyMode, HttpVlmClient, LocalAgent, LocalTtsStatus,
    LocalTurnRichOutcome, MemoryStore, ModelEndpointConfig, ModelVaultConfig, OverlayEvent,
    ReplyLang, SelfImprover, SubTaskOutcome, SubTaskReceipt, SystemCommand, TaskDomain,
    TinyAsrPack, TinyAsrStatus, ToneMode, ToolCapability, ToolForge, ToolManifest, TraceLogger,
    TwoBrainRouter, UserProfile,
};
use paradox_node::{
    decode_ed25519_pub_b64, ApprovalCallback, ApprovalRequest, AuthClient, DeviceInfo, NodeClient,
    NodeConfig, NodeEvent, NodeHandle, NodeProfile, PairedDevice, ServerKeyInfo, TotpSetupResponse,
};
use paradox_platform::{
    compute_rms_dbfs, decode_wav_pcm16, encode_wav_pcm16, native_platform, trim_silence_pcm16,
    AudioRecorder, DEFAULT_VAD_TRIM_DBFS,
};
use tokio::sync::oneshot;
use tokio::task::JoinHandle as TokioJoinHandle;

use crate::control_api::{
    default_control_path, spawn_control_api, ControlPromptReply, ControlRequest, ControlShared,
};
use crate::overlay::CursorOverlayHandle;
use crate::state::SystemStats;
use crate::worker_voice::{
    dispatch_local_voice_clip, poll_always_on_vad, speak_reply_async, VoiceRuntime, VoiceUiState,
    VAD_BARGE_IN_COOLDOWN, VAD_POLL_INTERVAL,
};

const WINDOW_AUTO_RESTORE_TIMEOUT: Duration = Duration::from_secs(4);
const DEFAULT_VOICE_LANG: &str = "en-IN";
const SILENCE_DROP_DBFS: f32 = -90.0;
const STATS_POLL_INTERVAL: Duration = Duration::from_secs(10);

pub enum UiCommand {
    Authenticate {
        url: String,
        username: String,
        password: String,
        totp_code: String,
        vault_passphrase: String,
        vault_path: PathBuf,
        bootstrap: bool,
        pinned_pub_b64: String,
        expected_fingerprint: String,
        device_name: String,
    },
    DisconnectNode,
    SendBargeIn { reason: String },
    SetStreaming { enabled: bool },
    SendChat { message: String },
    StartVoiceRecord { lang: String },
    StopVoiceRecordAndSend,
    CancelVoiceRecord,
    SetAutoSpeak(bool),
    SetAlwaysOnMic(bool),
    SetTypingActive(bool),
    SetTone(ToneMode),
    SetLangPref(Option<ReplyLang>),
    RefreshDevices,
    RevokeDevice { device_id: String },
    SetupTotp,
    EnableTotp { code: String },
    Logout,
    ApprovalDecision { req_id: String, approved: bool },
    SaveOsModels { path: PathBuf, config: ModelVaultConfig },
    ImportEnvModels { env_path: PathBuf, out_path: PathBuf },
    ImportLegacyVault { vault_path: PathBuf, passphrase: String, out_path: PathBuf },
    TestModelEndpoint { id: String, config: ModelEndpointConfig },
    SetCommandPolicyMode(CommandPolicyMode),
    SetRemotePluginEnabled(bool),
    ApprovePendingLocalCommand { command: String, allow_prefix: bool },
    ForgeListTools,
    ForgeRunTool { name: String, input_json: String },
    ForgeDeleteTool { name: String },
    RefreshMemory,
    DeleteLearnedHint { id: String },
    ClearLearnedHints,
    DistillNow,
    OpenLogsFolder,
    CheckTinyAsr,
    InstallTinyAsr { pack: TinyAsrPack },
    SetTinyAsrPack(TinyAsrPack),
    Shutdown,
}

pub enum UiEvent {
    ServerKeyFetched(Result<ServerKeyInfo, String>),
    AuthSuccess { profile: NodeProfile },
    AuthError(String),
    Node(NodeEvent),
    ApprovalNeeded(ApprovalRequest),
    ApprovalCleared { req_id: String },
    ChatRichReply { chat_text: String, tech_detail: String, language: ReplyLang },
    VoiceState(VoiceUiState),
    VoiceTranscript { text: String, language: String, stopped: bool },
    AgentProgress { text: String, step: u32, max_steps: u32 },
    AudioStatus(String),
    AlwaysOnMicChanged(bool),
    LangPrefChanged(ReplyLang),
    OverlayHidden(bool),
    DevicesLoaded(Result<Vec<PairedDevice>, String>),
    DeviceRevoked(Result<String, String>),
    TotpSetup(Result<TotpSetupResponse, String>),
    TotpEnabled(Result<bool, String>),
    ModelsReady(ModelVaultConfig),
    ModelsSaved,
    ModelsError(String),
    ModelTestResult { id: String, result: Result<u64, String> },
    RemotePluginStateChanged(bool),
    LocalCommandApproval { command: String, reason: String },
    ForgeToolsLoaded { blood: Option<BloodToolchain>, tools: Vec<ToolManifest> },
    ForgeToolOutput { name: String, result: Result<String, String> },
    MemoryUpdated { facts: Vec<(String, String)>, profile: UserProfile },
    SystemStatsUpdated(SystemStats),
    TinyAsrStatusChanged(TinyAsrStatus),
    LocalTtsStatusChanged(LocalTtsStatus),
    TinyAsrInstallResult(Result<TinyAsrStatus, String>),
    DiagInfo(&'static str, String),
    DiagError(&'static str, String),
    LoggedOut,
}

type PendingApprovals = Arc<Mutex<HashMap<String, oneshot::Sender<bool>>>>;

pub struct SessionState {
    pub profile: NodeProfile,
    pub access_token: String,
    pub api: AuthClient,
    pub node_handle: Option<NodeHandle>,
    pub node_task: Option<TokioJoinHandle<()>>,
}

struct UiApprovalCallback {
    event_tx: Sender<UiEvent>,
    pending: PendingApprovals,
    egui_ctx: egui::Context,
}

struct PendingGuard {
    pending: PendingApprovals,
    event_tx: Sender<UiEvent>,
    egui_ctx: egui::Context,
    req_id: String,
    resolved: bool,
}

impl Drop for PendingGuard {
    fn drop(&mut self) {
        if !self.resolved {
            if let Ok(mut map) = self.pending.lock() {
                map.remove(&self.req_id);
            }
            let _ = self.event_tx.send(UiEvent::ApprovalCleared { req_id: self.req_id.clone() });
            self.egui_ctx.request_repaint();
        }
    }
}

impl ApprovalCallback for UiApprovalCallback {
    async fn approve(&self, req: &ApprovalRequest) -> bool {
        let (tx, rx) = oneshot::channel();
        {
            let Ok(mut map) = self.pending.lock() else { return false; };
            map.insert(req.req_id.clone(), tx);
        }
        let mut guard = PendingGuard {
            pending: Arc::clone(&self.pending),
            event_tx: self.event_tx.clone(),
            egui_ctx: self.egui_ctx.clone(),
            req_id: req.req_id.clone(),
            resolved: false,
        };
        if self.event_tx.send(UiEvent::ApprovalNeeded(req.clone())).is_err() {
            return false;
        }
        self.egui_ctx.request_repaint();
        let approved = rx.await.unwrap_or(false);
        guard.resolved = true;
        approved
    }
}

pub struct WorkerHandle {
    pub cmd_tx: Sender<UiCommand>,
    pub ev_rx: Receiver<UiEvent>,
    thread: Option<JoinHandle<()>>,
}

impl WorkerHandle {
    pub fn spawn(
        egui_ctx: egui::Context,
        overlay: CursorOverlayHandle,
        always_on_mic: bool,
        auto_speak: bool,
        tone: ToneMode,
        lang_pref: Option<ReplyLang>,
    ) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::channel::<UiCommand>();
        let (ev_tx, ev_rx) = mpsc::channel::<UiEvent>();
        let thread = std::thread::Builder::new()
            .name("paradox-ui-tokio".into())
            .spawn(move || {
                let Ok(rt) = tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(2)
                    .enable_all()
                    .build()
                else {
                    let _ = ev_tx.send(UiEvent::DiagError("RUNTIME", "Failed to initialize Tokio".into()));
                    return;
                };
                rt.block_on(worker_loop(
                    cmd_rx,
                    ev_tx,
                    egui_ctx,
                    overlay,
                    always_on_mic,
                    auto_speak,
                    tone,
                    lang_pref,
                ));
            })
            .expect("spawn paradox-ui worker thread");
        Self { cmd_tx, ev_rx, thread: Some(thread) }
    }

    pub fn send(&self, cmd: UiCommand) {
        let _ = self.cmd_tx.send(cmd);
    }
}

impl Drop for WorkerHandle {
    fn drop(&mut self) {
        let _ = self.cmd_tx.send(UiCommand::Shutdown);
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}

pub fn emit(tx: &Sender<UiEvent>, ctx: &egui::Context, ev: UiEvent) {
    let _ = tx.send(ev);
    ctx.request_repaint();
}

fn build_local_agent(
    cfg: &ModelVaultConfig,
    platform: &Arc<dyn paradox_platform::PlatformBackend>,
    forge: &Arc<ToolForge>,
    tone: ToneMode,
    lang_pref: Option<ReplyLang>,
) -> Result<Arc<LocalAgent>, String> {
    let router = TwoBrainRouter::from_vault(cfg).map_err(|e| format!("Model router init failed: {e}"))?;
    let agent = LocalAgent::new(
        Arc::clone(platform),
        Arc::new(router),
        cfg.policy_mode,
        Arc::clone(forge),
    );
    agent.set_tone(tone);
    agent.set_lang_pref(lang_pref);
    Ok(Arc::new(agent))
}

#[allow(clippy::too_many_arguments)]
async fn worker_loop(
    cmd_rx: Receiver<UiCommand>,
    ev_tx: Sender<UiEvent>,
    egui_ctx: egui::Context,
    overlay: CursorOverlayHandle,
    always_on_mic: bool,
    auto_speak: bool,
    init_tone: ToneMode,
    init_lang_pref: Option<ReplyLang>,
) {
    let (async_cmd_tx, mut async_cmd_rx) = tokio::sync::mpsc::unbounded_channel::<UiCommand>();
    std::thread::Builder::new()
        .name("paradox-ui-cmd-bridge".into())
        .spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                let is_shutdown = matches!(cmd, UiCommand::Shutdown);
                if async_cmd_tx.send(cmd).is_err() || is_shutdown {
                    break;
                }
            }
        })
        .expect("spawn cmd bridge thread");

    let pending: PendingApprovals = Arc::new(Mutex::new(HashMap::new()));
    let voice = VoiceRuntime::new(overlay, always_on_mic, auto_speak);
    if let Ok(mut t) = voice.tone.lock() { *t = init_tone; }
    if let Ok(mut l) = voice.lang_pref.lock() { *l = init_lang_pref; }

    let mut voice_lang = init_lang_pref.map(|l| l.as_hint().to_string()).unwrap_or_else(|| DEFAULT_VOICE_LANG.to_string());
    let mut session: Option<SessionState> = None;
    let local_platform: Arc<dyn paradox_platform::PlatformBackend> = Arc::from(native_platform());
    let forge = Arc::new(ToolForge::new(
        ToolForge::default_root_dir(),
        vec![
            ToolCapability::FsRead,
            ToolCapability::FsWrite,
            ToolCapability::Clock,
            ToolCapability::Process,
            ToolCapability::Env,
        ],
    ));
    let mut local_agent: Option<Arc<LocalAgent>> = None;
    let mut tinyasr_pack = match init_lang_pref {
        Some(ReplyLang::Ta | ReplyLang::Tanglish) => TinyAsrPack::Ta,
        _ => TinyAsrPack::Auto,
    };
    let mut policy_mode = CommandPolicyMode::AutonomousSafe;
    let mut remote_plugin_enabled = false;
    let mut echo_cooldown_until: Option<Instant> = None;
    let mut cur_tone = init_tone;
    let mut cur_lang_pref = init_lang_pref;

    let control_shared = Arc::new(ControlShared::new(auto_speak));
    let (ctrl_tx, mut ctrl_rx) = tokio::sync::mpsc::unbounded_channel::<ControlRequest>();
    let _control_guard = match spawn_control_api(default_control_path(), Arc::clone(&control_shared), ctrl_tx).await {
        Ok(g) => Some(g),
        Err(e) => {
            emit(&ev_tx, &egui_ctx, UiEvent::DiagError("CTRL", format!("Control API unavailable: {e}")));
            None
        }
    };

    // Zero-prompt OS-bound auto-load on launch!
    match load_os_models(&default_os_models_path()) {
        Ok(Some(cfg)) => {
            policy_mode = cfg.policy_mode;
            remote_plugin_enabled = cfg.remote_plugin_enabled;
            match build_local_agent(&cfg, &local_platform, &forge, cur_tone, cur_lang_pref) {
                Ok(agent) => {
                    local_agent = Some(agent);
                    control_shared.vault_unlocked.store(true, Ordering::Release);
                    emit(&ev_tx, &egui_ctx, UiEvent::ModelsReady(cfg));
                }
                Err(err) => emit(&ev_tx, &egui_ctx, UiEvent::ModelsError(err)),
            }
        }
        Ok(None) => emit(&ev_tx, &egui_ctx, UiEvent::DiagInfo("MODELS", "No models.osenc.json yet".into())),
        Err(err) => emit(&ev_tx, &egui_ctx, UiEvent::ModelsError(err.to_string())),
    }

    voice.local_voice_ready.store(cfg!(windows), Ordering::Release);
    {
        let tx = ev_tx.clone();
        let ctx = egui_ctx.clone();
        let ready_flag = Arc::clone(&voice.local_voice_ready);
        tokio::task::spawn_blocking(move || {
            let st = detect_tinyasr();
            let tts = detect_local_tts();
            ready_flag.store(st.installed || cfg!(windows), Ordering::Release);
            emit(&tx, &ctx, UiEvent::TinyAsrStatusChanged(st));
            emit(&tx, &ctx, UiEvent::LocalTtsStatusChanged(tts));
        });
    }
    emit(&ev_tx, &egui_ctx, UiEvent::DiagInfo("LOGS", default_log_dir().display().to_string()));

    let mut vad_tick = tokio::time::interval(VAD_POLL_INTERVAL);
    vad_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut stats_tick = tokio::time::interval(STATS_POLL_INTERVAL);
    stats_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    loop {
        let cmd = tokio::select! {
            maybe_cmd = async_cmd_rx.recv() => match maybe_cmd { Some(c) => c, None => break },
            maybe_ctrl = ctrl_rx.recv() => {
                if let Some(req) = maybe_ctrl {
                    handle_control_request(req, &local_agent, &local_platform, &control_shared, &voice, &ev_tx, &egui_ctx);
                }
                continue;
            }
            _ = vad_tick.tick() => {
                poll_always_on_vad(&voice, &mut echo_cooldown_until, &session, &local_agent, &local_platform, tinyasr_pack, &voice_lang, &ev_tx, &egui_ctx).await;
                continue;
            }
            _ = stats_tick.tick() => {
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    emit(&tx, &ctx, UiEvent::SystemStatsUpdated(sample_system_stats()));
                });
                continue;
            }
        };

        match cmd {
            UiCommand::Shutdown => {
                voice.node_connected.store(false, Ordering::Release);
                voice.vis_gen.fetch_add(1, Ordering::AcqRel);
                voice.stop_all_audio();
                if let Some(agent) = local_agent.as_ref() { agent.cancel_active(); }
                voice.overlay.hide();
                stop_session_node(&mut session).await;
                clear_all_pending(&pending);
                break;
            }
            UiCommand::ApprovalDecision { req_id, approved } => {
                if let Ok(mut map) = pending.lock() {
                    if let Some(tx) = map.remove(&req_id) { let _ = tx.send(approved); }
                }
            }
            UiCommand::SetTone(tone) => {
                cur_tone = tone;
                if let Ok(mut t) = voice.tone.lock() { *t = tone; }
                if let Some(a) = local_agent.as_ref() { a.set_tone(tone); }
            }
            UiCommand::SetLangPref(pref) => {
                cur_lang_pref = pref;
                voice_lang = pref.map(|l| l.as_hint().to_string()).unwrap_or_else(|| DEFAULT_VOICE_LANG.to_string());
                tinyasr_pack = match pref {
                    Some(ReplyLang::Ta | ReplyLang::Tanglish) => TinyAsrPack::Ta,
                    _ => TinyAsrPack::Auto,
                };
                if let Ok(mut l) = voice.lang_pref.lock() { *l = pref; }
                if let Some(a) = local_agent.as_ref() { a.set_lang_pref(pref); }
            }
            UiCommand::SaveOsModels { path, mut config } => {
                config.policy_mode = policy_mode;
                config.remote_plugin_enabled = remote_plugin_enabled;
                match save_os_models(&path, &config) {
                    Ok(()) => match build_local_agent(&config, &local_platform, &forge, cur_tone, cur_lang_pref) {
                        Ok(agent) => {
                            local_agent = Some(agent);
                            control_shared.vault_unlocked.store(true, Ordering::Release);
                            emit(&ev_tx, &egui_ctx, UiEvent::ModelsSaved);
                            emit(&ev_tx, &egui_ctx, UiEvent::ModelsReady(config));
                        }
                        Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::ModelsError(e)),
                    },
                    Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::ModelsError(e.to_string())),
                }
            }
            UiCommand::ImportEnvModels { env_path, out_path } => {
                match import_from_env_file(&env_path).and_then(|cfg| { save_os_models(&out_path, &cfg)?; Ok(cfg) }) {
                    Ok(cfg) => {
                        if let Ok(agent) = build_local_agent(&cfg, &local_platform, &forge, cur_tone, cur_lang_pref) {
                            local_agent = Some(agent);
                            control_shared.vault_unlocked.store(true, Ordering::Release);
                        }
                        emit(&ev_tx, &egui_ctx, UiEvent::ModelsReady(cfg));
                    }
                    Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::ModelsError(e.to_string())),
                }
            }
            UiCommand::ImportLegacyVault { vault_path, passphrase, out_path } => {
                match migrate_legacy_vault(&vault_path, &passphrase, &out_path) {
                    Ok(cfg) => {
                        if let Ok(agent) = build_local_agent(&cfg, &local_platform, &forge, cur_tone, cur_lang_pref) {
                            local_agent = Some(agent);
                            control_shared.vault_unlocked.store(true, Ordering::Release);
                        }
                        emit(&ev_tx, &egui_ctx, UiEvent::ModelsReady(cfg));
                    }
                    Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::ModelsError(e.to_string())),
                }
            }
            UiCommand::TestModelEndpoint { id, config } => {
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::spawn(async move {
                    let result = HttpVlmClient::test_endpoint(&config).await.map_err(|e| e.to_string());
                    emit(&tx, &ctx, UiEvent::ModelTestResult { id, result });
                });
            }
            UiCommand::SendChat { message } => {
                voice.mark_engaged();
                if let Some(agent) = local_agent.clone() {
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    let overlay_h = voice.overlay.clone();
                    let voice_c = voice.clone();
                    tokio::spawn(async move {
                        let tx_p = tx.clone();
                        let ctx_p = ctx.clone();
                        let outcome = agent
                            .handle_chat_rich_with_hooks(
                                &message,
                                move |text, step, max_steps| {
                                    emit(&tx_p, &ctx_p, UiEvent::AgentProgress { text, step: step as u32, max_steps: max_steps as u32 });
                                },
                                move |ov_ev| match ov_ev {
                                    OverlayEvent::Move { x, y, label } => overlay_h.move_to(x, y, label, 900),
                                    OverlayEvent::Click { x, y, label } => overlay_h.pulse_click(x, y, label),
                                    OverlayEvent::Trail { points, label } => overlay_h.show_trail(points, label),
                                },
                            )
                            .await;
                        if let Some(new_lang) = agent.take_lang_pref_update() {
                            emit(&tx, &ctx, UiEvent::LangPrefChanged(new_lang));
                        }
                        if agent.take_forge_updated() {
                            emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood: agent.forge().blood_status().cloned(), tools: agent.forge().list_tools() });
                        }
                        emit(&tx, &ctx, UiEvent::MemoryUpdated { facts: agent.memory_facts_snapshot(), profile: agent.self_improver_snapshot() });
                        let my_gen = voice_c.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                        match outcome {
                            LocalTurnRichOutcome::Reply(rich) => {
                                let fb = if rich.language == ReplyLang::Ta { "Done. Check your screen for details.".to_string() } else { rich.spoken_text.clone() };
                                let hint = rich.language.as_tts_hint().to_string();
                                let spoken = rich.spoken_text.clone();
                                emit(&tx, &ctx, UiEvent::ChatRichReply { chat_text: rich.chat_text, tech_detail: rich.tech_detail, language: rich.language });
                                speak_reply_async(&voice_c, &spoken, &fb, &hint, my_gen, &tx, &ctx);
                            }
                            LocalTurnRichOutcome::NeedsCommandApproval { command, reason } => {
                                emit(&tx, &ctx, UiEvent::LocalCommandApproval { command, reason });
                                let msg = "Please confirm that command before I run it.".to_string();
                                emit(&tx, &ctx, UiEvent::ChatRichReply { chat_text: msg.clone(), tech_detail: String::new(), language: ReplyLang::En });
                                speak_reply_async(&voice_c, &msg, &msg, "en", my_gen, &tx, &ctx);
                            }
                        }
                    });
                } else {
                    let raw = run_offline_logged(&local_platform, &message, "offline_typed").unwrap_or_else(|| {
                        "Add your model endpoint in the Models tab so I can answer and help with screen tasks.".into()
                    });
                    let rich = format_turn_reply(&message, &raw, cur_lang_pref, cur_tone, false);
                    emit(&ev_tx, &egui_ctx, UiEvent::ChatRichReply { chat_text: rich.chat_text, tech_detail: rich.tech_detail, language: rich.language });
                }
            }
            UiCommand::SendBargeIn { reason } => {
                voice.stop_all_audio();
                voice.overlay.hide();
                if let Some(a) = local_agent.as_ref() { a.cancel_active(); }
                echo_cooldown_until = Some(Instant::now() + VAD_BARGE_IN_COOLDOWN);
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&ev_tx, &egui_ctx, UiEvent::AudioStatus("Stopped".into()));
                clear_all_pending(&pending);
                if let Some(h) = session.as_ref().and_then(|s| s.node_handle.as_ref()) {
                    let _ = h.send_barge_in(reason);
                }
            }
            UiCommand::SetStreaming { enabled } => {
                if let Some(h) = session.as_ref().and_then(|s| s.node_handle.as_ref()) {
                    let _ = h.set_streaming(enabled);
                }
            }
            UiCommand::SetCommandPolicyMode(mode) => {
                policy_mode = mode;
                if let Some(a) = local_agent.as_ref() { a.set_policy_mode(mode); }
            }
            UiCommand::SetRemotePluginEnabled(enabled) => {
                remote_plugin_enabled = enabled;
                if !enabled {
                    voice.node_connected.store(false, Ordering::Release);
                    stop_session_node(&mut session).await;
                    clear_all_pending(&pending);
                }
                emit(&ev_tx, &egui_ctx, UiEvent::RemotePluginStateChanged(enabled));
            }
            UiCommand::ApprovePendingLocalCommand { command, allow_prefix } => {
                if let Some(agent) = local_agent.clone() {
                    if allow_prefix { agent.allow_prefix_for_session(&command); }
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    tokio::task::spawn_blocking(move || {
                        let out = agent.run_terminal_confirmed(&command);
                        let rich = format_turn_reply(&command, &out, None, ToneMode::Friend, false);
                        emit(&tx, &ctx, UiEvent::ChatRichReply { chat_text: rich.chat_text, tech_detail: rich.tech_detail, language: rich.language });
                    });
                }
            }
            UiCommand::ForgeListTools => {
                let f = Arc::clone(&forge);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood: f.blood_status().cloned(), tools: f.list_tools() });
                });
            }
            UiCommand::ForgeRunTool { name, input_json } => {
                let f = Arc::clone(&forge);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let res = serde_json::from_str::<serde_json::Value>(if input_json.trim().is_empty() { "{}" } else { &input_json })
                        .map_err(|e| format!("invalid JSON: {e}"))
                        .and_then(|v| f.execute_tool(&name, v).map(|o| serde_json::to_string_pretty(&o).unwrap_or_else(|_| o.to_string())).map_err(|e| e.to_string()));
                    emit(&tx, &ctx, UiEvent::ForgeToolOutput { name, result: res });
                });
            }
            UiCommand::ForgeDeleteTool { name } => {
                let f = Arc::clone(&forge);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let _ = f.delete_tool(&name);
                    emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood: f.blood_status().cloned(), tools: f.list_tools() });
                });
            }
            UiCommand::RefreshMemory => emit_memory_snapshot(&local_agent, &ev_tx, &egui_ctx),
            UiCommand::DeleteLearnedHint { id } => {
                if let Some(a) = local_agent.as_ref() { a.delete_learned_hint(&id); }
                else { let mut si = SelfImprover::load_default(); si.delete_hint(&id); }
                emit_memory_snapshot(&local_agent, &ev_tx, &egui_ctx);
            }
            UiCommand::ClearLearnedHints => {
                if let Some(a) = local_agent.as_ref() { a.clear_learned_hints(); }
                else { let mut si = SelfImprover::load_default(); si.clear_hints(); }
                emit_memory_snapshot(&local_agent, &ev_tx, &egui_ctx);
            }
            UiCommand::DistillNow => {
                if let Some(a) = local_agent.as_ref() { a.distill_now(); }
                else { let mut si = SelfImprover::load_default(); si.distill_deterministic(); }
                emit_memory_snapshot(&local_agent, &ev_tx, &egui_ctx);
            }
            UiCommand::OpenLogsFolder => {
                let dir = default_log_dir();
                let _ = std::fs::create_dir_all(&dir);
                let _ = local_platform.open_app(&dir.to_string_lossy());
            }
            UiCommand::CheckTinyAsr => {
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                let ready = Arc::clone(&voice.local_voice_ready);
                tokio::task::spawn_blocking(move || {
                    let st = detect_tinyasr();
                    let tts = detect_local_tts();
                    ready.store(st.installed || cfg!(windows), Ordering::Release);
                    emit(&tx, &ctx, UiEvent::TinyAsrStatusChanged(st));
                    emit(&tx, &ctx, UiEvent::LocalTtsStatusChanged(tts));
                });
            }
            UiCommand::SetTinyAsrPack(p) => tinyasr_pack = p,
            UiCommand::InstallTinyAsr { pack } => {
                tinyasr_pack = pack;
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                let ready = Arc::clone(&voice.local_voice_ready);
                tokio::spawn(async move {
                    match install_tinyasr_offline(pack).await {
                        Ok(st) => {
                            ready.store(st.installed || cfg!(windows), Ordering::Release);
                            emit(&tx, &ctx, UiEvent::TinyAsrStatusChanged(st.clone()));
                            emit(&tx, &ctx, UiEvent::TinyAsrInstallResult(Ok(st)));
                        }
                        Err(e) => emit(&tx, &ctx, UiEvent::TinyAsrInstallResult(Err(e.to_string()))),
                    }
                });
            }
            UiCommand::SetAutoSpeak(en) => {
                voice.auto_speak.store(en, Ordering::Release);
                control_shared.auto_speak.store(en, Ordering::Release);
                if !en {
                    voice.audio_gen.fetch_add(1, Ordering::AcqRel);
                    voice.player.stop();
                    voice.local_tts.stop();
                    emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                }
            }
            UiCommand::SetTypingActive(active) => {
                voice.typing_active.store(active, Ordering::Release);
                if active { voice.cancel_vad_recorder_async(); }
            }
            UiCommand::SetAlwaysOnMic(en) => {
                if en && !AudioRecorder::supports_live_vad() {
                    voice.always_on_mic.store(false, Ordering::Release);
                    emit(&ev_tx, &egui_ctx, UiEvent::AlwaysOnMicChanged(false));
                } else {
                    voice.always_on_mic.store(en, Ordering::Release);
                    if !en {
                        voice.cancel_vad_recorder_async();
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                        emit(&ev_tx, &egui_ctx, UiEvent::AudioStatus("Voice muted".into()));
                    } else {
                        emit(&ev_tx, &egui_ctx, UiEvent::AudioStatus("Listening hands-free...".into()));
                    }
                }
            }
            UiCommand::StartVoiceRecord { lang } => {
                if !lang.trim().is_empty() { voice_lang = lang.trim().to_string(); }
                let my_gen = voice.stop_all_audio();
                voice.manual_recording.store(true, Ordering::Release);
                if let Ok(Ok(rec)) = tokio::task::spawn_blocking(AudioRecorder::start).await {
                    if voice.audio_gen.load(Ordering::Acquire) == my_gen {
                        if let Ok(mut slot) = voice.recorder.lock() { *slot = Some(rec); }
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Recording));
                    } else {
                        tokio::task::spawn_blocking(move || rec.cancel());
                    }
                } else {
                    voice.manual_recording.store(false, Ordering::Release);
                }
            }
            UiCommand::StopVoiceRecordAndSend => {
                let was_vad = voice.vad_recording.swap(false, Ordering::AcqRel);
                voice.manual_recording.store(false, Ordering::Release);
                let Some(rec) = voice.recorder.lock().ok().and_then(|mut s| s.take()) else { continue; };
                let my_gen = voice.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                voice.set_transcribing(true);
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Transcribing));
                if let Ok(Ok(wav)) = tokio::task::spawn_blocking(move || rec.stop_and_encode_wav()).await {
                    if let Ok((rate, samples)) = decode_wav_pcm16(&wav) {
                        if !samples.is_empty() && compute_rms_dbfs(&samples) > SILENCE_DROP_DBFS {
                            let bytes = if was_vad {
                                let t = trim_silence_pcm16(&samples, rate, DEFAULT_VAD_TRIM_DBFS, 350);
                                if t.is_empty() { voice.set_transcribing(false); continue; }
                                encode_wav_pcm16(t, rate)
                            } else {
                                wav
                            };
                            dispatch_local_voice_clip(
                                bytes, voice_lang.clone(), my_gen, was_vad, local_agent.clone(),
                                Arc::clone(&local_platform), tinyasr_pack, voice.clone(), ev_tx.clone(), egui_ctx.clone(),
                            );
                        } else {
                            voice.set_transcribing(false);
                            emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                        }
                    }
                }
            }
            UiCommand::CancelVoiceRecord => {
                voice.stop_all_audio();
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            }
            UiCommand::Authenticate { url, username, password, totp_code, vault_passphrase, vault_path, bootstrap, pinned_pub_b64, expected_fingerprint, device_name } => {
                let res = async {
                    let api = AuthClient::new(&url).map_err(|e| e.to_string())?;
                    let key_info = api.server_key().await.map_err(|e| e.to_string())?;
                    let eff_pub = if pinned_pub_b64.trim().is_empty() { &key_info.server_ed25519_pub_b64 } else { &pinned_pub_b64 };
                    let expected_fp = fingerprint_hex(&decode_ed25519_pub_b64(eff_pub).map_err(|e| e.to_string())?);
                    if !expected_fingerprint.trim().is_empty() && !expected_fingerprint.eq_ignore_ascii_case(&expected_fp) {
                        return Err("Server fingerprint mismatch".into());
                    }
                    if bootstrap || !key_info.bootstrapped { api.bootstrap(&username, &password).await.map_err(|e| e.to_string())?; }
                    let login = api.login(&username, &password, if totp_code.is_empty() { None } else { Some(totp_code.as_str()) }, Some(&device_name)).await.map_err(|e| e.to_string())?;
                    let identity = DeviceIdentity::generate();
                    let info = DeviceInfo::current_host(native_platform().info().capabilities);
                    let pair = api.pair_device(&login.access_token, &device_name, &info, &identity.public_b64()).await.map_err(|e| e.to_string())?;
                    let profile = NodeProfile {
                        server_url: api.base_url().as_str().trim_end_matches('/').to_string(),
                        username,
                        device_id: pair.device_id,
                        device_name,
                        device_ed25519_seed_b64: STANDARD.encode(identity.seed_bytes()),
                        pinned_server_pub_b64: pair.server_ed25519_pub_b64,
                        server_fingerprint: pair.fingerprint,
                        refresh_token: login.refresh_token.clone(),
                    };
                    profile.save(&vault_path, &vault_passphrase).map_err(|e| e.to_string())?;
                    Ok::<_, String>((profile, login.access_token.clone(), api))
                }.await;
                match res {
                    Ok((profile, access_token, api)) => {
                        remote_plugin_enabled = true;
                        stop_session_node(&mut session).await;
                        let (h, t) = spawn_node_session(&profile, ev_tx.clone(), pending.clone(), egui_ctx.clone(), voice.clone());
                        emit(&ev_tx, &egui_ctx, UiEvent::AuthSuccess { profile: profile.clone() });
                        session = Some(SessionState { profile, access_token, api, node_handle: Some(h), node_task: Some(t) });
                    }
                    Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::AuthError(e)),
                }
            }
            UiCommand::DisconnectNode => {
                voice.node_connected.store(false, Ordering::Release);
                stop_session_node(&mut session).await;
                clear_all_pending(&pending);
            }
            UiCommand::RefreshDevices => if let Some(st) = session.as_ref() {
                if let Ok(api) = AuthClient::new(st.api.base_url().as_str()) {
                    let tok = st.access_token.clone(); let tx = ev_tx.clone(); let ctx = egui_ctx.clone();
                    tokio::spawn(async move { emit(&tx, &ctx, UiEvent::DevicesLoaded(api.list_devices(&tok).await.map_err(|e| e.to_string()))); });
                }
            },
            UiCommand::RevokeDevice { device_id } => if let Some(st) = session.as_ref() {
                if let Ok(api) = AuthClient::new(st.api.base_url().as_str()) {
                    let tok = st.access_token.clone(); let tx = ev_tx.clone(); let ctx = egui_ctx.clone();
                    tokio::spawn(async move { emit(&tx, &ctx, UiEvent::DeviceRevoked(api.revoke_device(&tok, &device_id).await.map(|r| r.device_id).map_err(|e| e.to_string()))); });
                }
            },
            UiCommand::SetupTotp => if let Some(st) = session.as_ref() {
                if let Ok(api) = AuthClient::new(st.api.base_url().as_str()) {
                    let tok = st.access_token.clone(); let tx = ev_tx.clone(); let ctx = egui_ctx.clone();
                    tokio::spawn(async move { emit(&tx, &ctx, UiEvent::TotpSetup(api.setup_totp(&tok).await.map_err(|e| e.to_string()))); });
                }
            },
            UiCommand::EnableTotp { code } => if let Some(st) = session.as_ref() {
                if let Ok(api) = AuthClient::new(st.api.base_url().as_str()) {
                    let tok = st.access_token.clone(); let tx = ev_tx.clone(); let ctx = egui_ctx.clone();
                    tokio::spawn(async move { emit(&tx, &ctx, UiEvent::TotpEnabled(api.enable_totp(&tok, &code).await.map(|r| r.totp_enabled).map_err(|e| e.to_string()))); });
                }
            },
            UiCommand::Logout => {
                voice.node_connected.store(false, Ordering::Release);
                stop_session_node(&mut session).await;
                clear_all_pending(&pending);
                emit(&ev_tx, &egui_ctx, UiEvent::LoggedOut);
            }
        }
    }
}

fn emit_memory_snapshot(local_agent: &Option<Arc<LocalAgent>>, tx: &Sender<UiEvent>, ctx: &egui::Context) {
    let (facts, profile) = if let Some(a) = local_agent.as_ref() {
        (a.memory_facts_snapshot(), a.self_improver_snapshot())
    } else {
        (MemoryStore::load_default().snapshot_facts(), SelfImprover::load_default().profile().clone())
    };
    emit(tx, ctx, UiEvent::MemoryUpdated { facts, profile });
}

fn sample_system_stats() -> SystemStats {
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        let script = "$cpu=(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average; \
                      $os=Get-CimInstance Win32_OperatingSystem; \
                      $tot=[math]::Round($os.TotalVisibleMemorySize/1MB,1); \
                      $used=[math]::Round(($os.TotalVisibleMemorySize-$os.FreePhysicalMemory)/1MB,1); \
                      $b=(Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1).EstimatedChargeRemaining; \
                      Write-Output \"$cpu|$used|$tot|$b\"";
        if let Ok(out) = std::process::Command::new("powershell.exe")
            .args(["-NoProfile", "-NonInteractive", "-Command", script])
            .creation_flags(0x0800_0000)
            .output()
        {
            let s = String::from_utf8_lossy(&out.stdout);
            let parts: Vec<&str> = s.trim().split('|').collect();
            if parts.len() >= 3 {
                return SystemStats {
                    cpu_pct: parts[0].trim().parse().ok(),
                    mem_used_gb: parts[1].trim().parse().ok(),
                    mem_total_gb: parts[2].trim().parse().ok(),
                    disk_free_gb: None,
                    battery_pct: parts.get(3).and_then(|x| x.trim().parse().ok()),
                };
            }
        }
        SystemStats::default()
    }
    #[cfg(not(target_os = "windows"))]
    {
        let mut stats = SystemStats::default();
        if let Ok(mem) = std::fs::read_to_string("/proc/meminfo") {
            let mut total_kb = None::<f32>;
            let mut avail_kb = None::<f32>;
            for line in mem.lines() {
                if let Some(rest) = line.strip_prefix("MemTotal:") {
                    total_kb = rest.split_whitespace().next().and_then(|v| v.parse().ok());
                } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
                    avail_kb = rest.split_whitespace().next().and_then(|v| v.parse().ok());
                }
            }
            if let (Some(t), Some(a)) = (total_kb, avail_kb) {
                stats.mem_total_gb = Some(t / 1_048_576.0);
                stats.mem_used_gb = Some((t - a).max(0.0) / 1_048_576.0);
            }
        }
        for bat in ["BAT0", "BAT1"] {
            if let Ok(cap) = std::fs::read_to_string(format!("/sys/class/power_supply/{bat}/capacity")) {
                if let Ok(pct) = cap.trim().parse::<u8>() {
                    stats.battery_pct = Some(pct);
                    break;
                }
            }
        }
        stats
    }
}

fn run_offline_single(
    platform: &Arc<dyn paradox_platform::PlatformBackend>,
    mem: &mut MemoryStore,
    message: &str,
    source: &str,
) -> Option<(String, String, bool)> {
    if let Some(mem_reply) = mem.handle_memory_command(message) {
        return Some((format!("{source}:MemoryCommand"), mem_reply, true));
    }
    if is_wallpaper_undo_request(message) {
        let (ok, reply) = match mem.previous_wallpaper().map(String::from) {
            Some(prev_path) => {
                let before_now = probe_wallpaper_path();
                let out = execute_system_command(&SystemCommand::SetWallpaper(prev_path.clone()), platform);
                let ok = out.starts_with("Wallpaper verified changed");
                if ok { mem.record_wallpaper_change(before_now.as_deref(), &prev_path); }
                (ok, out)
            }
            None => (false, "No previous wallpaper is saved yet.".into()),
        };
        mem.record_turn(message, &format!("{source}:RevertWallpaper"), TaskDomain::Wallpaper, None, ok, &reply);
        return Some((format!("{source}:RevertWallpaper"), reply, ok));
    }
    let action = route_host_intent(message, &[]);
    let route = format!("{source}:{action:?}");
    let reply = execute_offline_host_action(platform, &action)?;
    let (domain, app) = match &action {
        paradox_node::agent::HostAction::OpenApp(a) | paradox_node::agent::HostAction::SwitchWindow(a) => (TaskDomain::App, Some(a.clone())),
        paradox_node::agent::HostAction::OpenSettings(_) => (TaskDomain::Settings, Some("Settings".into())),
        paradox_node::agent::HostAction::SystemVolume(_) => (TaskDomain::Volume, None),
        _ => (TaskDomain::Settings, None),
    };
    let ok = !reply.starts_with("Could not ") && !reply.contains("failed");
    mem.record_turn(message, &route, domain, app, ok, &reply);
    Some((route, reply, ok))
}

pub fn run_offline_logged(
    platform: &Arc<dyn paradox_platform::PlatformBackend>,
    message: &str,
    source: &str,
) -> Option<String> {
    let mut mem = MemoryStore::load_default();
    let subtasks = decompose_prompt(message);
    let logger = TraceLogger::new(default_log_dir());
    let (route, reply) = if subtasks.len() > 1 {
        let total = subtasks.len();
        let mut ran_any = false;
        let mut receipts = Vec::with_capacity(total);
        for (idx, task) in subtasks.iter().enumerate() {
            let outcome = match run_offline_single(platform, &mut mem, task, source) {
                Some((_, r, true)) => { ran_any = true; SubTaskOutcome::Done(r) }
                Some((_, r, false)) => { ran_any = true; SubTaskOutcome::Failed(r) }
                None => SubTaskOutcome::Failed("Needs configured models.".into()),
            };
            receipts.push(SubTaskReceipt { index: idx + 1, total, instruction: task.clone(), outcome });
        }
        if !ran_any { return None; }
        (format!("{source}:MultiTask({total})"), format_multitask_summary(&receipts))
    } else {
        let (rt, rep, _) = run_offline_single(platform, &mut mem, message, source)?;
        (rt, rep)
    };
    logger.record("chat_turn", serde_json::json!({"message": message, "route": route, "offline": true}));
    logger.record("chat_reply", serde_json::json!({"reply": reply, "offline": true}));
    Some(reply)
}

#[allow(clippy::too_many_arguments)]
fn handle_control_request(
    req: ControlRequest,
    local_agent: &Option<Arc<LocalAgent>>,
    local_platform: &Arc<dyn paradox_platform::PlatformBackend>,
    shared: &Arc<ControlShared>,
    voice: &VoiceRuntime,
    ev_tx: &Sender<UiEvent>,
    egui_ctx: &egui::Context,
) {
    match req {
        ControlRequest::Stop => {
            voice.stop_all_audio();
            if let Some(a) = local_agent.as_ref() { a.cancel_active(); }
            voice.overlay.hide();
            shared.busy.store(false, Ordering::Release);
            emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(ev_tx, egui_ctx, UiEvent::DiagInfo("CTRL", "Stopped via control API".into()));
        }
        ControlRequest::Prompt { message, reply_tx } => {
            let t0 = Instant::now();
            if let Some(agent) = local_agent.clone() {
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                let overlay_h = voice.overlay.clone();
                let shared_c = Arc::clone(shared);
                shared_c.busy.store(true, Ordering::Release);
                tokio::spawn(async move {
                    struct BusyGuard(Arc<ControlShared>);
                    impl Drop for BusyGuard { fn drop(&mut self) { self.0.busy.store(false, Ordering::Release); } }
                    let _busy = BusyGuard(shared_c);
                    let tx_p = tx.clone();
                    let ctx_p = ctx.clone();
                    let outcome = agent
                        .handle_chat_rich_with_hooks(
                            &message,
                            move |text, step, max_steps| { emit(&tx_p, &ctx_p, UiEvent::AgentProgress { text, step: step as u32, max_steps: max_steps as u32 }); },
                            move |ov_ev| match ov_ev {
                                OverlayEvent::Move { x, y, label } => overlay_h.move_to(x, y, label, 900),
                                OverlayEvent::Click { x, y, label } => overlay_h.pulse_click(x, y, label),
                                OverlayEvent::Trail { points, label } => overlay_h.show_trail(points, label),
                            },
                        )
                        .await;
                    let (ok, route, reply) = match outcome {
                        LocalTurnRichOutcome::Reply(rich) => {
                            emit(&tx, &ctx, UiEvent::ChatRichReply { chat_text: rich.chat_text.clone(), tech_detail: rich.tech_detail, language: rich.language });
                            (true, "local_agent".into(), rich.chat_text)
                        }
                        LocalTurnRichOutcome::NeedsCommandApproval { command, reason } => {
                            emit(&tx, &ctx, UiEvent::LocalCommandApproval { command: command.clone(), reason: reason.clone() });
                            (false, "needs_approval".into(), format!("Approval needed for '{command}': {reason}"))
                        }
                    };
                    let _ = reply_tx.send(ControlPromptReply { ok, unlocked: true, route, reply, elapsed_ms: t0.elapsed().as_millis() as u64 });
                });
            } else {
                let plat = Arc::clone(local_platform);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let (ok, route, reply) = match run_offline_logged(&plat, &message, "offline_mcp") {
                        Some(r) => {
                            let rich = format_turn_reply(&message, &r, None, ToneMode::Friend, false);
                            emit(&tx, &ctx, UiEvent::ChatRichReply { chat_text: rich.chat_text.clone(), tech_detail: rich.tech_detail, language: rich.language });
                            let ok = !r.starts_with("Could not ") && !r.contains("failed") && !r.contains('✗');
                            (ok, "offline".into(), rich.chat_text)
                        }
                        None => (false, "unconfigured".into(), "Models are not configured yet — open Models tab.".into()),
                    };
                    let _ = reply_tx.send(ControlPromptReply { ok, unlocked: false, route, reply, elapsed_ms: t0.elapsed().as_millis() as u64 });
                });
            }
        }
    }
}

fn spawn_node_session(
    profile: &NodeProfile,
    ev_tx: Sender<UiEvent>,
    pending: PendingApprovals,
    egui_ctx: egui::Context,
    voice: VoiceRuntime,
) -> (NodeHandle, TokioJoinHandle<()>) {
    let (handle, cancel, control_rx) = NodeClient::channel();
    let (Ok(identity), Ok(pinned_server_pub)) = (profile.device_identity(), profile.pinned_server_pub()) else {
        emit(&ev_tx, &egui_ctx, UiEvent::DiagError("E2EE", "Invalid device identity or server key".into()));
        return (handle, tokio::spawn(async {}));
    };
    let config = NodeConfig {
        server_url: profile.server_url.clone(),
        device_id: profile.device_id.clone(),
        device_name: profile.device_name.clone(),
        identity,
        pinned_server_pub,
        stream_fps: 2.0,
        enable_stream: true,
        auto_reconnect: true,
    };
    let (node_ev_tx, mut node_ev_rx) = tokio::sync::mpsc::unbounded_channel();
    let ftx = ev_tx.clone();
    let fctx = egui_ctx.clone();
    tokio::spawn(async move {
        while let Some(ev) = node_ev_rx.recv().await {
            match ev {
                NodeEvent::Connected { .. } => { voice.node_connected.store(true, Ordering::Release); emit(&ftx, &fctx, UiEvent::Node(ev)); }
                NodeEvent::Disconnected { .. } => { voice.node_connected.store(false, Ordering::Release); voice.cancel_vad_recorder_async(); emit(&ftx, &fctx, UiEvent::Node(ev)); }
                NodeEvent::OverlayCursor { x, y, ref label, ref action, duration_ms } => {
                    if action.eq_ignore_ascii_case("click") || action.eq_ignore_ascii_case("double_click") {
                        voice.overlay.pulse_click(x, y, label.clone());
                    } else {
                        voice.overlay.move_to(x, y, label.clone(), duration_ms);
                    }
                }
                NodeEvent::OverlayTrail { ref points, ref label } => voice.overlay.show_trail(points.clone(), label.clone()),
                NodeEvent::WindowVisibility { visible, .. } => {
                    let my_gen = voice.vis_gen.fetch_add(1, Ordering::AcqRel) + 1;
                    emit(&ftx, &fctx, UiEvent::OverlayHidden(!visible));
                    fctx.send_viewport_cmd(egui::ViewportCommand::Minimized(!visible));
                    if !visible {
                        let vg = Arc::clone(&voice.vis_gen);
                        let txc = ftx.clone();
                        let ctxc = fctx.clone();
                        tokio::spawn(async move {
                            tokio::time::sleep(WINDOW_AUTO_RESTORE_TIMEOUT).await;
                            if vg.load(Ordering::Acquire) == my_gen {
                                ctxc.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
                                emit(&txc, &ctxc, UiEvent::OverlayHidden(false));
                            }
                        });
                    }
                }
                NodeEvent::ChatReply { text, language } => {
                    let lang = ReplyLang::from_pref(&language).unwrap_or_else(|| ReplyLang::detect(&text));
                    emit(&ftx, &fctx, UiEvent::ChatRichReply { chat_text: text, tech_detail: String::new(), language: lang });
                }
                NodeEvent::BargeIn { .. } => { voice.stop_all_audio(); emit(&ftx, &fctx, UiEvent::Node(ev)); }
                other => emit(&ftx, &fctx, UiEvent::Node(other)),
            }
        }
    });
    let approval = Arc::new(UiApprovalCallback { event_tx: ev_tx.clone(), pending, egui_ctx: egui_ctx.clone() });
    let platform: Arc<dyn paradox_platform::PlatformBackend> = Arc::from(native_platform());
    let task = tokio::spawn(async move {
        let _ = NodeClient::run_loop(config, platform, approval, node_ev_tx, cancel, control_rx).await;
    });
    (handle, task)
}

async fn stop_session_node(session: &mut Option<SessionState>) {
    if let Some(st) = session.as_mut() {
        if let Some(h) = st.node_handle.take() { h.disconnect(); }
        if let Some(t) = st.node_task.take() { t.abort(); let _ = t.await; }
    }
}

fn clear_all_pending(pending: &PendingApprovals) {
    if let Ok(mut map) = pending.lock() {
        for (_, tx) in map.drain() { let _ = tx.send(false); }
    }
}
