//! CLI entrypoint for `paradox-node` (`self-test`, `pair`, `connect`).

use std::io::{self, BufRead, IsTerminal, Write};
use std::path::PathBuf;
use std::sync::Arc;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use clap::{Parser, Subcommand};
use paradox_crypto::DeviceIdentity;
use paradox_node::{
    decode_ed25519_pub_b64, default_vault_path, run_self_test, validate_transport_url, AuthClient,
    AutoDenyApproval, DeviceInfo, NodeClient, NodeConfig, NodeEvent, NodeProfile,
};
use paradox_platform::native_platform;
use tokio::sync::mpsc;
use zeroize::Zeroizing;

#[derive(Parser)]
#[command(name = "paradox-node", version, about = "PARADOX encrypted desktop node (pnp/1)")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Run deterministic offline self-diagnostics (Linux & Wine 10.0).
    SelfTest {
        /// Output JSON instead of human-readable text.
        #[arg(long)]
        json: bool,
    },
    /// Pair this machine with a PARADOX server and save an encrypted vault profile.
    Pair {
        /// Server base URL (https:// required outside loopback).
        #[arg(long)]
        url: String,
        /// Owner username.
        #[arg(long)]
        username: String,
        /// Encrypted vault file path.
        #[arg(long)]
        vault: Option<PathBuf>,
        /// Friendly device name displayed in PARADOX.
        #[arg(long)]
        device_name: String,
        /// Bootstrap owner account if server is not yet initialized.
        #[arg(long)]
        bootstrap: bool,
    },
    /// Connect using an encrypted vault profile (headless daemon mode).
    Connect {
        /// Optional server URL override (must match pinned key).
        #[arg(long)]
        url: Option<String>,
        /// Encrypted vault file path.
        #[arg(long)]
        vault: Option<PathBuf>,
        /// Enable live screen delta streaming.
        #[arg(long)]
        stream: bool,
        /// Stream target FPS.
        #[arg(long, default_value_t = 2.0)]
        fps: f32,
    },
}

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let cli = Cli::parse();
    let exit_code = match cli.command {
        Commands::SelfTest { json } => cmd_self_test(json),
        Commands::Pair {
            url,
            username,
            vault,
            device_name,
            bootstrap,
        } => match cmd_pair(url, username, vault, device_name, bootstrap).await {
            Ok(()) => 0,
            Err(e) => {
                eprintln!("error: {e}");
                1
            }
        },
        Commands::Connect {
            url,
            vault,
            stream,
            fps,
        } => match cmd_connect(url, vault, stream, fps).await {
            Ok(()) => 0,
            Err(e) => {
                eprintln!("error: {e}");
                1
            }
        },
    };
    std::process::exit(exit_code);
}

fn cmd_self_test(as_json: bool) -> i32 {
    let report = run_self_test();
    if as_json {
        println!(
            "{}",
            serde_json::to_string_pretty(&report).unwrap_or_else(|_| "{}".into())
        );
    } else {
        println!(
            "paradox-node {} self-test ({}/{})",
            report.version, report.os, report.arch
        );
        for check in &report.checks {
            let status = if check.ok { "PASS" } else { "FAIL" };
            println!("  [{status}] {}: {}", check.name, check.detail);
        }
        println!("Result: {}", if report.ok { "OK" } else { "FAILED" });
    }
    if report.ok {
        0
    } else {
        1
    }
}

async fn cmd_pair(
    url: String,
    username: String,
    vault_opt: Option<PathBuf>,
    device_name: String,
    bootstrap: bool,
) -> anyhow::Result<()> {
    let validated = validate_transport_url(&url)?;
    let client = AuthClient::new(validated.as_str())?;
    let vault_path = vault_opt.unwrap_or_else(default_vault_path);

    let key_info = client.server_key().await?;
    println!("Server protocol:    {}", key_info.protocol);
    println!("Server fingerprint: {}", key_info.fingerprint);
    if let Ok(trusted) = std::env::var("PARADOX_TRUST_FINGERPRINT") {
        if !trusted.trim().eq_ignore_ascii_case(&key_info.fingerprint) {
            anyhow::bail!("PARADOX_TRUST_FINGERPRINT does not match server fingerprint");
        }
    } else {
        let confirm = prompt_line("Trust this server Ed25519 fingerprint? [y/N]: ")?;
        if !matches!(confirm.trim().to_ascii_lowercase().as_str(), "y" | "yes") {
            anyhow::bail!("Aborted: server fingerprint not trusted.");
        }
    }

    let password = read_secret("PARADOX_PASSWORD", "Owner password: ")?;
    if bootstrap && !key_info.bootstrapped {
        client.bootstrap(&username, &password).await?;
        println!("Owner account bootstrapped.");
    }

    let totp = match std::env::var("PARADOX_TOTP_CODE") {
        Ok(v) => v,
        Err(_) if key_info.totp_enabled => prompt_line("TOTP 2FA code: ")?,
        Err(_) => String::new(),
    };
    let totp_opt = if totp.trim().is_empty() {
        None
    } else {
        Some(totp.trim())
    };

    let login = client
        .login(&username, &password, totp_opt, Some(&device_name))
        .await?;

    let vault_pass = read_secret("PARADOX_VAULT_PASSPHRASE", "New vault passphrase: ")?;
    let identity = DeviceIdentity::generate();
    let platform = native_platform();
    let info = DeviceInfo::current_host(platform.info().capabilities);
    let pair = client
        .pair_device(&login.access_token, &device_name, &info, &identity.public_b64())
        .await?;

    let pinned_pub = decode_ed25519_pub_b64(&pair.server_ed25519_pub_b64)?;
    if paradox_crypto::fingerprint_hex(&pinned_pub) != key_info.fingerprint {
        anyhow::bail!("Server fingerprint changed between server-key and pair response!");
    }

    let profile = NodeProfile {
        server_url: validated.as_str().trim_end_matches('/').to_string(),
        username,
        device_id: pair.device_id.clone(),
        device_name,
        device_ed25519_seed_b64: STANDARD.encode(identity.seed_bytes()),
        pinned_server_pub_b64: pair.server_ed25519_pub_b64,
        server_fingerprint: pair.fingerprint,
        refresh_token: login.refresh_token.clone(),
    };
    profile.save(&vault_path, &vault_pass)?;
    println!(
        "Paired device {} and saved encrypted vault to {}",
        pair.device_id,
        vault_path.display()
    );
    Ok(())
}

async fn cmd_connect(
    url_override: Option<String>,
    vault_opt: Option<PathBuf>,
    enable_stream: bool,
    stream_fps: f32,
) -> anyhow::Result<()> {
    let vault_path = vault_opt.unwrap_or_else(default_vault_path);
    let passphrase = read_secret("PARADOX_VAULT_PASSPHRASE", "Vault passphrase: ")?;
    let profile = NodeProfile::load(&vault_path, &passphrase)?;

    let server_url = match url_override {
        Some(u) => {
            validate_transport_url(&u)?;
            u
        }
        None => profile.server_url.clone(),
    };
    let identity = profile.device_identity()?;
    let pinned_server_pub = profile.pinned_server_pub()?;

    let config = NodeConfig {
        server_url,
        device_id: profile.device_id.clone(),
        device_name: profile.device_name.clone(),
        identity,
        pinned_server_pub,
        stream_fps,
        enable_stream,
        auto_reconnect: true,
    };

    let (handle, cancel, control_rx) = NodeClient::channel();
    let (event_tx, mut event_rx) = mpsc::unbounded_channel();
    let platform: Arc<dyn paradox_platform::PlatformBackend> = Arc::from(native_platform());
    let approval = Arc::new(AutoDenyApproval);

    tokio::spawn(async move {
        if tokio::signal::ctrl_c().await.is_ok() {
            handle.disconnect();
        }
    });

    tokio::spawn(async move {
        while let Some(ev) = event_rx.recv().await {
            match ev {
                NodeEvent::Connecting => println!("[node] connecting..."),
                NodeEvent::Connected {
                    session_id,
                    server_fingerprint,
                    heartbeat_ms,
                } => println!(
                    "[node] connected (E2EE pnp/1) session={session_id} fp={} hb={}ms",
                    &server_fingerprint[..server_fingerprint.len().min(16)],
                    heartbeat_ms
                ),
                NodeEvent::FrameSent {
                    skipped,
                    bytes,
                    byte_savings_rate,
                    change_ratio,
                } => {
                    if !skipped {
                        println!(
                            "[node] delta sent bytes={bytes} saved={:.1}% change={:.2}%",
                            byte_savings_rate * 100.0,
                            change_ratio * 100.0
                        );
                    }
                }
                NodeEvent::RpcHandled {
                    req_id,
                    action,
                    ok,
                    latency_ms,
                    denied,
                } => println!(
                    "[node] rpc {action} ({req_id}) ok={ok} denied={denied} latency={latency_ms:.1}ms"
                ),
                NodeEvent::BargeIn { reason } => println!("[node] barge-in: {reason}"),
                NodeEvent::OverlayCursor {
                    x,
                    y,
                    label,
                    action,
                    ..
                } => println!("[node] overlay cursor ({x},{y}) {action} {label}"),
                NodeEvent::OverlayTrail { points, label } => {
                    println!("[node] overlay trail {} pts {label}", points.len())
                }
                NodeEvent::WindowVisibility { visible, reason } => {
                    println!("[node] window visible={visible} reason={reason}")
                }
                NodeEvent::VoiceTranscript {
                    text,
                    language,
                    stopped,
                } => println!("[node] voice transcript ({language}, stopped={stopped}): {text}"),
                NodeEvent::ChatReply { text, language } => {
                    println!("[node] chat reply ({language}): {text}")
                }
                NodeEvent::AgentProgress {
                    text,
                    step,
                    max_steps,
                } => {
                    println!("[node] agent progress ({step}/{max_steps}): {text}")
                }
                NodeEvent::AudioReceived { meta, wav_bytes } => println!(
                    "[node] audio received {} B ({} {}Hz)",
                    wav_bytes.len(),
                    meta.format,
                    meta.sample_rate
                ),
                NodeEvent::LatencyMs(ms) => println!("[node] rtt={ms:.1}ms"),
                NodeEvent::Disconnected { reason } => println!("[node] disconnected: {reason}"),
                NodeEvent::Error(e) => eprintln!("[node] error: {e}"),
            }
        }
    });

    NodeClient::run_loop(config, platform, approval, event_tx, cancel, control_rx).await?;
    Ok(())
}

fn prompt_line(prompt: &str) -> anyhow::Result<String> {
    eprint!("{prompt}");
    io::stderr().flush()?;
    let mut line = String::new();
    io::stdin().lock().read_line(&mut line)?;
    Ok(line.trim_end_matches(&['\r', '\n'][..]).to_string())
}

fn read_secret(env_var: &str, prompt: &str) -> anyhow::Result<Zeroizing<String>> {
    if let Ok(val) = std::env::var(env_var) {
        if !val.is_empty() {
            return Ok(Zeroizing::new(val));
        }
    }
    eprint!("{prompt}");
    io::stderr().flush()?;

    #[cfg(unix)]
    let _echo_guard = EchoGuard::disable_if_tty();

    let mut line = String::new();
    let res = io::stdin().lock().read_line(&mut line);

    #[cfg(unix)]
    drop(_echo_guard);

    if io::stdin().is_terminal() {
        eprintln!();
    }
    res?;
    Ok(Zeroizing::new(
        line.trim_end_matches(&['\r', '\n'][..]).to_string(),
    ))
}

#[cfg(unix)]
struct EchoGuard {
    active: bool,
}

#[cfg(unix)]
impl EchoGuard {
    fn disable_if_tty() -> Self {
        if !io::stdin().is_terminal() {
            return Self { active: false };
        }
        let ok = std::process::Command::new("stty")
            .arg("-echo")
            .stdin(std::process::Stdio::inherit())
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        Self { active: ok }
    }
}

#[cfg(unix)]
impl Drop for EchoGuard {
    fn drop(&mut self) {
        if self.active {
            let _ = std::process::Command::new("stty")
                .arg("echo")
                .stdin(std::process::Stdio::inherit())
                .status();
        }
    }
}
