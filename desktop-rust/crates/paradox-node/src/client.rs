//! Encrypted `pnp/1` WebSocket node client with approval gating, delta streaming, and barge-in.

use std::future::Future;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use futures_util::{SinkExt, StreamExt};
use paradox_crypto::{fingerprint_hex, ClientHandshake, CryptoError, DeviceIdentity, SessionCipher};
use paradox_platform::{dispatch_action, PlatformBackend, TileDeltaTracker};
use paradox_proto::{
    encode_delta_payload, FrameDeltaMeta, NodeMessage, ServerHello, MSG_DELTA, MSG_JSON,
};
use serde_json::{json, Value};
use tokio::sync::{mpsc, RwLock};
use tokio::task::JoinHandle;
use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;
use tokio_tungstenite::tungstenite::protocol::CloseFrame;
use tokio_tungstenite::tungstenite::Message;
use tokio_util::sync::CancellationToken;

use crate::error::NodeError;
use crate::url_guard::ws_url_from_http;

const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(10);
const INITIAL_BACKOFF: Duration = Duration::from_secs(1);
const MAX_BACKOFF: Duration = Duration::from_secs(30);
const MIN_HEARTBEAT_MS: u64 = 1_000;
const MAX_HEARTBEAT_MS: u64 = 120_000;
const DEFAULT_HEARTBEAT_MS: u64 = 15_000;
const DEFAULT_STREAM_FPS: f32 = 2.0;

/// Interactive approval prompt forwarded to the user when `SafetyProbe` flags an RPC.
#[derive(Debug, Clone)]
pub struct ApprovalRequest {
    pub req_id: String,
    pub action: String,
    pub args: Value,
    pub risk_tier: String,
    pub reason: String,
}

/// Callback invoked for RPC actions that require explicit human confirmation.
pub trait ApprovalCallback: Send + Sync {
    fn approve(&self, req: &ApprovalRequest) -> impl Future<Output = bool> + Send;
}

/// Fail-closed approval handler that denies every confirmation-gated action.
#[derive(Debug, Default, Clone, Copy)]
pub struct AutoDenyApproval;

impl ApprovalCallback for AutoDenyApproval {
    async fn approve(&self, _req: &ApprovalRequest) -> bool {
        false
    }
}

/// Test-only helper that approves every confirmation-gated action.
#[derive(Debug, Default, Clone, Copy)]
pub struct AutoApproveForTest;

impl ApprovalCallback for AutoApproveForTest {
    async fn approve(&self, _req: &ApprovalRequest) -> bool {
        true
    }
}

/// Telemetry and lifecycle events emitted by [`NodeClient`].
#[derive(Debug, Clone)]
pub enum NodeEvent {
    Connecting,
    Connected {
        session_id: String,
        server_fingerprint: String,
        heartbeat_ms: u64,
    },
    FrameSent {
        skipped: bool,
        bytes: usize,
        byte_savings_rate: f64,
        change_ratio: f64,
    },
    RpcHandled {
        req_id: String,
        action: String,
        ok: bool,
        latency_ms: f64,
        denied: bool,
    },
    BargeIn {
        reason: String,
    },
    LatencyMs(f64),
    Disconnected {
        reason: String,
    },
    Error(String),
}

/// Configuration for connecting a paired desktop device to `/ws/node`.
pub struct NodeConfig {
    pub server_url: String,
    pub device_id: String,
    pub device_name: String,
    pub identity: DeviceIdentity,
    pub pinned_server_pub: [u8; 32],
    pub stream_fps: f32,
    pub enable_stream: bool,
    pub auto_reconnect: bool,
}

impl std::fmt::Debug for NodeConfig {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("NodeConfig")
            .field("server_url", &self.server_url)
            .field("device_id", &self.device_id)
            .field("device_name", &self.device_name)
            .field("identity", &self.identity)
            .field("server_fingerprint", &fingerprint_hex(&self.pinned_server_pub))
            .field("stream_fps", &self.stream_fps)
            .field("enable_stream", &self.enable_stream)
            .field("auto_reconnect", &self.auto_reconnect)
            .finish()
    }
}

/// Control commands sent from UI/CLI callers to an active [`NodeClient`].
#[derive(Debug, Clone)]
pub enum NodeControl {
    SendBargeIn(String),
    SetStreaming(bool),
    Disconnect,
}

/// Cloneable control handle for interacting with a running [`NodeClient`].
#[derive(Clone)]
pub struct NodeHandle {
    control_tx: mpsc::Sender<NodeControl>,
    cancel: CancellationToken,
}

impl NodeHandle {
    /// Immediately cancel local queued/awaiting-approval work and emit an encrypted `barge_in`.
    pub fn send_barge_in(&self, reason: impl Into<String>) -> Result<(), NodeError> {
        self.control_tx
            .try_send(NodeControl::SendBargeIn(reason.into()))
            .map_err(|_| NodeError::Cancelled)
    }

    /// Enable or disable live tile-delta screen streaming.
    pub fn set_streaming(&self, enabled: bool) -> Result<(), NodeError> {
        self.control_tx
            .try_send(NodeControl::SetStreaming(enabled))
            .map_err(|_| NodeError::Cancelled)
    }

    /// Gracefully disconnect the session and stop reconnection attempts.
    pub fn disconnect(&self) {
        let _ = self.control_tx.try_send(NodeControl::Disconnect);
        self.cancel.cancel();
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }
}

struct OutboundFrame {
    msg_kind: u8,
    payload: Vec<u8>,
}

struct DeltaCaptureOutcome {
    tracker: TileDeltaTracker,
    result: Result<paradox_platform::DeltaResult, String>,
}

/// Encrypted `pnp/1` WebSocket client runner.
pub struct NodeClient;

impl NodeClient {
    /// Create a `(NodeHandle, CancellationToken, mpsc::Receiver<NodeControl>)` control bundle.
    pub fn channel() -> (NodeHandle, CancellationToken, mpsc::Receiver<NodeControl>) {
        let (tx, rx) = mpsc::channel(64);
        let cancel = CancellationToken::new();
        (
            NodeHandle {
                control_tx: tx,
                cancel: cancel.clone(),
            },
            cancel,
            rx,
        )
    }

    /// Run a single authenticated E2EE `/ws/node` session until disconnect, error, or cancellation.
    pub async fn run_once<A: ApprovalCallback + 'static>(
        config: &NodeConfig,
        platform: Arc<dyn PlatformBackend>,
        approval: Arc<A>,
        events: &mpsc::UnboundedSender<NodeEvent>,
        cancel: &CancellationToken,
        control_rx: &mut mpsc::Receiver<NodeControl>,
    ) -> Result<(), NodeError> {
        let ws_url = ws_url_from_http(&config.server_url)?;
        let _ = events.send(NodeEvent::Connecting);

        let connect_res = tokio::select! {
            _ = cancel.cancelled() => {
                let _ = events.send(NodeEvent::Disconnected { reason: "cancelled".into() });
                return Err(NodeError::Cancelled);
            }
            res = tokio::time::timeout(HANDSHAKE_TIMEOUT, tokio_tungstenite::connect_async(&ws_url)) => res,
        };

        let (ws_stream, _) = match connect_res {
            Ok(Ok(pair)) => pair,
            Ok(Err(e)) => return Err(NodeError::WebSocket(e.to_string())),
            Err(_) => return Err(NodeError::WebSocket("connect timeout".into())),
        };

        let (mut ws_tx, mut ws_rx) = ws_stream.split();

        // Step 1: ClientHello -> ServerHello mutual Ed25519 + X25519 handshake.
        let (hs, client_hello) =
            ClientHandshake::start(&config.identity, &config.device_id, now_ms_u64());
        let hello_json = serde_json::to_string(&client_hello)?;
        ws_tx
            .send(Message::Text(hello_json.into()))
            .await
            .map_err(|e| NodeError::WebSocket(e.to_string()))?;

        let server_msg = tokio::select! {
            _ = cancel.cancelled() => {
                let _ = close_gracefully(&mut ws_tx, CloseCode::Normal, "cancelled").await;
                return Err(NodeError::Cancelled);
            }
            res = tokio::time::timeout(HANDSHAKE_TIMEOUT, ws_rx.next()) => res,
        };

        let server_hello_text = match server_msg {
            Ok(Some(Ok(Message::Text(txt)))) => txt.to_string(),
            Ok(Some(Ok(Message::Close(frame)))) => {
                return Err(map_close_frame(frame));
            }
            Ok(Some(Ok(other))) => {
                let _ = close_gracefully(&mut ws_tx, CloseCode::Library(4403), "bad handshake").await;
                return Err(NodeError::Handshake(format!(
                    "expected ServerHello text frame, got {other:?}"
                )));
            }
            Ok(Some(Err(e))) => return Err(NodeError::WebSocket(e.to_string())),
            Ok(None) => return Err(NodeError::Handshake("connection closed before ServerHello".into())),
            Err(_) => return Err(NodeError::Handshake("timed out waiting for ServerHello".into())),
        };

        let server_hello: ServerHello = serde_json::from_str(&server_hello_text)
            .map_err(|e| NodeError::Handshake(format!("malformed ServerHello JSON: {e}")))?;

        let mut cipher = match hs.finish(&server_hello, &config.pinned_server_pub) {
            Ok(c) => c,
            Err(CryptoError::ServerKeyMismatch) => {
                let _ = close_gracefully(&mut ws_tx, CloseCode::Library(4403), "server key mismatch").await;
                let _ = events.send(NodeEvent::Disconnected {
                    reason: "server Ed25519 key mismatch".into(),
                });
                return Err(NodeError::ServerKeyMismatch);
            }
            Err(e) => {
                let _ = close_gracefully(&mut ws_tx, CloseCode::Library(4403), "handshake failed").await;
                return Err(NodeError::Crypto(e));
            }
        };

        // Step 2: Send encrypted NodeRegister (MSG_JSON).
        let plat_info = platform.info();
        let register_msg = NodeMessage::NodeRegister {
            device_name: config.device_name.clone(),
            os: plat_info.os,
            arch: plat_info.arch,
            screen_width: plat_info.screen_width,
            screen_height: plat_info.screen_height,
            capabilities: plat_info.capabilities,
            version: env!("CARGO_PKG_VERSION").to_string(),
        };
        send_encrypted_json(&mut ws_tx, &mut cipher, &register_msg).await?;

        // Step 3: Receive encrypted NodeReady (reject plaintext frames post-handshake!).
        let ready_deadline = tokio::time::Instant::now() + HANDSHAKE_TIMEOUT;
        let (session_id, heartbeat_ms) = loop {
            let next_msg = tokio::select! {
                _ = cancel.cancelled() => {
                    let _ = close_gracefully(&mut ws_tx, CloseCode::Normal, "cancelled").await;
                    return Err(NodeError::Cancelled);
                }
                res = tokio::time::timeout_at(ready_deadline, ws_rx.next()) => res,
            };
            match next_msg {
                Ok(Some(Ok(Message::Binary(raw)))) => {
                    let (kind, _seq, pt) = cipher.decrypt(&raw)?;
                    if kind != MSG_JSON {
                        return Err(NodeError::Protocol(format!(
                            "expected MSG_JSON for NodeReady, got {kind}"
                        )));
                    }
                    let msg: NodeMessage = serde_json::from_slice(&pt)?;
                    match msg {
                        NodeMessage::NodeReady {
                            session_id,
                            heartbeat_ms,
                            ..
                        } => {
                            let clamped = if heartbeat_ms == 0 {
                                DEFAULT_HEARTBEAT_MS
                            } else {
                                heartbeat_ms.clamp(MIN_HEARTBEAT_MS, MAX_HEARTBEAT_MS)
                            };
                            break (session_id, clamped);
                        }
                        NodeMessage::Ping { timestamp_ms } => {
                            send_encrypted_json(
                                &mut ws_tx,
                                &mut cipher,
                                &NodeMessage::Pong { timestamp_ms },
                            )
                            .await?;
                        }
                        NodeMessage::Error { code, message } => {
                            return Err(NodeError::Protocol(format!("{code}: {message}")));
                        }
                        other => {
                            return Err(NodeError::Protocol(format!(
                                "unexpected pre-ready message: {other:?}"
                            )));
                        }
                    }
                }
                Ok(Some(Ok(Message::Text(_)))) => {
                    let _ = close_gracefully(
                        &mut ws_tx,
                        CloseCode::Library(4403),
                        "unexpected text frame",
                    )
                    .await;
                    let _ = events.send(NodeEvent::Disconnected {
                        reason: "unexpected plaintext text frame".into(),
                    });
                    return Err(NodeError::UnexpectedTextFrame);
                }
                Ok(Some(Ok(Message::Close(frame)))) => {
                    let err = map_close_frame(frame);
                    let _ = events.send(NodeEvent::Disconnected {
                        reason: err.to_string(),
                    });
                    return Err(err);
                }
                Ok(Some(Ok(Message::Ping(data)))) => {
                    let _ = ws_tx.send(Message::Pong(data)).await;
                }
                Ok(Some(Ok(Message::Pong(_)))) | Ok(Some(Ok(Message::Frame(_)))) => continue,
                Ok(Some(Err(e))) => return Err(NodeError::WebSocket(e.to_string())),
                Ok(None) => {
                    return Err(NodeError::Handshake(
                        "connection closed before NodeReady".into(),
                    ));
                }
                Err(_) => {
                    return Err(NodeError::Handshake(
                        "timed out waiting for NodeReady".into(),
                    ));
                }
            }
        };

        let server_fp = fingerprint_hex(&config.pinned_server_pub);
        let _ = events.send(NodeEvent::Connected {
            session_id,
            server_fingerprint: server_fp,
            heartbeat_ms,
        });

        // Step 4: Main multiplexed encrypted session loop.
        let (outbound_tx, mut outbound_rx) = mpsc::channel::<OutboundFrame>(128);
        let barge_in_slot = Arc::new(RwLock::new(CancellationToken::new()));
        let last_action_ms = Arc::new(AtomicU64::new(0));
        let mut streaming_enabled = config.enable_stream;

        let fps = if config.stream_fps.is_finite() && config.stream_fps > 0.0 {
            config.stream_fps.clamp(0.1, 30.0)
        } else {
            DEFAULT_STREAM_FPS
        };
        let frame_period = Duration::from_secs_f32(1.0 / fps);
        let mut frame_interval = tokio::time::interval(frame_period);
        frame_interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

        let mut heartbeat_interval = tokio::time::interval(Duration::from_millis(heartbeat_ms));
        heartbeat_interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        // Consume immediate first tick so ping fires after one interval.
        heartbeat_interval.tick().await;

        let mut tracker_opt: Option<TileDeltaTracker> = Some(TileDeltaTracker::new());
        let mut capture_task: Option<JoinHandle<DeltaCaptureOutcome>> = None;

        let result: Result<(), NodeError> = loop {
            tokio::select! {
                _ = cancel.cancelled() => {
                    let _ = close_gracefully(&mut ws_tx, CloseCode::Normal, "cancelled").await;
                    let _ = events.send(NodeEvent::Disconnected { reason: "cancelled".into() });
                    break Err(NodeError::Cancelled);
                }

                maybe_ctrl = control_rx.recv() => {
                    match maybe_ctrl {
                        Some(NodeControl::SendBargeIn(reason)) => {
                            trigger_barge_in(&barge_in_slot).await;
                            let msg = NodeMessage::BargeIn {
                                reason: reason.clone(),
                                timestamp_ms: now_ms_i64(),
                            };
                            if let Ok(payload) = serde_json::to_vec(&msg) {
                                let _ = outbound_tx.try_send(OutboundFrame {
                                    msg_kind: MSG_JSON,
                                    payload,
                                });
                            }
                            let _ = events.send(NodeEvent::BargeIn { reason });
                        }
                        Some(NodeControl::SetStreaming(enabled)) => {
                            streaming_enabled = enabled;
                        }
                        Some(NodeControl::Disconnect) => {
                            let _ = close_gracefully(&mut ws_tx, CloseCode::Normal, "disconnect").await;
                            let _ = events.send(NodeEvent::Disconnected { reason: "client disconnect".into() });
                            break Ok(());
                        }
                        None => {
                            // Control handle dropped; keep running until cancel or server close.
                        }
                    }
                }

                Some(frame) = outbound_rx.recv() => {
                    let packet = match cipher.encrypt(frame.msg_kind, &frame.payload) {
                        Ok(p) => p,
                        Err(e) => break Err(NodeError::Crypto(e)),
                    };
                    if let Err(e) = ws_tx.send(Message::Binary(packet.into())).await {
                        let _ = events.send(NodeEvent::Disconnected { reason: e.to_string() });
                        break Err(NodeError::WebSocket(e.to_string()));
                    }
                }

                _ = heartbeat_interval.tick() => {
                    let ping = NodeMessage::Ping { timestamp_ms: now_ms_i64() };
                    if let Ok(payload) = serde_json::to_vec(&ping) {
                        let _ = outbound_tx.try_send(OutboundFrame {
                            msg_kind: MSG_JSON,
                            payload,
                        });
                    }
                }

                _ = frame_interval.tick(), if streaming_enabled && capture_task.is_none() => {
                    if let Some(mut tracker) = tracker_opt.take() {
                        let plat = Arc::clone(&platform);
                        capture_task = Some(tokio::task::spawn_blocking(move || {
                            let res = plat
                                .capture_screen()
                                .and_then(|frame| tracker.ingest(frame.width, frame.height, &frame.raw_rgb))
                                .map_err(|e| e.to_string());
                            DeltaCaptureOutcome { tracker, result: res }
                        }));
                    }
                }

                joined = async {
                    capture_task.as_mut().expect("checked is_some").await
                }, if capture_task.is_some() => {
                    capture_task = None;
                    match joined {
                        Ok(outcome) => {
                            let stats = outcome.tracker.stats();
                            tracker_opt = Some(outcome.tracker);
                            match outcome.result {
                                Ok(delta) => {
                                    if delta.skipped {
                                        let _ = events.send(NodeEvent::FrameSent {
                                            skipped: true,
                                            bytes: 0,
                                            byte_savings_rate: stats.byte_savings_rate,
                                            change_ratio: delta.change_ratio,
                                        });
                                    } else {
                                        let last_ms = last_action_ms.load(Ordering::Relaxed);
                                        let delta_t_ms = if last_ms == 0 {
                                            0.0
                                        } else {
                                            now_ms_u64().saturating_sub(last_ms) as f64
                                        };
                                        let meta = FrameDeltaMeta {
                                            seq: delta.frames_seen,
                                            width: delta.width,
                                            height: delta.height,
                                            roi_box: delta.roi_box,
                                            dhash: delta.dhash,
                                            change_ratio: delta.change_ratio,
                                            delta_t_ms,
                                            full_frame: delta.full_frame,
                                        };
                                        match encode_delta_payload(&meta, &delta.jpeg_bytes) {
                                            Ok(payload) => {
                                                let bytes = delta.jpeg_bytes.len();
                                                let _ = outbound_tx.try_send(OutboundFrame {
                                                    msg_kind: MSG_DELTA,
                                                    payload,
                                                });
                                                let _ = events.send(NodeEvent::FrameSent {
                                                    skipped: false,
                                                    bytes,
                                                    byte_savings_rate: stats.byte_savings_rate,
                                                    change_ratio: delta.change_ratio,
                                                });
                                            }
                                            Err(e) => {
                                                let _ = events.send(NodeEvent::Error(format!("delta encode failed: {e}")));
                                            }
                                        }
                                    }
                                }
                                Err(err_msg) => {
                                    let _ = events.send(NodeEvent::Error(format!("capture failed: {err_msg}")));
                                }
                            }
                        }
                        Err(join_err) => {
                            tracker_opt = Some(TileDeltaTracker::new());
                            let _ = events.send(NodeEvent::Error(format!("capture task failed: {join_err}")));
                        }
                    }
                }

                maybe_ws = ws_rx.next() => {
                    match maybe_ws {
                        Some(Ok(Message::Binary(raw))) => {
                            let (kind, _seq, plaintext) = match cipher.decrypt(&raw) {
                                Ok(v) => v,
                                Err(e) => {
                                    let _ = close_gracefully(&mut ws_tx, CloseCode::Library(4403), "decrypt failed").await;
                                    let _ = events.send(NodeEvent::Disconnected { reason: format!("crypto error: {e}") });
                                    break Err(NodeError::Crypto(e));
                                }
                            };
                            if kind != MSG_JSON {
                                let _ = events.send(NodeEvent::Error(format!("ignoring unexpected frame kind {kind}")));
                                continue;
                            }
                            let msg: NodeMessage = match serde_json::from_slice(&plaintext) {
                                Ok(m) => m,
                                Err(e) => {
                                    let _ = events.send(NodeEvent::Error(format!("malformed node JSON: {e}")));
                                    continue;
                                }
                            };
                            match msg {
                                NodeMessage::RpcRequest {
                                    req_id,
                                    action,
                                    args,
                                    requires_approval,
                                    risk_tier,
                                    reason,
                                    deadline_ms,
                                } => {
                                    let barge_tok = barge_in_slot.read().await.clone();
                                    let plat = Arc::clone(&platform);
                                    let appr = Arc::clone(&approval);
                                    let out = outbound_tx.clone();
                                    let ev = events.clone();
                                    let session_cancel = cancel.clone();
                                    let action_clock = Arc::clone(&last_action_ms);

                                    tokio::spawn(async move {
                                        handle_rpc_request(
                                            req_id,
                                            action,
                                            args,
                                            requires_approval,
                                            risk_tier,
                                            reason,
                                            deadline_ms,
                                            plat,
                                            appr,
                                            barge_tok,
                                            session_cancel,
                                            action_clock,
                                            out,
                                            ev,
                                        )
                                        .await;
                                    });
                                }
                                NodeMessage::BargeIn { reason, .. } => {
                                    trigger_barge_in(&barge_in_slot).await;
                                    let _ = events.send(NodeEvent::BargeIn { reason });
                                }
                                NodeMessage::Ping { timestamp_ms } => {
                                    let pong = NodeMessage::Pong { timestamp_ms };
                                    if let Ok(payload) = serde_json::to_vec(&pong) {
                                        let _ = outbound_tx.try_send(OutboundFrame {
                                            msg_kind: MSG_JSON,
                                            payload,
                                        });
                                    }
                                }
                                NodeMessage::Pong { timestamp_ms } => {
                                    let rtt = (now_ms_i64() - timestamp_ms).max(0) as f64;
                                    let _ = events.send(NodeEvent::LatencyMs(rtt));
                                }
                                NodeMessage::Error { code, message } => {
                                    let _ = events.send(NodeEvent::Error(format!("{code}: {message}")));
                                }
                                NodeMessage::NodeRegister { .. }
                                | NodeMessage::NodeReady { .. }
                                | NodeMessage::RpcResponse { .. } => {}
                            }
                        }
                        Some(Ok(Message::Text(_))) => {
                            // Security invariant: never accept unencrypted text frames post-handshake.
                            let _ = close_gracefully(
                                &mut ws_tx,
                                CloseCode::Library(4403),
                                "unexpected plaintext text frame",
                            )
                            .await;
                            let _ = events.send(NodeEvent::Disconnected {
                                reason: "unexpected plaintext text frame".into(),
                            });
                            break Err(NodeError::UnexpectedTextFrame);
                        }
                        Some(Ok(Message::Close(frame))) => {
                            let reason = frame
                                .as_ref()
                                .map(|f| f.reason.to_string())
                                .filter(|r| !r.is_empty())
                                .unwrap_or_else(|| "closed by server".into());
                            let code = frame.as_ref().map(|f| u16::from(f.code));
                            let _ = events.send(NodeEvent::Disconnected {
                                reason: reason.clone(),
                            });
                            if matches!(code, Some(4401 | 4403)) {
                                break Err(NodeError::Revoked {
                                    code: code.unwrap(),
                                    reason,
                                });
                            }
                            break Ok(());
                        }
                        Some(Ok(Message::Ping(data))) => {
                            let _ = ws_tx.send(Message::Pong(data)).await;
                        }
                        Some(Ok(Message::Pong(_))) | Some(Ok(Message::Frame(_))) => {}
                        Some(Err(e)) => {
                            let _ = events.send(NodeEvent::Disconnected { reason: e.to_string() });
                            break Err(NodeError::WebSocket(e.to_string()));
                        }
                        None => {
                            let _ = events.send(NodeEvent::Disconnected {
                                reason: "stream ended".into(),
                            });
                            break Ok(());
                        }
                    }
                }
            }
        };

        // Cancel any in-flight RPCs belonging to this session when exiting.
        trigger_barge_in(&barge_in_slot).await;
        if let Some(handle) = capture_task {
            handle.abort();
        }
        result
    }

    /// Run with exponential backoff (`1s -> 30s`), halting immediately on cancellation,
    /// `4401`/`4403` revocation, key mismatch, TLS violation, or plaintext frame violation.
    pub async fn run_loop<A: ApprovalCallback + 'static>(
        config: NodeConfig,
        platform: Arc<dyn PlatformBackend>,
        approval: Arc<A>,
        events: mpsc::UnboundedSender<NodeEvent>,
        cancel: CancellationToken,
        mut control_rx: mpsc::Receiver<NodeControl>,
    ) -> Result<(), NodeError> {
        // Fail fast on insecure transport before entering retry loop.
        let _ = ws_url_from_http(&config.server_url)?;
        let mut backoff = INITIAL_BACKOFF;

        loop {
            if cancel.is_cancelled() {
                return Ok(());
            }
            let started = Instant::now();
            let res = Self::run_once(
                &config,
                Arc::clone(&platform),
                Arc::clone(&approval),
                &events,
                &cancel,
                &mut control_rx,
            )
            .await;

            match res {
                Ok(()) => {
                    if !config.auto_reconnect || cancel.is_cancelled() {
                        return Ok(());
                    }
                    backoff = INITIAL_BACKOFF;
                }
                Err(NodeError::Cancelled) => return Ok(()),
                Err(err @ NodeError::Revoked { .. })
                | Err(err @ NodeError::ServerKeyMismatch)
                | Err(err @ NodeError::InsecureTransport(_))
                | Err(err @ NodeError::InvalidUrl(_))
                | Err(err @ NodeError::UnexpectedTextFrame) => {
                    let _ = events.send(NodeEvent::Error(err.to_string()));
                    return Err(err);
                }
                Err(err) => {
                    let _ = events.send(NodeEvent::Error(err.to_string()));
                    if !config.auto_reconnect || cancel.is_cancelled() {
                        return Err(err);
                    }
                    if started.elapsed() > Duration::from_secs(10) {
                        backoff = INITIAL_BACKOFF;
                    }
                }
            }

            tokio::select! {
                _ = cancel.cancelled() => return Ok(()),
                _ = tokio::time::sleep(backoff) => {}
            }
            backoff = (backoff * 2).min(MAX_BACKOFF);
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn handle_rpc_request<A: ApprovalCallback + 'static>(
    req_id: String,
    action: String,
    args: Value,
    requires_approval: bool,
    risk_tier: String,
    reason: String,
    deadline_ms: u64,
    platform: Arc<dyn PlatformBackend>,
    approval: Arc<A>,
    barge_tok: CancellationToken,
    session_cancel: CancellationToken,
    action_clock: Arc<AtomicU64>,
    outbound_tx: mpsc::Sender<OutboundFrame>,
    events: mpsc::UnboundedSender<NodeEvent>,
) {
    let t0 = Instant::now();

    if barge_tok.is_cancelled() || session_cancel.is_cancelled() {
        send_rpc_response(
            &outbound_tx,
            &events,
            &req_id,
            &action,
            false,
            Value::Null,
            Some("Cancelled by barge-in".into()),
            t0.elapsed().as_secs_f64() * 1000.0,
            false,
        )
        .await;
        return;
    }

    if deadline_ms > 0 && now_ms_u64() > deadline_ms {
        send_rpc_response(
            &outbound_tx,
            &events,
            &req_id,
            &action,
            false,
            Value::Null,
            Some("RPC deadline expired".into()),
            t0.elapsed().as_secs_f64() * 1000.0,
            false,
        )
        .await;
        return;
    }

    if requires_approval {
        let req = ApprovalRequest {
            req_id: req_id.clone(),
            action: action.clone(),
            args: args.clone(),
            risk_tier,
            reason,
        };
        let approved = tokio::select! {
            _ = barge_tok.cancelled() => {
                send_rpc_response(
                    &outbound_tx,
                    &events,
                    &req_id,
                    &action,
                    false,
                    Value::Null,
                    Some("Cancelled by barge-in".into()),
                    t0.elapsed().as_secs_f64() * 1000.0,
                    false,
                )
                .await;
                return;
            }
            _ = session_cancel.cancelled() => return,
            ans = approval.approve(&req) => ans,
        };
        if !approved {
            send_rpc_response(
                &outbound_tx,
                &events,
                &req_id,
                &action,
                false,
                Value::Null,
                Some("Denied by user".into()),
                t0.elapsed().as_secs_f64() * 1000.0,
                true,
            )
            .await;
            return;
        }
    }

    if barge_tok.is_cancelled() || session_cancel.is_cancelled() {
        send_rpc_response(
            &outbound_tx,
            &events,
            &req_id,
            &action,
            false,
            Value::Null,
            Some("Cancelled by barge-in".into()),
            t0.elapsed().as_secs_f64() * 1000.0,
            false,
        )
        .await;
        return;
    }

    let (norm_action, norm_args) = normalize_rpc_action(&action, args);
    let exec_res = tokio::task::spawn_blocking(move || {
        dispatch_action(platform.as_ref(), &norm_action, &norm_args)
    })
    .await;

    action_clock.store(now_ms_u64(), Ordering::Relaxed);
    let latency_ms = t0.elapsed().as_secs_f64() * 1000.0;

    match exec_res {
        Ok(Ok(data)) => {
            send_rpc_response(
                &outbound_tx,
                &events,
                &req_id,
                &action,
                true,
                data,
                None,
                latency_ms,
                false,
            )
            .await;
        }
        Ok(Err(err)) => {
            send_rpc_response(
                &outbound_tx,
                &events,
                &req_id,
                &action,
                false,
                Value::Null,
                Some(err.to_string()),
                latency_ms,
                false,
            )
            .await;
        }
        Err(join_err) => {
            send_rpc_response(
                &outbound_tx,
                &events,
                &req_id,
                &action,
                false,
                Value::Null,
                Some(format!("worker panicked: {join_err}")),
                latency_ms,
                false,
            )
            .await;
        }
    }
}

/// Normalize Python `node_tools.py` action aliases and arg names to match `paradox-platform`.
pub fn normalize_rpc_action(action: &str, mut args: Value) -> (String, Value) {
    let lower = action.trim().to_ascii_lowercase();
    let mapped = match lower.as_str() {
        "click" => "click_screen".to_string(),
        "exec" => "run_command".to_string(),
        other => other.to_string(),
    };
    if mapped == "press_key" {
        if let Some(obj) = args.as_object_mut() {
            if !obj.contains_key("chord") && !obj.contains_key("key") {
                if let Some(keys) = obj.get("keys").cloned() {
                    obj.insert("chord".to_string(), keys);
                }
            }
        }
    } else if mapped == "run_command" {
        if let Some(obj) = args.as_object_mut() {
            if !obj.contains_key("cmd") && !obj.contains_key("command") {
                if let Some(code) = obj.get("code").cloned() {
                    obj.insert("cmd".to_string(), code);
                }
            }
        }
    } else if mapped == "click_screen" && !args.is_object() {
        args = json!({});
    }
    (mapped, args)
}

#[allow(clippy::too_many_arguments)]
async fn send_rpc_response(
    outbound_tx: &mpsc::Sender<OutboundFrame>,
    events: &mpsc::UnboundedSender<NodeEvent>,
    req_id: &str,
    action: &str,
    ok: bool,
    data: Value,
    error: Option<String>,
    latency_ms: f64,
    denied: bool,
) {
    let resp = NodeMessage::RpcResponse {
        req_id: req_id.to_string(),
        ok,
        data,
        error,
        latency_ms,
        denied_by_user: denied,
    };
    if let Ok(payload) = serde_json::to_vec(&resp) {
        let _ = outbound_tx
            .try_send(OutboundFrame {
                msg_kind: MSG_JSON,
                payload,
            });
    }
    let _ = events.send(NodeEvent::RpcHandled {
        req_id: req_id.to_string(),
        action: action.to_string(),
        ok,
        latency_ms,
        denied,
    });
}

async fn trigger_barge_in(slot: &Arc<RwLock<CancellationToken>>) {
    let prev = {
        let mut guard = slot.write().await;
        std::mem::replace(&mut *guard, CancellationToken::new())
    };
    prev.cancel();
}

async fn send_encrypted_json<S>(
    ws_tx: &mut S,
    cipher: &mut SessionCipher,
    msg: &NodeMessage,
) -> Result<(), NodeError>
where
    S: SinkExt<Message, Error = tokio_tungstenite::tungstenite::Error> + Unpin,
{
    let raw = serde_json::to_vec(msg)?;
    let packet = cipher.encrypt(MSG_JSON, &raw)?;
    ws_tx
        .send(Message::Binary(packet.into()))
        .await
        .map_err(|e| NodeError::WebSocket(e.to_string()))
}

async fn close_gracefully<S>(ws_tx: &mut S, code: CloseCode, reason: &'static str)
where
    S: SinkExt<Message, Error = tokio_tungstenite::tungstenite::Error> + Unpin,
{
    let _ = ws_tx
        .send(Message::Close(Some(CloseFrame {
            code,
            reason: reason.into(),
        })))
        .await;
    let _ = ws_tx.close().await;
}

fn map_close_frame(frame: Option<CloseFrame>) -> NodeError {
    let code = frame
        .as_ref()
        .map(|f| u16::from(f.code))
        .unwrap_or(1006);
    let reason = frame
        .as_ref()
        .map(|f| f.reason.to_string())
        .filter(|r| !r.is_empty())
        .unwrap_or_else(|| "connection closed".into());
    if code == 4401 || code == 4403 {
        NodeError::Revoked { code, reason }
    } else {
        NodeError::WebSocket(format!("closed ({code}): {reason}"))
    }
}

fn now_ms_u64() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn now_ms_i64() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use paradox_crypto::ServerHandshake;
    use paradox_platform::MockPlatform;
    use paradox_proto::ClientHello;
    use tokio::net::TcpListener;

    #[test]
    fn normalizes_python_node_action_aliases() {
        let (a1, v1) = normalize_rpc_action("click", json!({"x": 10, "y": 20}));
        assert_eq!(a1, "click_screen");
        assert_eq!(v1["x"], 10);

        let (a2, v2) = normalize_rpc_action("press_key", json!({"keys": "ctrl+c"}));
        assert_eq!(a2, "press_key");
        assert_eq!(v2["chord"], "ctrl+c");

        let (a3, v3) = normalize_rpc_action("exec", json!({"code": "echo hi"}));
        assert_eq!(a3, "run_command");
        assert_eq!(v3["cmd"], "echo hi");
    }

    #[tokio::test]
    async fn approval_helpers_and_selftest() {
        let req = ApprovalRequest {
            req_id: "r1".into(),
            action: "run_command".into(),
            args: json!({"command": "sudo id"}),
            risk_tier: "high".into(),
            reason: "privilege escalation".into(),
        };
        assert!(!AutoDenyApproval.approve(&req).await);
        assert!(AutoApproveForTest.approve(&req).await);
        let report = crate::selftest::run_self_test();
        assert!(report.ok, "selftest failed: {report:?}");
    }

    #[tokio::test]
    async fn rejects_plaintext_text_frame_after_handshake() {
        let srv_id = DeviceIdentity::generate();
        let dev_id = DeviceIdentity::generate();
        let dev_pub = dev_id.public_bytes();
        let srv_pub = srv_id.public_bytes();

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();

        let server_task = tokio::spawn(async move {
            let (tcp, _) = listener.accept().await.unwrap();
            let ws = tokio_tungstenite::accept_async(tcp).await.unwrap();
            let (mut tx, mut rx) = ws.split();
            let first = rx.next().await.unwrap().unwrap();
            let ch: ClientHello = serde_json::from_str(first.to_text().unwrap()).unwrap();
            let (sh, mut cipher) =
                ServerHandshake::accept(&srv_id, &ch, &dev_pub, now_ms_i64(), "sess-txt-test")
                    .unwrap();
            tx.send(Message::Text(serde_json::to_string(&sh).unwrap().into()))
                .await
                .unwrap();
            // Receive encrypted NodeRegister.
            let reg_pkt = rx.next().await.unwrap().unwrap().into_data();
            let _ = cipher.decrypt(&reg_pkt).unwrap();
            // Violate protocol by sending unencrypted text frame post-handshake!
            tx.send(Message::Text("{\"type\":\"node_ready\"}".into()))
                .await
                .unwrap();
        });

        let cfg = NodeConfig {
            server_url: format!("http://127.0.0.1:{port}"),
            device_id: "dev-txt".into(),
            device_name: "txt-pc".into(),
            identity: dev_id,
            pinned_server_pub: srv_pub,
            stream_fps: 1.0,
            enable_stream: false,
            auto_reconnect: true,
        };
        let (_h, cancel, rx) = NodeClient::channel();
        let (ev_tx, _ev_rx) = mpsc::unbounded_channel();
        let res = NodeClient::run_loop(
            cfg,
            Arc::new(MockPlatform::new(320, 240)),
            Arc::new(AutoDenyApproval),
            ev_tx,
            cancel,
            rx,
        )
        .await;
        server_task.await.unwrap();
        assert!(
            matches!(res, Err(NodeError::UnexpectedTextFrame)),
            "expected UnexpectedTextFrame, got {res:?}"
        );
    }
}
