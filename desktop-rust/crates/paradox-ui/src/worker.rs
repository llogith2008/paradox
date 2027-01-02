//! Background Tokio runtime worker communicating with `egui` over non-blocking `mpsc` channels.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use paradox_crypto::{fingerprint_hex, DeviceIdentity};
use paradox_node::agent::{
    decompose_prompt, default_log_dir, detect_local_tts, detect_tinyasr,
    execute_offline_host_action, execute_system_command, format_multitask_summary,
    install_tinyasr_offline, is_voice_stop_phrase, is_wallpaper_undo_request,
    probe_wallpaper_path, route_host_intent, transcribe_wav_local, BloodToolchain,
    CommandPolicyMode, HttpVlmClient, LocalAgent, LocalTts, LocalTtsStatus, LocalTurnOutcome,
    MemoryStore, ModelEndpointConfig, ModelVaultConfig, OverlayEvent, SubTaskOutcome,
    SubTaskReceipt, SystemCommand, TaskDomain, TinyAsrPack, TinyAsrStatus, ToolCapability,
    ToolForge, ToolManifest, TraceLogger, TwoBrainRouter,
};
use paradox_node::{
    decode_ed25519_pub_b64, ApprovalCallback, ApprovalRequest, AuthClient, DeviceInfo, NodeClient,
    NodeConfig, NodeEvent, NodeHandle, NodeProfile, PairedDevice, ServerKeyInfo, TotpSetupResponse,
};
use paradox_platform::{
    compute_rms_dbfs, decode_wav_pcm16, encode_wav_pcm16, native_platform, trim_silence_pcm16,
    AudioPlayer, AudioRecorder, DEFAULT_VAD_SPEECH_DBFS,
};
use tokio::sync::oneshot;
use tokio::task::JoinHandle as TokioJoinHandle;

use crate::control_api::{
    default_control_path, spawn_control_api, ControlPromptReply, ControlRequest, ControlShared,
};
use crate::overlay::CursorOverlayHandle;

const WINDOW_AUTO_RESTORE_TIMEOUT: Duration = Duration::from_secs(4);
const DEFAULT_VOICE_LANG: &str = "en-IN";
const SILENCE_DROP_DBFS: f32 = -90.0;
const VAD_POLL_INTERVAL: Duration = Duration::from_millis(120);
const VAD_ECHO_COOLDOWN: Duration = Duration::from_millis(300);
const VAD_BARGE_IN_COOLDOWN: Duration = Duration::from_millis(500);
const VAD_MAX_UTTERANCE_DURATION: Duration = Duration::from_secs(15);
const VAD_IDLE_RECYCLE_DURATION: Duration = Duration::from_secs(12);
const VAD_TRANSCRIBING_TIMEOUT: Duration = Duration::from_secs(25);
const VAD_TRIM_PAD_MS: u32 = 300;

/// Live voice pipeline state rendered in the Control Deck and Floating Orb.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VoiceUiState {
    Idle,
    Recording,
    Transcribing,
    Speaking,
    Error,
}

/// Commands sent from the UI thread to the background Tokio worker.
pub enum UiCommand {
    FetchServerKey {
        url: String,
    },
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
    UnlockVault {
        vault_path: PathBuf,
        passphrase: String,
    },
    DisconnectNode,
    SendBargeIn {
        reason: String,
    },
    SetStreaming {
        enabled: bool,
    },
    #[allow(dead_code)]
    SetTarget {
        target: String,
    },
    SendChat {
        message: String,
    },
    StartVoiceRecord {
        lang: String,
    },
    StopVoiceRecordAndSend,
    CancelVoiceRecord,
    SetAutoSpeak(bool),
    SetAlwaysOnMic(bool),
    SetTypingActive(bool),
    RefreshDevices,
    RevokeDevice {
        device_id: String,
    },
    SetupTotp,
    EnableTotp {
        code: String,
    },
    Logout,
    ApprovalDecision {
        req_id: String,
        approved: bool,
    },
    UnlockModelVault {
        path: PathBuf,
        passphrase: String,
    },
    SaveModelVault {
        path: PathBuf,
        passphrase: String,
        config: ModelVaultConfig,
    },
    TestModelEndpoint {
        id: String,
        config: ModelEndpointConfig,
    },
    SetCommandPolicyMode(CommandPolicyMode),
    SetRemotePluginEnabled(bool),
    ApprovePendingLocalCommand {
        command: String,
        allow_prefix: bool,
    },
    ForgeListTools,
    ForgeRunTool {
        name: String,
        input_json: String,
    },
    ForgeDeleteTool {
        name: String,
    },
    OpenLogsFolder,
    CheckTinyAsr,
    InstallTinyAsr {
        pack: TinyAsrPack,
    },
    SetTinyAsrPack(TinyAsrPack),
    Shutdown,
}

/// Events pushed from the background Tokio worker back to the UI thread.
pub enum UiEvent {
    ServerKeyFetched(Result<ServerKeyInfo, String>),
    AuthSuccess {
        profile: NodeProfile,
    },
    AuthError(String),
    Node(NodeEvent),
    ApprovalNeeded(ApprovalRequest),
    ApprovalCleared {
        req_id: String,
    },
    TargetUpdated(Result<String, String>),
    ChatReplyResult(Result<String, String>),
    VoiceState(VoiceUiState),
    VoiceTranscript {
        text: String,
        language: String,
        stopped: bool,
    },
    ChatReply {
        text: String,
        language: String,
    },
    AgentProgress {
        text: String,
        step: u32,
        max_steps: u32,
    },
    AudioStatus(String),
    AlwaysOnMicChanged(bool),
    OverlayHidden(bool),
    DevicesLoaded(Result<Vec<PairedDevice>, String>),
    DeviceRevoked(Result<String, String>),
    TotpSetup(Result<TotpSetupResponse, String>),
    TotpEnabled(Result<bool, String>),
    ModelVaultLoaded(ModelVaultConfig),
    ModelVaultSaved,
    ModelVaultError(String),
    ModelTestResult {
        id: String,
        result: Result<u64, String>,
    },
    RemotePluginStateChanged(bool),
    LocalCommandApproval {
        command: String,
        reason: String,
    },
    ForgeToolsLoaded {
        blood: Option<BloodToolchain>,
        tools: Vec<ToolManifest>,
    },
    ForgeToolOutput {
        name: String,
        result: Result<String, String>,
    },
    TinyAsrStatusChanged(TinyAsrStatus),
    LocalTtsStatusChanged(LocalTtsStatus),
    TinyAsrInstallResult(Result<TinyAsrStatus, String>),
    LoggedOut,
    Info(String),
}

type PendingApprovals = Arc<Mutex<HashMap<String, oneshot::Sender<bool>>>>;
type SharedRecorder = Arc<Mutex<Option<AudioRecorder>>>;

#[derive(Clone)]
struct VoiceRuntime {
    player: Arc<AudioPlayer>,
    local_tts: Arc<LocalTts>,
    auto_speak: Arc<AtomicBool>,
    always_on_mic: Arc<AtomicBool>,
    typing_active: Arc<AtomicBool>,
    manual_recording: Arc<AtomicBool>,
    vad_recording: Arc<AtomicBool>,
    vad_starting: Arc<AtomicBool>,
    node_connected: Arc<AtomicBool>,
    local_voice_ready: Arc<AtomicBool>,
    transcribing_since: Arc<Mutex<Option<Instant>>>,
    audio_gen: Arc<AtomicU64>,
    vis_gen: Arc<AtomicU64>,
    recorder: SharedRecorder,
    overlay: CursorOverlayHandle,
}

impl VoiceRuntime {
    fn new(overlay: CursorOverlayHandle) -> Self {
        Self {
            player: Arc::new(AudioPlayer::new()),
            local_tts: Arc::new(LocalTts::new()),
            auto_speak: Arc::new(AtomicBool::new(true)),
            always_on_mic: Arc::new(AtomicBool::new(false)),
            typing_active: Arc::new(AtomicBool::new(false)),
            manual_recording: Arc::new(AtomicBool::new(false)),
            vad_recording: Arc::new(AtomicBool::new(false)),
            vad_starting: Arc::new(AtomicBool::new(false)),
            node_connected: Arc::new(AtomicBool::new(false)),
            local_voice_ready: Arc::new(AtomicBool::new(false)),
            transcribing_since: Arc::new(Mutex::new(None)),
            audio_gen: Arc::new(AtomicU64::new(0)),
            vis_gen: Arc::new(AtomicU64::new(0)),
            recorder: Arc::new(Mutex::new(None)),
            overlay,
        }
    }

    fn set_transcribing(&self, active: bool) {
        if let Ok(mut slot) = self.transcribing_since.lock() {
            *slot = if active { Some(Instant::now()) } else { None };
        }
    }

    fn is_transcribing(&self) -> bool {
        self.transcribing_since
            .lock()
            .ok()
            .and_then(|slot| *slot)
            .is_some()
    }

    fn transcribing_timed_out(&self) -> bool {
        self.transcribing_since
            .lock()
            .ok()
            .and_then(|slot| *slot)
            .map(|since| since.elapsed() >= VAD_TRANSCRIBING_TIMEOUT)
            .unwrap_or(false)
    }

    fn cancel_recorder_async(&self) {
        self.manual_recording.store(false, Ordering::Release);
        self.vad_recording.store(false, Ordering::Release);
        let taken = self
            .recorder
            .lock()
            .ok()
            .and_then(|mut slot| slot.take());
        if let Some(rec) = taken {
            tokio::task::spawn_blocking(move || rec.cancel());
        }
    }

    fn cancel_vad_recorder_async(&self) {
        if !self.vad_recording.load(Ordering::Acquire) {
            return;
        }
        self.vad_recording.store(false, Ordering::Release);
        let taken = self
            .recorder
            .lock()
            .ok()
            .and_then(|mut slot| slot.take());
        if let Some(rec) = taken {
            tokio::task::spawn_blocking(move || rec.cancel());
        }
    }

    fn stop_all_audio(&self) -> u64 {
        let next_gen = self.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
        self.set_transcribing(false);
        self.player.stop();
        self.local_tts.stop();
        self.cancel_recorder_async();
        next_gen
    }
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
            let _ = self.event_tx.send(UiEvent::ApprovalCleared {
                req_id: self.req_id.clone(),
            });
            self.egui_ctx.request_repaint();
        }
    }
}

impl ApprovalCallback for UiApprovalCallback {
    async fn approve(&self, req: &ApprovalRequest) -> bool {
        let (tx, rx) = oneshot::channel();
        {
            let Ok(mut map) = self.pending.lock() else {
                return false;
            };
            map.insert(req.req_id.clone(), tx);
        }
        let mut guard = PendingGuard {
            pending: Arc::clone(&self.pending),
            event_tx: self.event_tx.clone(),
            egui_ctx: self.egui_ctx.clone(),
            req_id: req.req_id.clone(),
            resolved: false,
        };
        if self
            .event_tx
            .send(UiEvent::ApprovalNeeded(req.clone()))
            .is_err()
        {
            return false;
        }
        self.egui_ctx.request_repaint();
        let approved = rx.await.unwrap_or(false);
        guard.resolved = true;
        approved
    }
}

struct SessionState {
    profile: NodeProfile,
    access_token: String,
    api: AuthClient,
    node_handle: Option<NodeHandle>,
    node_task: Option<TokioJoinHandle<()>>,
}

/// Handle owned by `ParadoxApp` to drive the background async runtime.
pub struct WorkerHandle {
    pub cmd_tx: Sender<UiCommand>,
    pub ev_rx: Receiver<UiEvent>,
    thread: Option<JoinHandle<()>>,
}

impl WorkerHandle {
    pub fn spawn(egui_ctx: egui::Context, overlay: CursorOverlayHandle) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::channel::<UiCommand>();
        let (ev_tx, ev_rx) = mpsc::channel::<UiEvent>();

        let thread = std::thread::Builder::new()
            .name("paradox-ui-tokio".into())
            .spawn(move || {
                let rt = match tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(2)
                    .enable_all()
                    .build()
                {
                    Ok(rt) => rt,
                    Err(e) => {
                        let _ = ev_tx.send(UiEvent::AuthError(format!(
                            "failed to initialize async runtime: {e}"
                        )));
                        return;
                    }
                };
                rt.block_on(worker_loop(cmd_rx, ev_tx, egui_ctx, overlay));
            })
            .expect("spawn paradox-ui worker thread");

        Self {
            cmd_tx,
            ev_rx,
            thread: Some(thread),
        }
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

fn emit(tx: &Sender<UiEvent>, ctx: &egui::Context, ev: UiEvent) {
    let _ = tx.send(ev);
    ctx.request_repaint();
}

async fn worker_loop(
    cmd_rx: Receiver<UiCommand>,
    ev_tx: Sender<UiEvent>,
    egui_ctx: egui::Context,
    overlay: CursorOverlayHandle,
) {
    let (async_cmd_tx, mut async_cmd_rx) = tokio::sync::mpsc::unbounded_channel::<UiCommand>();
    // Bridge blocking std::sync::mpsc receiver onto a lightweight forwarder task.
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
    let voice = VoiceRuntime::new(overlay);
    let mut voice_lang = DEFAULT_VOICE_LANG.to_string();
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
    let mut tinyasr_pack = TinyAsrPack::Auto;
    let mut policy_mode = CommandPolicyMode::AutonomousSafe;
    let mut remote_plugin_enabled = false;
    let mut echo_cooldown_until: Option<Instant> = None;
    let control_shared = Arc::new(ControlShared::new(voice.auto_speak.load(Ordering::Acquire)));
    let (ctrl_tx, mut ctrl_rx) = tokio::sync::mpsc::unbounded_channel::<ControlRequest>();
    let _control_guard = match spawn_control_api(
        default_control_path(),
        Arc::clone(&control_shared),
        ctrl_tx,
    )
    .await
    {
        Ok(g) => Some(g),
        Err(e) => {
            tracing::warn!("Loopback control API unavailable: {e}");
            None
        }
    };
    // Windows has built-in offline SAPI fallback; bundled TinyASR enables instant offline voice on Linux too.
    voice
        .local_voice_ready
        .store(cfg!(windows), Ordering::Release);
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
    emit(
        &ev_tx,
        &egui_ctx,
        UiEvent::Info(format!("Trace logs: {}", default_log_dir().display())),
    );
    let mut vad_tick = tokio::time::interval(VAD_POLL_INTERVAL);
    vad_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    loop {
        let cmd = tokio::select! {
            maybe_cmd = async_cmd_rx.recv() => {
                match maybe_cmd {
                    Some(c) => c,
                    None => break,
                }
            }
            maybe_ctrl = ctrl_rx.recv() => {
                if let Some(ctrl_req) = maybe_ctrl {
                    handle_control_request(
                        ctrl_req,
                        &local_agent,
                        &local_platform,
                        &control_shared,
                        &voice,
                        &ev_tx,
                        &egui_ctx,
                    );
                }
                continue;
            }
            _ = vad_tick.tick() => {
                poll_always_on_vad(
                    &voice,
                    &mut echo_cooldown_until,
                    &session,
                    &local_agent,
                    &local_platform,
                    tinyasr_pack,
                    &voice_lang,
                    &ev_tx,
                    &egui_ctx,
                )
                .await;
                continue;
            }
        };
        match cmd {
            UiCommand::Shutdown => {
                voice.node_connected.store(false, Ordering::Release);
                voice.vis_gen.fetch_add(1, Ordering::AcqRel);
                voice.stop_all_audio();
                if let Some(agent) = local_agent.as_ref() {
                    agent.cancel_active();
                }
                voice.overlay.hide();
                stop_session_node(&mut session).await;
                clear_all_pending(&pending);
                break;
            }

            UiCommand::ApprovalDecision { req_id, approved } => {
                if let Ok(mut map) = pending.lock() {
                    if let Some(tx) = map.remove(&req_id) {
                        let _ = tx.send(approved);
                    }
                }
            }

            UiCommand::FetchServerKey { url } => {
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::spawn(async move {
                    let res = async {
                        let client = AuthClient::new(&url).map_err(|e| e.to_string())?;
                        client.server_key().await.map_err(|e| e.to_string())
                    }
                    .await;
                    emit(&tx, &ctx, UiEvent::ServerKeyFetched(res));
                });
            }

            UiCommand::Authenticate {
                url,
                username,
                password,
                totp_code,
                vault_passphrase,
                vault_path,
                bootstrap,
                pinned_pub_b64,
                expected_fingerprint,
                device_name,
            } => {
                let auth_res = async {
                    if vault_passphrase.is_empty() {
                        return Err("Vault passphrase is required.".to_string());
                    }
                    let api = AuthClient::new(&url).map_err(|e| e.to_string())?;
                    let key_info = api.server_key().await.map_err(|e| e.to_string())?;

                    // Auto-pin server Ed25519 key on streamlined username/password sign-in,
                    // while still rejecting key drift if an explicit fingerprint was pinned.
                    let effective_pub_b64 = if pinned_pub_b64.trim().is_empty() {
                        key_info.server_ed25519_pub_b64.clone()
                    } else {
                        pinned_pub_b64.clone()
                    };
                    let pinned_pub =
                        decode_ed25519_pub_b64(&effective_pub_b64).map_err(|e| e.to_string())?;
                    let expected_fp = fingerprint_hex(&pinned_pub);
                    if !expected_fingerprint.trim().is_empty()
                        && !expected_fingerprint.eq_ignore_ascii_case(&expected_fp)
                    {
                        return Err(
                            "Server Ed25519 fingerprint does not match pinned key (aborting)."
                                .into(),
                        );
                    }
                    if !key_info.fingerprint.eq_ignore_ascii_case(&expected_fp) {
                        return Err(
                            "Server key changed since inspection! Refusing to authenticate.".into(),
                        );
                    }

                    if bootstrap || !key_info.bootstrapped {
                        api.bootstrap(&username, &password)
                            .await
                            .map_err(|e| e.to_string())?;
                    }

                    let totp_opt = if totp_code.trim().is_empty() {
                        None
                    } else {
                        Some(totp_code.trim())
                    };
                    let dev_label = if device_name.trim().is_empty() {
                        "paradox-desktop"
                    } else {
                        device_name.trim()
                    };
                    let login = api
                        .login(&username, &password, totp_opt, Some(dev_label))
                        .await
                        .map_err(|e| e.to_string())?;

                    let identity = DeviceIdentity::generate();
                    let platform = native_platform();
                    let info = DeviceInfo::current_host(platform.info().capabilities);
                    let pair = api
                        .pair_device(&login.access_token, dev_label, &info, &identity.public_b64())
                        .await
                        .map_err(|e| e.to_string())?;

                    let pair_pub = decode_ed25519_pub_b64(&pair.server_ed25519_pub_b64)
                        .map_err(|e| e.to_string())?;
                    if fingerprint_hex(&pair_pub) != expected_fp {
                        return Err(
                            "Server key changed during device pairing! Aborting.".into(),
                        );
                    }

                    let profile = NodeProfile {
                        server_url: api.base_url().as_str().trim_end_matches('/').to_string(),
                        username,
                        device_id: pair.device_id,
                        device_name: dev_label.to_string(),
                        device_ed25519_seed_b64: STANDARD.encode(identity.seed_bytes()),
                        pinned_server_pub_b64: pair.server_ed25519_pub_b64,
                        server_fingerprint: pair.fingerprint,
                        refresh_token: login.refresh_token.clone(),
                    };
                    profile
                        .save(&vault_path, &vault_passphrase)
                        .map_err(|e| e.to_string())?;
                    Ok((profile, login.access_token.clone(), api))
                }
                .await;

                match auth_res {
                    Ok((profile, access_token, api)) => {
                        remote_plugin_enabled = true;
                        emit(&ev_tx, &egui_ctx, UiEvent::RemotePluginStateChanged(true));
                        stop_session_node(&mut session).await;
                        let (handle, task) = spawn_node_session(
                            &profile,
                            ev_tx.clone(),
                            pending.clone(),
                            egui_ctx.clone(),
                            voice.clone(),
                        );
                        let profile_clone = profile.clone();
                        session = Some(SessionState {
                            profile,
                            access_token,
                            api,
                            node_handle: Some(handle),
                            node_task: Some(task),
                        });
                        emit(&ev_tx, &egui_ctx, UiEvent::AuthSuccess { profile: profile_clone });
                        if let Some(st) = session.as_ref() {
                            let api = AuthClient::new(st.api.base_url().as_str()).ok();
                            let tok = st.access_token.clone();
                            let tx = ev_tx.clone();
                            let ctx = egui_ctx.clone();
                            if let Some(api) = api {
                                tokio::spawn(async move {
                                    let res = api
                                        .list_devices(&tok)
                                        .await
                                        .map_err(|e| e.to_string());
                                    emit(&tx, &ctx, UiEvent::DevicesLoaded(res));
                                });
                            }
                        }
                    }
                    Err(err) => {
                        emit(&ev_tx, &egui_ctx, UiEvent::AuthError(err));
                    }
                }
            }

            UiCommand::UnlockVault {
                vault_path,
                passphrase,
            } => {
                let res = async {
                    let mut profile =
                        NodeProfile::load(&vault_path, &passphrase).map_err(|e| e.to_string())?;
                    let api = AuthClient::new(&profile.server_url).map_err(|e| e.to_string())?;
                    let key_info = api.server_key().await.map_err(|e| e.to_string())?;
                    if !key_info
                        .fingerprint
                        .eq_ignore_ascii_case(&profile.server_fingerprint)
                    {
                        return Err(
                            "Server Ed25519 key mismatch against pinned vault key! Connection refused."
                                .into(),
                        );
                    }
                    let refreshed = api
                        .refresh(&profile.refresh_token)
                        .await
                        .map_err(|e| format!("Session expired or revoked; sign in again ({e})"))?;
                    profile.refresh_token = refreshed.refresh_token.clone();
                    profile
                        .save(&vault_path, &passphrase)
                        .map_err(|e| e.to_string())?;
                    Ok((profile, refreshed.access_token.clone(), api))
                }
                .await;

                match res {
                    Ok((profile, access_token, api)) => {
                        remote_plugin_enabled = true;
                        emit(&ev_tx, &egui_ctx, UiEvent::RemotePluginStateChanged(true));
                        stop_session_node(&mut session).await;
                        let (handle, task) = spawn_node_session(
                            &profile,
                            ev_tx.clone(),
                            pending.clone(),
                            egui_ctx.clone(),
                            voice.clone(),
                        );
                        let profile_clone = profile.clone();
                        session = Some(SessionState {
                            profile,
                            access_token,
                            api,
                            node_handle: Some(handle),
                            node_task: Some(task),
                        });
                        emit(&ev_tx, &egui_ctx, UiEvent::AuthSuccess { profile: profile_clone });
                        if let Some(st) = session.as_ref() {
                            let api = AuthClient::new(st.api.base_url().as_str()).ok();
                            let tok = st.access_token.clone();
                            let tx = ev_tx.clone();
                            let ctx = egui_ctx.clone();
                            if let Some(api) = api {
                                tokio::spawn(async move {
                                    let res = api
                                        .list_devices(&tok)
                                        .await
                                        .map_err(|e| e.to_string());
                                    emit(&tx, &ctx, UiEvent::DevicesLoaded(res));
                                });
                            }
                        }
                    }
                    Err(err) => {
                        emit(&ev_tx, &egui_ctx, UiEvent::AuthError(err));
                    }
                }
            }

            UiCommand::DisconnectNode => {
                voice.node_connected.store(false, Ordering::Release);
                voice.vis_gen.fetch_add(1, Ordering::AcqRel);
                voice.stop_all_audio();
                voice.overlay.hide();
                stop_session_node(&mut session).await;
                clear_all_pending(&pending);
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            }

            UiCommand::SendBargeIn { reason } => {
                voice.stop_all_audio();
                voice.overlay.hide();
                if let Some(agent) = local_agent.as_ref() {
                    agent.cancel_active();
                }
                echo_cooldown_until = Some(Instant::now() + VAD_BARGE_IN_COOLDOWN);
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&ev_tx, &egui_ctx, UiEvent::AudioStatus("Stopped".into()));
                clear_all_pending(&pending);
                if let Some(st) = session.as_ref() {
                    if let Some(h) = st.node_handle.as_ref() {
                        let _ = h.send_barge_in(reason.clone());
                    }
                    let api = AuthClient::new(st.api.base_url().as_str()).ok();
                    let tok = st.access_token.clone();
                    let dev_id = st.profile.device_id.clone();
                    if let Some(api) = api {
                        tokio::spawn(async move {
                            let _ = api.barge_in(&tok, &dev_id, &reason).await;
                        });
                    }
                }
            }

            UiCommand::SetStreaming { enabled } => {
                if let Some(st) = session.as_ref() {
                    if let Some(h) = st.node_handle.as_ref() {
                        let _ = h.set_streaming(enabled);
                    }
                }
            }

            UiCommand::SetTarget { target } => {
                if let Some(st) = session.as_ref() {
                    let api = AuthClient::new(st.api.base_url().as_str()).ok();
                    let tok = st.access_token.clone();
                    let mapped = if target == "local" {
                        st.profile.device_id.clone()
                    } else {
                        "cloud".to_string()
                    };
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    if let Some(api) = api {
                        tokio::spawn(async move {
                            let res = api
                                .set_target(&tok, &mapped)
                                .await
                                .map(|r| r.default_target)
                                .map_err(|e| e.to_string());
                            emit(&tx, &ctx, UiEvent::TargetUpdated(res));
                        });
                    }
                }
            }

            UiCommand::SendChat { message } => {
                if let Some(agent) = local_agent.clone() {
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    let overlay_h = voice.overlay.clone();
                    let voice_c = voice.clone();
                    tokio::spawn(async move {
                        let tx_p = tx.clone();
                        let ctx_p = ctx.clone();
                        let outcome = agent
                            .handle_chat_with_hooks(
                                &message,
                                move |text, step, max_steps| {
                                    emit(
                                        &tx_p,
                                        &ctx_p,
                                        UiEvent::AgentProgress {
                                            text,
                                            step: step as u32,
                                            max_steps: max_steps as u32,
                                        },
                                    );
                                },
                                move |ov_ev| match ov_ev {
                                    OverlayEvent::Move { x, y, label } => {
                                        overlay_h.move_to(x, y, label, 900);
                                    }
                                    OverlayEvent::Click { x, y, label } => {
                                        overlay_h.pulse_click(x, y, label);
                                    }
                                    OverlayEvent::Trail { points, label } => {
                                        overlay_h.show_trail(points, label);
                                    }
                                },
                            )
                            .await;
                        if agent.take_forge_updated() {
                            let blood = agent.forge().blood_status().cloned();
                            let tools = agent.forge().list_tools();
                            emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood, tools });
                        }
                        let speak_opt = match outcome {
                            LocalTurnOutcome::Reply(reply) => {
                                emit(&tx, &ctx, UiEvent::ChatReplyResult(Ok(reply.clone())));
                                Some(reply)
                            }
                            LocalTurnOutcome::NeedsCommandApproval { command, reason } => {
                                emit(
                                    &tx,
                                    &ctx,
                                    UiEvent::LocalCommandApproval { command, reason },
                                );
                                emit(
                                    &tx,
                                    &ctx,
                                    UiEvent::ChatReplyResult(Ok(
                                        "Waiting for command approval…".into(),
                                    )),
                                );
                                Some("Approval needed before running that command.".into())
                            }
                        };
                        if let Some(reply_txt) = speak_opt {
                            if voice_c.auto_speak.load(Ordering::Acquire) {
                                let my_gen = voice_c.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                                voice_c.cancel_vad_recorder_async();
                                if voice_c.local_tts.speak_async(&reply_txt).is_ok() {
                                    let status_msg = if detect_local_tts().bundled {
                                        "Speaking (Piper)…".into()
                                    } else {
                                        "Speaking locally…".into()
                                    };
                                    emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Speaking));
                                    emit(&tx, &ctx, UiEvent::AudioStatus(status_msg));
                                    let tts = Arc::clone(&voice_c.local_tts);
                                    let audio_gen = Arc::clone(&voice_c.audio_gen);
                                    let tx_s = tx.clone();
                                    let ctx_s = ctx.clone();
                                    tokio::spawn(async move {
                                        while audio_gen.load(Ordering::Acquire) == my_gen {
                                            tokio::time::sleep(Duration::from_millis(120)).await;
                                            if audio_gen.load(Ordering::Acquire) != my_gen {
                                                break;
                                            }
                                            if !tts.is_speaking() {
                                                emit(&tx_s, &ctx_s, UiEvent::VoiceState(VoiceUiState::Idle));
                                                emit(&tx_s, &ctx_s, UiEvent::AudioStatus("Ready".into()));
                                                break;
                                            }
                                        }
                                    });
                                }
                            }
                        }
                    });
                } else if remote_plugin_enabled {
                    if let Some(st) = session.as_ref() {
                        let api = AuthClient::new(st.api.base_url().as_str()).ok();
                        let tok = st.access_token.clone();
                        let tx = ev_tx.clone();
                        let ctx = egui_ctx.clone();
                        if let Some(api) = api {
                            tokio::spawn(async move {
                                let res = api.send_chat(&tok, &message).await.map(|v| {
                                    v.get("assistant_message")
                                        .and_then(|m| m.get("content"))
                                        .and_then(|c| c.as_str())
                                        .map(str::to_string)
                                        .unwrap_or_else(|| v.to_string())
                                });
                                emit(
                                    &tx,
                                    &ctx,
                                    UiEvent::ChatReplyResult(res.map_err(|e| e.to_string())),
                                );
                            });
                        } else {
                            emit(
                                &ev_tx,
                                &egui_ctx,
                                UiEvent::ChatReplyResult(Err(
                                    "Remote Cloud VM client could not be initialized.".into(),
                                )),
                            );
                        }
                    } else {
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::ChatReplyResult(Err(
                                "Remote Cloud VM is enabled but not signed in yet. Open Security to sign in, or configure local models in Models."
                                    .into(),
                            )),
                        );
                    }
                } else {
                    if let Some(reply) = run_offline_logged(&local_platform, &message, "offline_typed") {
                        emit(&ev_tx, &egui_ctx, UiEvent::ChatReplyResult(Ok(reply)));
                    } else {
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::ChatReplyResult(Err(
                                "No local model configured yet. Open the Models tab to add/unlock your API keys, or enable Remote Cloud VM in Security."
                                    .into(),
                            )),
                        );
                    }
                }
            }

            UiCommand::UnlockModelVault { path, passphrase } => {
                match ModelVaultConfig::load(&path, &passphrase) {
                    Ok(cfg) => {
                        policy_mode = cfg.policy_mode;
                        remote_plugin_enabled = cfg.remote_plugin_enabled;
                        match TwoBrainRouter::from_vault(&cfg) {
                            Ok(router) => {
                                local_agent = Some(Arc::new(LocalAgent::new(
                                    Arc::clone(&local_platform),
                                    Arc::new(router),
                                    policy_mode,
                                    Arc::clone(&forge),
                                )));
                                control_shared.vault_unlocked.store(true, Ordering::Release);
                                voice.local_voice_ready.store(true, Ordering::Release);
                                emit(
                                    &ev_tx,
                                    &egui_ctx,
                                    UiEvent::RemotePluginStateChanged(remote_plugin_enabled),
                                );
                                emit(&ev_tx, &egui_ctx, UiEvent::ModelVaultLoaded(cfg));
                            }
                            Err(e) => emit(
                                &ev_tx,
                                &egui_ctx,
                                UiEvent::ModelVaultError(format!("Model router init failed: {e}")),
                            ),
                        }
                    }
                    Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::ModelVaultError(e.to_string())),
                }
            }

            UiCommand::SaveModelVault {
                path,
                passphrase,
                mut config,
            } => {
                config.policy_mode = policy_mode;
                config.remote_plugin_enabled = remote_plugin_enabled;
                match config.save(&path, &passphrase) {
                    Ok(()) => match TwoBrainRouter::from_vault(&config) {
                        Ok(router) => {
                            local_agent = Some(Arc::new(LocalAgent::new(
                                Arc::clone(&local_platform),
                                Arc::new(router),
                                policy_mode,
                                Arc::clone(&forge),
                            )));
                            control_shared.vault_unlocked.store(true, Ordering::Release);
                            voice.local_voice_ready.store(true, Ordering::Release);
                            emit(&ev_tx, &egui_ctx, UiEvent::ModelVaultSaved);
                            emit(&ev_tx, &egui_ctx, UiEvent::ModelVaultLoaded(config));
                        }
                        Err(e) => emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::ModelVaultError(format!(
                                "Saved vault, but router init failed: {e}"
                            )),
                        ),
                    },
                    Err(e) => emit(&ev_tx, &egui_ctx, UiEvent::ModelVaultError(e.to_string())),
                }
            }

            UiCommand::TestModelEndpoint { id, config } => {
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::spawn(async move {
                    let res = HttpVlmClient::test_endpoint(&config)
                        .await
                        .map_err(|e| e.to_string());
                    emit(&tx, &ctx, UiEvent::ModelTestResult { id, result: res });
                });
            }

            UiCommand::SetCommandPolicyMode(mode) => {
                policy_mode = mode;
                if let Some(agent) = local_agent.as_ref() {
                    agent.set_policy_mode(mode);
                }
                emit(
                    &ev_tx,
                    &egui_ctx,
                    UiEvent::Info(format!("Command policy set to {}", mode.label())),
                );
            }

            UiCommand::SetRemotePluginEnabled(enabled) => {
                remote_plugin_enabled = enabled;
                if !enabled {
                    voice.node_connected.store(false, Ordering::Release);
                    stop_session_node(&mut session).await;
                    clear_all_pending(&pending);
                }
                emit(
                    &ev_tx,
                    &egui_ctx,
                    UiEvent::RemotePluginStateChanged(enabled),
                );
            }

            UiCommand::ApprovePendingLocalCommand {
                command,
                allow_prefix,
            } => {
                if let Some(agent) = local_agent.clone() {
                    if allow_prefix {
                        agent.allow_prefix_for_session(&command);
                    }
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    tokio::task::spawn_blocking(move || {
                        let out = agent.run_terminal_confirmed(&command);
                        emit(&tx, &ctx, UiEvent::ChatReplyResult(Ok(out)));
                    });
                }
            }

            UiCommand::ForgeListTools => {
                let forge_c = Arc::clone(&forge);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let blood = forge_c.blood_status().cloned();
                    let tools = forge_c.list_tools();
                    emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood, tools });
                });
            }

            UiCommand::ForgeRunTool { name, input_json } => {
                let forge_c = Arc::clone(&forge);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let res = serde_json::from_str::<serde_json::Value>(if input_json.trim().is_empty() {
                        "{}"
                    } else {
                        &input_json
                    })
                    .map_err(|e| format!("invalid JSON input: {e}"))
                    .and_then(|val| {
                        forge_c
                            .execute_tool(&name, val)
                            .map(|v| serde_json::to_string_pretty(&v).unwrap_or_else(|_| v.to_string()))
                            .map_err(|e| e.to_string())
                    });
                    emit(&tx, &ctx, UiEvent::ForgeToolOutput { name, result: res });
                });
            }

            UiCommand::ForgeDeleteTool { name } => {
                let forge_c = Arc::clone(&forge);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let res = forge_c.delete_tool(&name);
                    if let Err(e) = res {
                        emit(
                            &tx,
                            &ctx,
                            UiEvent::ForgeToolOutput {
                                name,
                                result: Err(e.to_string()),
                            },
                        );
                    }
                    let blood = forge_c.blood_status().cloned();
                    let tools = forge_c.list_tools();
                    emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood, tools });
                });
            }

            UiCommand::OpenLogsFolder => {
                let dir = default_log_dir();
                let _ = std::fs::create_dir_all(&dir);
                let path_s = dir.to_string_lossy().into_owned();
                if let Err(e) = local_platform.open_app(&path_s) {
                    emit(
                        &ev_tx,
                        &egui_ctx,
                        UiEvent::Info(format!("Could not open logs folder ({path_s}): {e}")),
                    );
                }
            }

            UiCommand::CheckTinyAsr => {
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

            UiCommand::SetTinyAsrPack(pack) => {
                tinyasr_pack = pack;
                emit(
                    &ev_tx,
                    &egui_ctx,
                    UiEvent::Info(format!("TinyASR voice pack set to {}", pack.label())),
                );
            }

            UiCommand::InstallTinyAsr { pack } => {
                tinyasr_pack = pack;
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                let ready_flag = Arc::clone(&voice.local_voice_ready);
                tokio::spawn(async move {
                    let res = install_tinyasr_offline(pack).await;
                    match res {
                        Ok(st) => {
                            ready_flag.store(st.installed || cfg!(windows), Ordering::Release);
                            emit(&tx, &ctx, UiEvent::TinyAsrStatusChanged(st.clone()));
                            emit(&tx, &ctx, UiEvent::TinyAsrInstallResult(Ok(st)));
                        }
                        Err(e) => {
                            emit(
                                &tx,
                                &ctx,
                                UiEvent::TinyAsrInstallResult(Err(e.to_string())),
                            );
                        }
                    }
                });
            }

            UiCommand::SetAutoSpeak(enabled) => {
                voice.auto_speak.store(enabled, Ordering::Release);
                control_shared.auto_speak.store(enabled, Ordering::Release);
                if !enabled {
                    voice.audio_gen.fetch_add(1, Ordering::AcqRel);
                    voice.player.stop();
                    voice.local_tts.stop();
                    emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                }
                emit(
                    &ev_tx,
                    &egui_ctx,
                    UiEvent::AudioStatus(if enabled {
                        "Auto-speak ON".into()
                    } else {
                        "Auto-speak OFF".into()
                    }),
                );
            }

            UiCommand::SetTypingActive(active) => {
                voice.typing_active.store(active, Ordering::Release);
                if active {
                    voice.cancel_vad_recorder_async();
                }
            }

            UiCommand::SetAlwaysOnMic(enabled) => {
                if enabled && !AudioRecorder::supports_live_vad() {
                    voice.always_on_mic.store(false, Ordering::Release);
                    emit(&ev_tx, &egui_ctx, UiEvent::AlwaysOnMicChanged(false));
                    emit(
                        &ev_tx,
                        &egui_ctx,
                        UiEvent::AudioStatus(
                            "Hands-free VAD requires Windows mic (use MIC / Ctrl+Space)".into(),
                        ),
                    );
                } else {
                    voice.always_on_mic.store(enabled, Ordering::Release);
                    if !enabled {
                        voice.cancel_vad_recorder_async();
                        if !voice.manual_recording.load(Ordering::Acquire)
                            && !voice.player.is_playing()
                            && !voice.is_transcribing()
                        {
                            emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                        }
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus("Auto-mic muted".into()),
                        );
                    } else {
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus("Auto-mic ON".into()),
                        );
                    }
                }
            }

            UiCommand::StartVoiceRecord { lang } => {
                if !lang.trim().is_empty() {
                    voice_lang = lang.trim().to_string();
                }
                // Starting manual voice input immediately interrupts playback and any VAD listener.
                let my_gen = voice.stop_all_audio();
                voice.manual_recording.store(true, Ordering::Release);
                let start_res = tokio::task::spawn_blocking(AudioRecorder::start).await;
                match start_res {
                    Ok(Ok(rec)) => {
                        if voice.audio_gen.load(Ordering::Acquire) != my_gen {
                            voice.manual_recording.store(false, Ordering::Release);
                            tokio::task::spawn_blocking(move || rec.cancel());
                            continue;
                        }
                        if let Ok(mut slot) = voice.recorder.lock() {
                            if let Some(prev) = slot.replace(rec) {
                                tokio::task::spawn_blocking(move || prev.cancel());
                            }
                        }
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::VoiceState(VoiceUiState::Recording),
                        );
                        emit(&ev_tx, &egui_ctx, UiEvent::AudioStatus("Listening...".into()));
                    }
                    Ok(Err(e)) => {
                        voice.manual_recording.store(false, Ordering::Release);
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus(format!("Mic error: {e}")),
                        );
                    }
                    Err(e) => {
                        voice.manual_recording.store(false, Ordering::Release);
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus(format!("Mic task failed: {e}")),
                        );
                    }
                }
            }

            UiCommand::StopVoiceRecordAndSend => {
                let was_vad = voice.vad_recording.swap(false, Ordering::AcqRel);
                voice.manual_recording.store(false, Ordering::Release);
                let maybe_rec = voice
                    .recorder
                    .lock()
                    .ok()
                    .and_then(|mut slot| slot.take());
                let Some(rec) = maybe_rec else {
                    emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    continue;
                };

                let my_gen = voice.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                voice.set_transcribing(true);
                emit(
                    &ev_tx,
                    &egui_ctx,
                    UiEvent::VoiceState(VoiceUiState::Transcribing),
                );
                emit(
                    &ev_tx,
                    &egui_ctx,
                    UiEvent::AudioStatus("Processing voice...".into()),
                );

                let encoded = tokio::task::spawn_blocking(move || rec.stop_and_encode_wav()).await;
                if voice.audio_gen.load(Ordering::Acquire) != my_gen {
                    continue;
                }
                let wav_bytes = match encoded {
                    Ok(Ok(bytes)) => bytes,
                    Ok(Err(e)) => {
                        voice.set_transcribing(false);
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus(format!("Recording failed: {e}")),
                        );
                        continue;
                    }
                    Err(e) => {
                        voice.set_transcribing(false);
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus(format!("Recording task failed: {e}")),
                        );
                        continue;
                    }
                };

                let wav_bytes = match decode_wav_pcm16(&wav_bytes) {
                    Ok((rate, samples)) => {
                        if was_vad {
                            let trimmed = trim_silence_pcm16(
                                &samples,
                                rate,
                                DEFAULT_VAD_SPEECH_DBFS,
                                VAD_TRIM_PAD_MS,
                            );
                            if trimmed.is_empty() {
                                voice.set_transcribing(false);
                                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                                continue;
                            }
                            encode_wav_pcm16(trimmed, rate)
                        } else if samples.is_empty()
                            || compute_rms_dbfs(&samples) <= SILENCE_DROP_DBFS
                        {
                            voice.set_transcribing(false);
                            emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                            emit(
                                &ev_tx,
                                &egui_ctx,
                                UiEvent::AudioStatus("No audio signal detected".into()),
                            );
                            continue;
                        } else {
                            wav_bytes
                        }
                    }
                    Err(e) => {
                        voice.set_transcribing(false);
                        emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            &ev_tx,
                            &egui_ctx,
                            UiEvent::AudioStatus(format!("Invalid WAV captured: {e}")),
                        );
                        continue;
                    }
                };

                let byte_len = wav_bytes.len();
                let mode = if was_vad { "vad" } else { "ptt" };
                if local_agent.is_some() || voice.local_voice_ready.load(Ordering::Acquire) {
                    dispatch_local_voice_clip(
                        wav_bytes,
                        voice_lang.clone(),
                        my_gen,
                        local_agent.clone(),
                        Arc::clone(&local_platform),
                        tinyasr_pack,
                        voice.clone(),
                        ev_tx.clone(),
                        egui_ctx.clone(),
                    );
                } else {
                    let sent = session
                        .as_ref()
                        .and_then(|st| st.node_handle.as_ref())
                        .map(|h| h.send_audio(wav_bytes, voice_lang.clone(), mode.into()));
                    match sent {
                        Some(Ok(())) => {
                            emit(
                                &ev_tx,
                                &egui_ctx,
                                UiEvent::AudioStatus(format!("Sent {byte_len} B encrypted voice")),
                            );
                        }
                        Some(Err(e)) => {
                            voice.set_transcribing(false);
                            emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                            emit(
                                &ev_tx,
                                &egui_ctx,
                                UiEvent::AudioStatus(format!("Voice send failed: {e}")),
                            );
                        }
                        None => {
                            voice.set_transcribing(false);
                            emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                            emit(
                                &ev_tx,
                                &egui_ctx,
                                UiEvent::AudioStatus(
                                    "Install Telegram TinyASR in Models (no API key needed)".into(),
                                ),
                            );
                        }
                    }
                }
            }

            UiCommand::CancelVoiceRecord => {
                voice.stop_all_audio();
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&ev_tx, &egui_ctx, UiEvent::AudioStatus("Voice cancelled".into()));
            }

            UiCommand::RefreshDevices => {
                if let Some(st) = session.as_ref() {
                    let api = AuthClient::new(st.api.base_url().as_str()).ok();
                    let tok = st.access_token.clone();
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    if let Some(api) = api {
                        tokio::spawn(async move {
                            let res = api.list_devices(&tok).await.map_err(|e| e.to_string());
                            emit(&tx, &ctx, UiEvent::DevicesLoaded(res));
                        });
                    }
                }
            }

            UiCommand::RevokeDevice { device_id } => {
                if let Some(st) = session.as_ref() {
                    let api = AuthClient::new(st.api.base_url().as_str()).ok();
                    let tok = st.access_token.clone();
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    if let Some(api) = api {
                        tokio::spawn(async move {
                            let res = api
                                .revoke_device(&tok, &device_id)
                                .await
                                .map(|r| r.device_id)
                                .map_err(|e| e.to_string());
                            emit(&tx, &ctx, UiEvent::DeviceRevoked(res));
                        });
                    }
                }
            }

            UiCommand::SetupTotp => {
                if let Some(st) = session.as_ref() {
                    let api = AuthClient::new(st.api.base_url().as_str()).ok();
                    let tok = st.access_token.clone();
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    if let Some(api) = api {
                        tokio::spawn(async move {
                            let res = api.setup_totp(&tok).await.map_err(|e| e.to_string());
                            emit(&tx, &ctx, UiEvent::TotpSetup(res));
                        });
                    }
                }
            }

            UiCommand::EnableTotp { code } => {
                if let Some(st) = session.as_ref() {
                    let api = AuthClient::new(st.api.base_url().as_str()).ok();
                    let tok = st.access_token.clone();
                    let tx = ev_tx.clone();
                    let ctx = egui_ctx.clone();
                    if let Some(api) = api {
                        tokio::spawn(async move {
                            let res = api
                                .enable_totp(&tok, &code)
                                .await
                                .map(|r| r.totp_enabled)
                                .map_err(|e| e.to_string());
                            emit(&tx, &ctx, UiEvent::TotpEnabled(res));
                        });
                    }
                }
            }

            UiCommand::Logout => {
                voice.node_connected.store(false, Ordering::Release);
                voice.vis_gen.fetch_add(1, Ordering::AcqRel);
                voice.stop_all_audio();
                voice.overlay.hide();
                if let Some(st) = session.take() {
                    if let Some(h) = st.node_handle {
                        h.disconnect();
                    }
                    if let Some(t) = st.node_task {
                        t.abort();
                    }
                    let _ = st.api.logout(&st.access_token).await;
                }
                clear_all_pending(&pending);
                emit(&ev_tx, &egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&ev_tx, &egui_ctx, UiEvent::LoggedOut);
            }
        }
    }
}

fn run_offline_single(
    platform: &Arc<dyn paradox_platform::PlatformBackend>,
    mem: &mut MemoryStore,
    message: &str,
    source: &str,
) -> Option<(String, String, bool)> {
    // 1. Pure local memory commands ("remember that ...", "show memory", "forget ...", "what did you just do").
    if let Some(mem_reply) = mem.handle_memory_command(message) {
        return Some((format!("{source}:MemoryCommand"), mem_reply, true));
    }

    // 2. Native wallpaper undo BEFORE keyword search so "change back to previous wallpaper"
    // never picks a random image from Downloads.
    if is_wallpaper_undo_request(message) {
        let (ok, reply) = match mem.previous_wallpaper().map(String::from) {
            Some(prev_path) => {
                let before_now = probe_wallpaper_path();
                let out = execute_system_command(
                    &SystemCommand::SetWallpaper(prev_path.clone()),
                    platform,
                );
                let ok = out.starts_with("Wallpaper verified changed");
                if ok {
                    mem.record_wallpaper_change(before_now.as_deref(), &prev_path);
                }
                (ok, out)
            }
            None => (
                false,
                "No previous wallpaper is saved in local memory yet. Name an image file (e.g. 'set wallpaper to minato') to switch natively.".into(),
            ),
        };
        mem.record_turn(
            message,
            &format!("{source}:RevertWallpaper"),
            TaskDomain::Wallpaper,
            None,
            ok,
            &reply,
        );
        return Some((format!("{source}:RevertWallpaper"), reply, ok));
    }

    let action = route_host_intent(message, &[]);
    let route = format!("{source}:{action:?}");
    let wp_before = if matches!(action, paradox_node::agent::HostAction::SystemControl(SystemCommand::SetWallpaper(_))) {
        probe_wallpaper_path()
    } else {
        None
    };
    let reply = execute_offline_host_action(platform, &action)?;
    if let Some(rest) = reply.strip_prefix("Wallpaper verified changed to '") {
        let new_wp = rest.trim_end_matches("'.");
        if !new_wp.is_empty() {
            mem.record_wallpaper_change(wp_before.as_deref(), new_wp);
        }
    }
    let (domain, app) = match &action {
        paradox_node::agent::HostAction::OpenApp(a)
        | paradox_node::agent::HostAction::SwitchWindow(a) => (TaskDomain::App, Some(a.clone())),
        paradox_node::agent::HostAction::OpenSettings(_) => {
            (TaskDomain::Settings, Some("Settings".into()))
        }
        paradox_node::agent::HostAction::SystemVolume(_) => (TaskDomain::Volume, None),
        _ if route.contains("Brightness") => (TaskDomain::Brightness, None),
        _ if route.contains("Wallpaper") => (TaskDomain::Wallpaper, None),
        _ => (TaskDomain::Settings, None),
    };
    let ok = !reply.starts_with("Could not ") && !reply.contains("failed");
    mem.record_turn(message, &route, domain, app, ok, &reply);
    Some((route, reply, ok))
}

fn run_offline_logged(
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
                Some((_, r, true)) => {
                    ran_any = true;
                    SubTaskOutcome::Done(r)
                }
                Some((_, r, false)) => {
                    ran_any = true;
                    SubTaskOutcome::Failed(r)
                }
                None => SubTaskOutcome::Failed(
                    "Requires unlocked Models tab (AI/GUI task).".into(),
                ),
            };
            receipts.push(SubTaskReceipt {
                index: idx + 1,
                total,
                instruction: task.clone(),
                outcome,
            });
        }
        if !ran_any {
            return None;
        }
        (format!("{source}:MultiTask({total})"), format_multitask_summary(&receipts))
    } else {
        let (rt, rep, _ok) = run_offline_single(platform, &mut mem, message, source)?;
        (rt, rep)
    };

    logger.record(
        "chat_turn",
        serde_json::json!({
            "message": message.chars().take(400).collect::<String>(),
            "effective": message.chars().take(400).collect::<String>(),
            "route": route,
            "offline": true,
        }),
    );
    logger.record(
        "chat_reply",
        serde_json::json!({
            "reply": reply.chars().take(500).collect::<String>(),
            "offline": true,
        }),
    );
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
            if let Some(agent) = local_agent.as_ref() {
                agent.cancel_active();
            }
            voice.overlay.hide();
            shared.busy.store(false, Ordering::Release);
            emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(
                ev_tx,
                egui_ctx,
                UiEvent::Info("Stopped via loopback control API.".into()),
            );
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
                    impl Drop for BusyGuard {
                        fn drop(&mut self) {
                            self.0.busy.store(false, Ordering::Release);
                        }
                    }
                    let _busy = BusyGuard(shared_c);
                    let tx_p = tx.clone();
                    let ctx_p = ctx.clone();
                    let outcome = agent
                        .handle_chat_with_hooks(
                            &message,
                            move |text, step, max_steps| {
                                emit(
                                    &tx_p,
                                    &ctx_p,
                                    UiEvent::AgentProgress {
                                        text,
                                        step: step as u32,
                                        max_steps: max_steps as u32,
                                    },
                                );
                            },
                            move |ov_ev| match ov_ev {
                                OverlayEvent::Move { x, y, label } => {
                                    overlay_h.move_to(x, y, label, 900);
                                }
                                OverlayEvent::Click { x, y, label } => {
                                    overlay_h.pulse_click(x, y, label);
                                }
                                OverlayEvent::Trail { points, label } => {
                                    overlay_h.show_trail(points, label);
                                }
                            },
                        )
                        .await;
                    let (ok, route, reply) = match outcome {
                        LocalTurnOutcome::Reply(r) => {
                            emit(&tx, &ctx, UiEvent::ChatReplyResult(Ok(r.clone())));
                            (true, "local_agent".into(), r)
                        }
                        LocalTurnOutcome::NeedsCommandApproval { command, reason } => {
                            emit(
                                &tx,
                                &ctx,
                                UiEvent::LocalCommandApproval {
                                    command: command.clone(),
                                    reason: reason.clone(),
                                },
                            );
                            (
                                false,
                                "needs_approval".into(),
                                format!("Approval needed for '{command}': {reason}"),
                            )
                        }
                    };
                    let _ = reply_tx.send(ControlPromptReply {
                        ok,
                        unlocked: true,
                        route,
                        reply,
                        elapsed_ms: t0.elapsed().as_millis() as u64,
                    });
                });
            } else {
                let plat = Arc::clone(local_platform);
                let tx = ev_tx.clone();
                let ctx = egui_ctx.clone();
                tokio::task::spawn_blocking(move || {
                    let (ok, route, reply) =
                        match run_offline_logged(&plat, &message, "offline_mcp") {
                            Some(r) => {
                                emit(&tx, &ctx, UiEvent::ChatReplyResult(Ok(r.clone())));
                                let ok = !r.starts_with("Could not ")
                                    && !r.contains("failed")
                                    && !r.contains('✗');
                                (ok, "offline".into(), r)
                            }
                            None => (
                                false,
                                "locked".into(),
                                "Model vault is locked — unlock the Models tab for AI chat/cursor tasks."
                                    .into(),
                            ),
                        };
                    let _ = reply_tx.send(ControlPromptReply {
                        ok,
                        unlocked: false,
                        route,
                        reply,
                        elapsed_ms: t0.elapsed().as_millis() as u64,
                    });
                });
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn dispatch_local_voice_clip(
    wav_bytes: Vec<u8>,
    lang: String,
    my_gen: u64,
    agent: Option<Arc<LocalAgent>>,
    platform: Arc<dyn paradox_platform::PlatformBackend>,
    tinyasr_pack: TinyAsrPack,
    voice: VoiceRuntime,
    tx: Sender<UiEvent>,
    ctx: egui::Context,
) {
    tokio::spawn(async move {
        let stt_res = transcribe_wav_local(&wav_bytes, &lang, tinyasr_pack).await;
        if voice.audio_gen.load(Ordering::Acquire) != my_gen {
            return;
        }
        let text = match stt_res {
            Ok(t) => t,
            Err(e) => {
                voice.set_transcribing(false);
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Error));
                emit(&tx, &ctx, UiEvent::AudioStatus(format!("STT error: {e}")));
                return;
            }
        };
        if text.trim().is_empty() {
            voice.set_transcribing(false);
            emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(&tx, &ctx, UiEvent::AudioStatus("No speech detected".into()));
            return;
        }
        let stopped = is_voice_stop_phrase(&text);
        let lang_for_tts = lang.clone();
        emit(
            &tx,
            &ctx,
            UiEvent::VoiceTranscript {
                text: text.clone(),
                language: lang,
                stopped,
            },
        );
        if stopped {
            if let Some(a) = agent.as_ref() {
                a.cancel_active();
            }
            voice.stop_all_audio();
            emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(&tx, &ctx, UiEvent::AudioStatus("Stopped by voice".into()));
            return;
        }

        voice.set_transcribing(false);
        let speak_reply = if let Some(agent) = agent {
            let tx_p = tx.clone();
            let ctx_p = ctx.clone();
            let overlay_h = voice.overlay.clone();
            let outcome = agent
                .handle_chat_with_hooks(
                    &text,
                    move |p_text, step, max_steps| {
                        emit(
                            &tx_p,
                            &ctx_p,
                            UiEvent::AgentProgress {
                                text: p_text,
                                step: step as u32,
                                max_steps: max_steps as u32,
                            },
                        );
                    },
                    move |ov_ev| match ov_ev {
                        OverlayEvent::Move { x, y, label } => {
                            overlay_h.move_to(x, y, label, 900);
                        }
                        OverlayEvent::Click { x, y, label } => {
                            overlay_h.pulse_click(x, y, label);
                        }
                        OverlayEvent::Trail { points, label } => {
                            overlay_h.show_trail(points, label);
                        }
                    },
                )
                .await;

            if agent.take_forge_updated() {
                let blood = agent.forge().blood_status().cloned();
                let tools = agent.forge().list_tools();
                emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood, tools });
            }

            match outcome {
                LocalTurnOutcome::Reply(reply) => {
                    emit(&tx, &ctx, UiEvent::ChatReplyResult(Ok(reply.clone())));
                    reply
                }
                LocalTurnOutcome::NeedsCommandApproval { command, reason } => {
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::LocalCommandApproval { command, reason },
                    );
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::ChatReplyResult(Ok("Waiting for command approval…".into())),
                    );
                    "Approval needed before running that command.".into()
                }
            }
        } else {
            // Zero-API offline OS routing when model vault is locked (logged to JSONL + memory.json).
            let reply = run_offline_logged(&platform, &text, "offline_voice").unwrap_or_else(|| {
                format!(
                    "Offline voice heard: \"{text}\". Unlock Models in the Models tab for AI chat/cursor tasks."
                )
            });
            emit(&tx, &ctx, UiEvent::ChatReplyResult(Ok(reply.clone())));
            reply
        };

        if voice.auto_speak.load(Ordering::Acquire)
            && voice.audio_gen.load(Ordering::Acquire) == my_gen
        {
            voice.cancel_vad_recorder_async();
            match voice
                .local_tts
                .speak_async_with_lang(&speak_reply, &lang_for_tts)
            {
                Ok(()) => {
                    let msg = if detect_local_tts().bundled {
                        "Speaking (Piper)…".into()
                    } else {
                        "Speaking locally…".into()
                    };
                    emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Speaking));
                    emit(&tx, &ctx, UiEvent::AudioStatus(msg));
                    let tts = Arc::clone(&voice.local_tts);
                    let audio_gen = Arc::clone(&voice.audio_gen);
                    let tx_s = tx.clone();
                    let ctx_s = ctx.clone();
                    tokio::spawn(async move {
                        while audio_gen.load(Ordering::Acquire) == my_gen {
                            tokio::time::sleep(Duration::from_millis(120)).await;
                            if audio_gen.load(Ordering::Acquire) != my_gen {
                                break;
                            }
                            if !tts.is_speaking() {
                                emit(&tx_s, &ctx_s, UiEvent::VoiceState(VoiceUiState::Idle));
                                emit(&tx_s, &ctx_s, UiEvent::AudioStatus("Ready".into()));
                                break;
                            }
                        }
                    });
                }
                Err(e) => {
                    emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    emit(&tx, &ctx, UiEvent::AudioStatus(format!("TTS unavailable: {e}")));
                }
            }
        } else {
            emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(&tx, &ctx, UiEvent::AudioStatus("Ready".into()));
        }
    });
}

#[allow(clippy::too_many_arguments)]
async fn poll_always_on_vad(
    voice: &VoiceRuntime,
    echo_cooldown_until: &mut Option<Instant>,
    session: &Option<SessionState>,
    local_agent: &Option<Arc<LocalAgent>>,
    local_platform: &Arc<dyn paradox_platform::PlatformBackend>,
    tinyasr_pack: TinyAsrPack,
    voice_lang: &str,
    ev_tx: &Sender<UiEvent>,
    egui_ctx: &egui::Context,
) {
    let voice_ready =
        voice.node_connected.load(Ordering::Acquire) || voice.local_voice_ready.load(Ordering::Acquire);
    if !voice.always_on_mic.load(Ordering::Acquire)
        || !voice_ready
        || voice.typing_active.load(Ordering::Acquire)
    {
        voice.cancel_vad_recorder_async();
        return;
    }

    if !AudioRecorder::supports_live_vad() {
        voice.always_on_mic.store(false, Ordering::Release);
        emit(ev_tx, egui_ctx, UiEvent::AlwaysOnMicChanged(false));
        emit(
            ev_tx,
            egui_ctx,
            UiEvent::AudioStatus(
                "Hands-free VAD requires Windows mic (use MIC / Ctrl+Space)".into(),
            ),
        );
        return;
    }

    // Echo guard: immediately drop any active VAD capture while PARADOX is speaking.
    if voice.player.is_playing() || voice.local_tts.is_speaking() {
        *echo_cooldown_until = Some(Instant::now() + VAD_ECHO_COOLDOWN);
        voice.cancel_vad_recorder_async();
        return;
    }
    if let Some(until) = *echo_cooldown_until {
        if Instant::now() < until {
            return;
        }
        *echo_cooldown_until = None;
    }

    if voice.is_transcribing() {
        if voice.transcribing_timed_out() {
            voice.set_transcribing(false);
            emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(ev_tx, egui_ctx, UiEvent::AudioStatus("Ready".into()));
        } else {
            return;
        }
    }

    if voice.manual_recording.load(Ordering::Acquire)
        || voice.vad_starting.load(Ordering::Acquire)
    {
        return;
    }

    if voice.vad_recording.load(Ordering::Acquire) {
        enum VadAction {
            KeepListening,
            SendClip(AudioRecorder),
            RecycleIdle(AudioRecorder),
        }

        let action = voice
            .recorder
            .lock()
            .ok()
            .map(|mut slot| match slot.as_ref() {
                None => {
                    voice.vad_recording.store(false, Ordering::Release);
                    VadAction::KeepListening
                }
                Some(rec) => {
                    let ready = rec.is_utterance_ready();
                    let heard = rec.heard_speech();
                    let elapsed = rec.elapsed();
                    if ready || (heard && elapsed >= VAD_MAX_UTTERANCE_DURATION) {
                        voice.vad_recording.store(false, Ordering::Release);
                        match slot.take() {
                            Some(taken) => VadAction::SendClip(taken),
                            None => VadAction::KeepListening,
                        }
                    } else if !heard && elapsed >= VAD_IDLE_RECYCLE_DURATION {
                        voice.vad_recording.store(false, Ordering::Release);
                        match slot.take() {
                            Some(taken) => VadAction::RecycleIdle(taken),
                            None => VadAction::KeepListening,
                        }
                    } else {
                        VadAction::KeepListening
                    }
                }
            })
            .unwrap_or(VadAction::KeepListening);

        match action {
            VadAction::KeepListening => {}
            VadAction::RecycleIdle(rec) => {
                // Silent idle recycle: zero network traffic and bounded RAM usage.
                tokio::task::spawn_blocking(move || rec.cancel());
            }
            VadAction::SendClip(rec) => {
                let my_gen = voice.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                let encoded = tokio::task::spawn_blocking(move || rec.stop_and_encode_wav()).await;
                let voice_ready_now = voice.node_connected.load(Ordering::Acquire)
                    || voice.local_voice_ready.load(Ordering::Acquire);
                if voice.audio_gen.load(Ordering::Acquire) != my_gen
                    || voice.player.is_playing()
                    || voice.local_tts.is_speaking()
                    || voice.typing_active.load(Ordering::Acquire)
                    || !voice.always_on_mic.load(Ordering::Acquire)
                    || !voice_ready_now
                {
                    return;
                }
                let Ok(Ok(wav_bytes)) = encoded else {
                    emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    return;
                };
                let Ok((rate, samples)) = decode_wav_pcm16(&wav_bytes) else {
                    emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    return;
                };
                let trimmed = trim_silence_pcm16(
                    &samples,
                    rate,
                    DEFAULT_VAD_SPEECH_DBFS,
                    VAD_TRIM_PAD_MS,
                );
                if trimmed.is_empty() {
                    return;
                }
                let wav_bytes = encode_wav_pcm16(trimmed, rate);
                let byte_len = wav_bytes.len();
                voice.set_transcribing(true);
                emit(
                    ev_tx,
                    egui_ctx,
                    UiEvent::VoiceState(VoiceUiState::Transcribing),
                );
                emit(
                    ev_tx,
                    egui_ctx,
                    UiEvent::AudioStatus("Processing voice...".into()),
                );
                if local_agent.is_some() || voice.local_voice_ready.load(Ordering::Acquire) {
                    dispatch_local_voice_clip(
                        wav_bytes,
                        voice_lang.to_string(),
                        my_gen,
                        local_agent.clone(),
                        Arc::clone(local_platform),
                        tinyasr_pack,
                        voice.clone(),
                        ev_tx.clone(),
                        egui_ctx.clone(),
                    );
                } else {
                    let sent = session
                        .as_ref()
                        .and_then(|st| st.node_handle.as_ref())
                        .map(|h| h.send_audio(wav_bytes, voice_lang.to_string(), "vad".into()));
                    match sent {
                        Some(Ok(())) => {
                            emit(
                                ev_tx,
                                egui_ctx,
                                UiEvent::AudioStatus(format!("Sent {byte_len} B encrypted voice")),
                            );
                        }
                        Some(Err(e)) => {
                            voice.set_transcribing(false);
                            emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                            emit(
                                ev_tx,
                                egui_ctx,
                                UiEvent::AudioStatus(format!("Voice send failed: {e}")),
                            );
                        }
                        None => {
                            voice.set_transcribing(false);
                            emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                        }
                    }
                }
            }
        }
        return;
    }

    // No active recorder: start a passive hands-free VAD listener without racing other starts.
    if voice
        .vad_starting
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    let my_gen = voice.audio_gen.load(Ordering::Acquire);
    let voice_clone = voice.clone();
    let tx = ev_tx.clone();
    let ctx = egui_ctx.clone();
    tokio::spawn(async move {
        let start_res = tokio::task::spawn_blocking(AudioRecorder::start).await;
        match start_res {
            Ok(Ok(rec)) => {
                let still_valid = voice_clone.audio_gen.load(Ordering::Acquire) == my_gen
                    && voice_clone.always_on_mic.load(Ordering::Acquire)
                    && (voice_clone.node_connected.load(Ordering::Acquire)
                        || voice_clone.local_voice_ready.load(Ordering::Acquire))
                    && !voice_clone.manual_recording.load(Ordering::Acquire)
                    && !voice_clone.player.is_playing()
                    && !voice_clone.local_tts.is_speaking()
                    && !voice_clone.is_transcribing();
                if !still_valid {
                    tokio::task::spawn_blocking(move || rec.cancel());
                } else if let Ok(mut slot) = voice_clone.recorder.lock() {
                    if slot.is_some() {
                        tokio::task::spawn_blocking(move || rec.cancel());
                    } else {
                        *slot = Some(rec);
                        voice_clone.vad_recording.store(true, Ordering::Release);
                        emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Recording));
                        emit(
                            &tx,
                            &ctx,
                            UiEvent::AudioStatus("Listening (hands-free)...".into()),
                        );
                    }
                } else {
                    tokio::task::spawn_blocking(move || rec.cancel());
                }
            }
            Ok(Err(e)) => {
                // Disable auto-mic once on missing/unavailable hardware to avoid retry spam.
                voice_clone.always_on_mic.store(false, Ordering::Release);
                emit(&tx, &ctx, UiEvent::AlwaysOnMicChanged(false));
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(
                    &tx,
                    &ctx,
                    UiEvent::AudioStatus(format!("Auto-mic paused (no mic): {e}")),
                );
            }
            Err(e) => {
                voice_clone.always_on_mic.store(false, Ordering::Release);
                emit(&tx, &ctx, UiEvent::AlwaysOnMicChanged(false));
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(
                    &tx,
                    &ctx,
                    UiEvent::AudioStatus(format!("Auto-mic task failed: {e}")),
                );
            }
        }
        voice_clone.vad_starting.store(false, Ordering::Release);
    });
}

fn handle_node_event_side_effects(
    ev: NodeEvent,
    tx: &Sender<UiEvent>,
    ctx: &egui::Context,
    voice: &VoiceRuntime,
) {
    match ev {
        NodeEvent::Connected { .. } => {
            voice.node_connected.store(true, Ordering::Release);
            emit(tx, ctx, UiEvent::Node(ev));
        }
        NodeEvent::Disconnected { .. } => {
            voice.node_connected.store(false, Ordering::Release);
            voice.cancel_vad_recorder_async();
            voice.set_transcribing(false);
            emit(tx, ctx, UiEvent::Node(ev));
        }
        NodeEvent::OverlayCursor {
            x,
            y,
            ref label,
            ref action,
            duration_ms,
        } => {
            if action.eq_ignore_ascii_case("click") || action.eq_ignore_ascii_case("double_click") {
                voice.overlay.pulse_click(x, y, label.clone());
            } else {
                voice.overlay.move_to(x, y, label.clone(), duration_ms);
            }
            emit(tx, ctx, UiEvent::Node(ev));
        }
        NodeEvent::OverlayTrail {
            ref points,
            ref label,
        } => {
            voice.overlay.show_trail(points.clone(), label.clone());
            emit(tx, ctx, UiEvent::Node(ev));
        }
        NodeEvent::WindowVisibility {
            visible,
            ref reason,
        } => {
            let my_gen = voice.vis_gen.fetch_add(1, Ordering::AcqRel) + 1;
            emit(tx, ctx, UiEvent::OverlayHidden(!visible));
            ctx.send_viewport_cmd(egui::ViewportCommand::Minimized(!visible));
            ctx.request_repaint();
            if !visible {
                let vis_gen = Arc::clone(&voice.vis_gen);
                let tx_clone = tx.clone();
                let ctx_clone = ctx.clone();
                let reason_note = reason.clone();
                tokio::spawn(async move {
                    tokio::time::sleep(WINDOW_AUTO_RESTORE_TIMEOUT).await;
                    if vis_gen.load(Ordering::Acquire) == my_gen {
                        ctx_clone.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
                        emit(&tx_clone, &ctx_clone, UiEvent::OverlayHidden(false));
                        emit(
                            &tx_clone,
                            &ctx_clone,
                            UiEvent::Info(format!(
                                "Window auto-restored after 4s safety timeout ({reason_note})"
                            )),
                        );
                    }
                });
            }
            emit(tx, ctx, UiEvent::Node(ev));
        }
        NodeEvent::VoiceTranscript {
            text,
            language,
            stopped,
        } => {
            emit(
                tx,
                ctx,
                UiEvent::VoiceTranscript {
                    text: text.clone(),
                    language,
                    stopped,
                },
            );
            if stopped {
                voice.stop_all_audio();
                emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(
                    tx,
                    ctx,
                    UiEvent::AudioStatus("Voice stop phrase detected".into()),
                );
            } else if text.trim().is_empty() {
                voice.set_transcribing(false);
                emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(tx, ctx, UiEvent::AudioStatus("No speech detected".into()));
            }
        }
        NodeEvent::ChatReply { text, language } => {
            emit(tx, ctx, UiEvent::ChatReply { text, language });
            if !voice.auto_speak.load(Ordering::Acquire) {
                voice.set_transcribing(false);
                emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            }
        }
        NodeEvent::AgentProgress {
            text,
            step,
            max_steps,
        } => {
            emit(
                tx,
                ctx,
                UiEvent::AgentProgress {
                    text,
                    step,
                    max_steps,
                },
            );
        }
        NodeEvent::AudioReceived { meta, wav_bytes } => {
            voice.set_transcribing(false);
            if voice.auto_speak.load(Ordering::Acquire) {
                voice.cancel_vad_recorder_async();
                let my_gen = voice.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                match voice.player.play_wav_async(wav_bytes) {
                    Ok(()) => {
                        emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Speaking));
                        emit(tx, ctx, UiEvent::AudioStatus("Speaking reply...".into()));
                        let player = Arc::clone(&voice.player);
                        let audio_gen = Arc::clone(&voice.audio_gen);
                        let tx_clone = tx.clone();
                        let ctx_clone = ctx.clone();
                        tokio::spawn(async move {
                            while audio_gen.load(Ordering::Acquire) == my_gen {
                                tokio::time::sleep(Duration::from_millis(120)).await;
                                if audio_gen.load(Ordering::Acquire) != my_gen {
                                    break;
                                }
                                if !player.is_playing() {
                                    emit(&tx_clone, &ctx_clone, UiEvent::VoiceState(VoiceUiState::Idle));
                                    emit(&tx_clone, &ctx_clone, UiEvent::AudioStatus("Ready".into()));
                                    break;
                                }
                            }
                        });
                    }
                    Err(e) => {
                        emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            tx,
                            ctx,
                            UiEvent::AudioStatus(format!("Audio playback failed: {e}")),
                        );
                    }
                }
            } else {
                emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(
                    tx,
                    ctx,
                    UiEvent::AudioStatus("Audio received (auto-speak muted)".into()),
                );
            }
            // Drop raw WAV bytes after playback trigger so UI thread never retains large buffers.
            emit(
                tx,
                ctx,
                UiEvent::Node(NodeEvent::AudioReceived {
                    meta,
                    wav_bytes: Vec::new(),
                }),
            );
        }
        NodeEvent::BargeIn { .. } => {
            voice.stop_all_audio();
            emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(
                tx,
                ctx,
                UiEvent::AudioStatus("Stopped by barge-in".into()),
            );
            emit(tx, ctx, UiEvent::Node(ev));
        }
        other => {
            emit(tx, ctx, UiEvent::Node(other));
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
    let identity = match profile.device_identity() {
        Ok(id) => id,
        Err(e) => {
            emit(
                &ev_tx,
                &egui_ctx,
                UiEvent::Node(NodeEvent::Error(format!("invalid device identity: {e}"))),
            );
            let dummy = tokio::spawn(async {});
            return (handle, dummy);
        }
    };
    let pinned_server_pub = match profile.pinned_server_pub() {
        Ok(k) => k,
        Err(e) => {
            emit(
                &ev_tx,
                &egui_ctx,
                UiEvent::Node(NodeEvent::Error(format!("invalid pinned server key: {e}"))),
            );
            let dummy = tokio::spawn(async {});
            return (handle, dummy);
        }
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
    let forward_tx = ev_tx.clone();
    let forward_ctx = egui_ctx.clone();
    tokio::spawn(async move {
        while let Some(ev) = node_ev_rx.recv().await {
            handle_node_event_side_effects(ev, &forward_tx, &forward_ctx, &voice);
        }
    });

    let approval = Arc::new(UiApprovalCallback {
        event_tx: ev_tx.clone(),
        pending,
        egui_ctx: egui_ctx.clone(),
    });
    let platform: Arc<dyn paradox_platform::PlatformBackend> = Arc::from(native_platform());

    let task = tokio::spawn(async move {
        if let Err(err) =
            NodeClient::run_loop(config, platform, approval, node_ev_tx, cancel, control_rx).await
        {
            emit(
                &ev_tx,
                &egui_ctx,
                UiEvent::Info(format!("Node session stopped: {err}")),
            );
        }
    });

    (handle, task)
}

async fn stop_session_node(session: &mut Option<SessionState>) {
    if let Some(st) = session.as_mut() {
        if let Some(h) = st.node_handle.take() {
            h.disconnect();
        }
        if let Some(t) = st.node_task.take() {
            t.abort();
            let _ = t.await;
        }
    }
}

fn clear_all_pending(pending: &PendingApprovals) {
    if let Ok(mut map) = pending.lock() {
        for (_id, tx) in map.drain() {
            let _ = tx.send(false);
        }
    }
}
