//! Background Tokio runtime worker communicating with `egui` over non-blocking `mpsc` channels.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use paradox_crypto::{fingerprint_hex, DeviceIdentity};
use paradox_node::{
    decode_ed25519_pub_b64, ApprovalCallback, ApprovalRequest, AuthClient, DeviceInfo, NodeClient,
    NodeConfig, NodeEvent, NodeHandle, NodeProfile, PairedDevice, ServerKeyInfo, TotpSetupResponse,
};
use paradox_platform::native_platform;
use tokio::sync::oneshot;
use tokio::task::JoinHandle as TokioJoinHandle;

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
    SetTarget {
        target: String,
    },
    SendChat {
        message: String,
    },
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
    ChatReply(Result<String, String>),
    DevicesLoaded(Result<Vec<PairedDevice>, String>),
    DeviceRevoked(Result<String, String>),
    TotpSetup(Result<TotpSetupResponse, String>),
    TotpEnabled(Result<bool, String>),
    LoggedOut,
    Info(String),
}

type PendingApprovals = Arc<Mutex<HashMap<String, oneshot::Sender<bool>>>>;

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
    pub fn spawn(egui_ctx: egui::Context) -> Self {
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
                rt.block_on(worker_loop(cmd_rx, ev_tx, egui_ctx));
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

async fn worker_loop(cmd_rx: Receiver<UiCommand>, ev_tx: Sender<UiEvent>, egui_ctx: egui::Context) {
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
    let mut session: Option<SessionState> = None;

    while let Some(cmd) = async_cmd_rx.recv().await {
        match cmd {
            UiCommand::Shutdown => {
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

                    // Hard-block any server key drift from the fingerprint the user reviewed & pinned.
                    let pinned_pub =
                        decode_ed25519_pub_b64(&pinned_pub_b64).map_err(|e| e.to_string())?;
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

                    if bootstrap {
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
                        stop_session_node(&mut session).await;
                        let (handle, task) =
                            spawn_node_session(&profile, ev_tx.clone(), pending.clone(), egui_ctx.clone());
                        let profile_clone = profile.clone();
                        session = Some(SessionState {
                            profile,
                            access_token,
                            api,
                            node_handle: Some(handle),
                            node_task: Some(task),
                        });
                        emit(&ev_tx, &egui_ctx, UiEvent::AuthSuccess { profile: profile_clone });
                        // Preload paired devices list.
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
                    // Verify server key has not drifted before refreshing tokens or connecting.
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
                        stop_session_node(&mut session).await;
                        let (handle, task) =
                            spawn_node_session(&profile, ev_tx.clone(), pending.clone(), egui_ctx.clone());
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
                stop_session_node(&mut session).await;
                clear_all_pending(&pending);
            }

            UiCommand::SendBargeIn { reason } => {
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
                                UiEvent::ChatReply(res.map_err(|e| e.to_string())),
                            );
                        });
                    }
                }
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
                emit(&ev_tx, &egui_ctx, UiEvent::LoggedOut);
            }
        }
    }
}

fn spawn_node_session(
    profile: &NodeProfile,
    ev_tx: Sender<UiEvent>,
    pending: PendingApprovals,
    egui_ctx: egui::Context,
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
        enable_stream: false,
        auto_reconnect: true,
    };

    let (node_ev_tx, mut node_ev_rx) = tokio::sync::mpsc::unbounded_channel();
    let forward_tx = ev_tx.clone();
    let forward_ctx = egui_ctx.clone();
    tokio::spawn(async move {
        while let Some(ev) = node_ev_rx.recv().await {
            emit(&forward_tx, &forward_ctx, UiEvent::Node(ev));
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
