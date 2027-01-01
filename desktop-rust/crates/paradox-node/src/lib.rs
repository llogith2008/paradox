//! PARADOX encrypted node client library (`pnp/1`) & local-first native Rust agent.

pub mod agent;
pub mod api;
pub mod client;
pub mod config;
pub mod error;
pub mod selftest;
pub mod url_guard;

pub use api::{
    AuthClient, BootstrapResponse, DeviceInfo, LoginResponse, LogoutResponse, NodeSessionInfo,
    NodesResponse, PairDeviceResponse, PairedDevice, RevokeDeviceResponse, ServerKeyInfo,
    SetTargetResponse, TotpSetupResponse, TotpStatusResponse,
};
pub use client::{
    normalize_rpc_action, ApprovalCallback, ApprovalRequest, AutoApproveForTest, AutoDenyApproval,
    NodeClient, NodeConfig, NodeControl, NodeEvent, NodeHandle,
};
pub use config::{decode_ed25519_pub_b64, default_vault_path, NodeProfile};
pub use error::NodeError;
pub use selftest::{run_self_test, CheckResult, SelfTestReport};
pub use url_guard::{
    is_insecure_loopback_url, is_loopback_host, validate_transport_url,
    validate_transport_url_with_opts, ws_url_from_http, ws_url_from_http_with_opts,
};
