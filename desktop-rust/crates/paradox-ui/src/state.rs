//! Separated UI state, persisted preferences, and strict Chat vs Diagnostics separation.

use std::collections::{HashMap, VecDeque};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Instant;

use paradox_node::agent::{
    default_model_vault_path, default_os_models_path, strip_step_counters, BloodToolchain,
    CommandPolicyMode, LocalTtsStatus, ModelVaultConfig, ReplyLang, TinyAsrPack, TinyAsrStatus,
    ToneMode, ToolManifest, UserProfile,
};
use paradox_node::{default_vault_path, ApprovalRequest, NodeProfile, PairedDevice, ServerKeyInfo, TotpSetupResponse};
use serde::{Deserialize, Serialize};
use zeroize::Zeroize;

use crate::theme::{SpringValue, ThemeId};
use crate::worker_voice::VoiceUiState;

pub const MAX_CHAT_MESSAGES: usize = 200;
pub const MAX_DIAG_EVENTS: usize = 250;
pub const HARDCODED_API_URL: &str = "https://8787-agrhu4dmxkbw3xlawnatjc4caq.instabox.tech";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeckTab {
    Chat,
    Models,
    Forge,
    Memory,
    Settings,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChatRole {
    User,
    Assistant,
}

/// Strictly conversational message shown in Deck Chat & Floating Orb (zero traces/step logs).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChatMessage {
    pub role: ChatRole,
    pub text: String,
    pub language: ReplyLang,
    pub ts: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LogLevel {
    Info,
    Success,
    Warn,
    Error,
}

/// Technical event isolated strictly inside `Settings -> Diagnostics` and persistent JSONL logs.
#[derive(Debug, Clone)]
pub struct DiagEvent {
    pub level: LogLevel,
    pub tag: &'static str,
    pub text: String,
    pub ts: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ConnState {
    Disconnected,
    Connecting,
    Connected,
}

/// Lightweight host resource snapshot updated asynchronously every 10s.
#[derive(Debug, Clone, Default)]
pub struct SystemStats {
    pub cpu_pct: Option<f32>,
    pub mem_used_gb: Option<f32>,
    pub mem_total_gb: Option<f32>,
    pub disk_free_gb: Option<f32>,
    pub battery_pct: Option<u8>,
}

/// User-configurable UI preferences persisted to `<paradox_dir>/ui_prefs.json`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UiPrefs {
    #[serde(default)]
    pub theme: ThemeId,
    #[serde(default)]
    pub tone: ToneMode,
    #[serde(default = "default_lang_pref")]
    pub lang_pref: String,
    #[serde(default = "default_true")]
    pub sidebar_open: bool,
    #[serde(default = "default_true")]
    pub always_on_mic: bool,
    #[serde(default = "default_true")]
    pub auto_speak: bool,
}

fn default_lang_pref() -> String {
    "auto".to_string()
}

fn default_true() -> bool {
    true
}

impl Default for UiPrefs {
    fn default() -> Self {
        Self {
            theme: ThemeId::Graphite,
            tone: ToneMode::Friend,
            lang_pref: default_lang_pref(),
            sidebar_open: true,
            always_on_mic: true,
            auto_speak: true,
        }
    }
}

impl UiPrefs {
    pub fn default_path() -> PathBuf {
        match default_vault_path().parent() {
            Some(dir) => dir.join("ui_prefs.json"),
            None => PathBuf::from("ui_prefs.json"),
        }
    }

    pub fn load(path: &Path) -> Self {
        fs::read_to_string(path)
            .ok()
            .and_then(|s| serde_json::from_str::<UiPrefs>(&s).ok())
            .unwrap_or_default()
    }

    pub fn save(&self, path: &Path) {
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Ok(json) = serde_json::to_string_pretty(self) {
            let tmp = path.with_extension("json.tmp");
            if fs::write(&tmp, json.as_bytes()).is_ok() {
                let _ = fs::rename(&tmp, path);
            }
        }
    }
}

fn short_now_ts() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let h = (secs / 3600) % 24;
    let m = (secs / 60) % 60;
    let s = secs % 60;
    format!("{h:02}:{m:02}:{s:02}")
}

fn is_diag_noise(text: &str) -> bool {
    let t = text.trim();
    t.starts_with("STEP ")
        || t.starts_with("RPC ")
        || t.starts_with("DELTA ")
        || t.starts_with("WIN ")
        || t.contains("(fast=")
        || t.contains("expert=")
}

/// Core application state separated cleanly from `egui` rendering views.
pub struct ParadoxAppState {
    // UI preferences
    pub prefs: UiPrefs,
    pub prefs_path: PathBuf,
    pub deck_tab: DeckTab,
    pub more_menu_open: bool,
    pub diag_open: bool,
    pub chat_search: String,

    // Strictly separated feeds
    pub chat_messages: VecDeque<ChatMessage>,
    pub diag_events: VecDeque<DiagEvent>,
    pub activity_title: String,
    pub activity_caption: String,

    // Composer & voice state
    pub prompt_input: String,
    pub prompt_focused: bool,
    pub chat_busy: bool,
    pub voice_state: VoiceUiState,
    pub audio_status: String,
    pub cursor_overlay_enabled: bool,
    pub ptt_key_held: bool,
    pub ptt_started_on_press: bool,
    pub ptt_pressed_at: Option<Instant>,

    // Floating companion orb state
    pub orb_mode: bool,
    pub orb_chat_open: bool,
    pub capture_exclusion_attempts: u8,
    pub capture_excluded: bool,
    pub overlay_hidden_since: Option<Instant>,

    // Focus timer (V1 sidebar)
    pub focus_remaining_secs: u32,
    pub focus_running: bool,
    pub focus_last_tick: Option<Instant>,

    // Host telemetry
    pub stats: SystemStats,
    pub streaming: bool,
    pub frames_sent: u64,
    pub frames_skipped: u64,
    pub byte_savings_pct: f64,
    pub last_change_pct: f64,

    // Zero-prompt OS-bound model config
    pub model_cfg: ModelVaultConfig,
    pub os_models_path: PathBuf,
    pub legacy_vault_path: PathBuf,
    pub legacy_vault_passphrase: String,
    pub env_import_path: String,
    pub show_import_panel: bool,
    pub models_ready: bool,
    pub models_status: Option<(bool, String)>,
    pub model_test_status: HashMap<String, String>,

    // Offline Voice status
    pub tinyasr_status: Option<TinyAsrStatus>,
    pub tts_status: Option<LocalTtsStatus>,
    pub tinyasr_pack: TinyAsrPack,
    pub tinyasr_installing: bool,
    pub tinyasr_message: Option<String>,

    // ToolForge state
    pub forge_blood: Option<BloodToolchain>,
    pub forge_tools: Vec<ToolManifest>,
    pub forge_run_inputs: HashMap<String, String>,
    pub forge_status: Option<String>,

    // Memory & Self-Improvement snapshot
    pub memory_facts: Vec<(String, String)>,
    pub profile_snapshot: UserProfile,
    pub memory_status: Option<String>,

    // Policy & optional Remote Cloud VM plugin (OFF by default)
    pub policy_mode: CommandPolicyMode,
    pub remote_plugin_enabled: bool,
    pub server_url: String,
    pub username: String,
    pub password: String,
    pub device_name: String,
    pub vault_path: PathBuf,
    pub server_key: Option<ServerKeyInfo>,
    pub auth_busy: bool,
    pub auth_error: Option<String>,
    pub profile: Option<NodeProfile>,
    pub conn_state: ConnState,
    pub rtt_ms: Option<f64>,
    pub heartbeat_ms: u64,
    pub devices: Vec<PairedDevice>,
    pub devices_error: Option<String>,
    pub totp_setup: Option<TotpSetupResponse>,
    pub totp_enable_code: String,
    pub totp_status: Option<String>,

    // Approval modals & barge-in
    pub pending_approval: Option<ApprovalRequest>,
    pub approval_focus_set: bool,
    pub pending_local_cmd: Option<(String, String)>,
    pub last_escape_at: Option<Instant>,

    // Critically damped springs
    pub nav_indicator_idx: SpringValue,
    pub approval_anim: SpringValue,
}

impl ParadoxAppState {
    pub fn new_default() -> Self {
        let prefs_path = UiPrefs::default_path();
        let prefs = UiPrefs::load(&prefs_path);
        let host_label = std::env::var("COMPUTERNAME")
            .or_else(|_| std::env::var("HOSTNAME"))
            .unwrap_or_else(|_| format!("{}-pc", std::env::consts::OS));
        Self {
            prefs,
            prefs_path,
            deck_tab: DeckTab::Chat,
            more_menu_open: false,
            diag_open: false,
            chat_search: String::new(),

            chat_messages: VecDeque::new(),
            diag_events: VecDeque::new(),
            activity_title: "Ready".to_string(),
            activity_caption: "Listening hands-free — talk or type anytime.".to_string(),

            prompt_input: String::new(),
            prompt_focused: false,
            chat_busy: false,
            voice_state: VoiceUiState::Idle,
            audio_status: "Ready".to_string(),
            cursor_overlay_enabled: true,
            ptt_key_held: false,
            ptt_started_on_press: false,
            ptt_pressed_at: None,

            orb_mode: false,
            orb_chat_open: false,
            capture_exclusion_attempts: 0,
            capture_excluded: false,
            overlay_hidden_since: None,

            focus_remaining_secs: 25 * 60,
            focus_running: false,
            focus_last_tick: None,

            stats: SystemStats::default(),
            streaming: true,
            frames_sent: 0,
            frames_skipped: 0,
            byte_savings_pct: 0.0,
            last_change_pct: 0.0,

            model_cfg: ModelVaultConfig::default(),
            os_models_path: default_os_models_path(),
            legacy_vault_path: default_model_vault_path(),
            legacy_vault_passphrase: String::new(),
            env_import_path: String::new(),
            show_import_panel: false,
            models_ready: false,
            models_status: None,
            model_test_status: HashMap::new(),

            tinyasr_status: None,
            tts_status: None,
            tinyasr_pack: TinyAsrPack::Auto,
            tinyasr_installing: false,
            tinyasr_message: None,

            forge_blood: None,
            forge_tools: Vec::new(),
            forge_run_inputs: HashMap::new(),
            forge_status: None,

            memory_facts: Vec::new(),
            profile_snapshot: UserProfile::default(),
            memory_status: None,

            policy_mode: CommandPolicyMode::AutonomousSafe,
            remote_plugin_enabled: false,
            server_url: std::env::var("PARADOX_SERVER_URL")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| HARDCODED_API_URL.to_string()),
            username: "owner".to_string(),
            password: String::new(),
            device_name: host_label,
            vault_path: default_vault_path(),
            server_key: None,
            auth_busy: false,
            auth_error: None,
            profile: None,
            conn_state: ConnState::Disconnected,
            rtt_ms: None,
            heartbeat_ms: 15_000,
            devices: Vec::new(),
            devices_error: None,
            totp_setup: None,
            totp_enable_code: String::new(),
            totp_status: None,

            pending_approval: None,
            approval_focus_set: false,
            pending_local_cmd: None,
            last_escape_at: None,

            nav_indicator_idx: SpringValue::ui_default(0.0),
            approval_anim: SpringValue::new(0.0, 1.0, 0.24),
        }
    }

    /// Push a pure conversational message (strips trace counters and rejects raw diagnostics).
    pub fn push_chat(&mut self, role: ChatRole, raw_text: &str, language: ReplyLang) {
        let cleaned = strip_step_counters(raw_text);
        if cleaned.is_empty() || is_diag_noise(&cleaned) {
            if !raw_text.trim().is_empty() {
                self.push_diag(LogLevel::Info, "TRACE", raw_text.to_string());
            }
            return;
        }
        if self.chat_messages.len() >= MAX_CHAT_MESSAGES {
            self.chat_messages.pop_front();
        }
        self.chat_messages.push_back(ChatMessage {
            role,
            text: cleaned,
            language,
            ts: short_now_ts(),
        });
    }

    /// Push a technical event strictly to `Settings -> Diagnostics`.
    pub fn push_diag(&mut self, level: LogLevel, tag: &'static str, text: String) {
        if self.diag_events.len() >= MAX_DIAG_EVENTS {
            self.diag_events.pop_front();
        }
        self.diag_events.push_back(DiagEvent {
            level,
            tag,
            text,
            ts: short_now_ts(),
        });
    }

    pub fn save_prefs(&self) {
        self.prefs.save(&self.prefs_path);
    }

    pub fn clear_sensitive_inputs(&mut self) {
        self.password.zeroize();
        self.legacy_vault_passphrase.zeroize();
        self.totp_enable_code.zeroize();
    }

    pub fn validate_models_before_save(&self) -> Result<(), String> {
        self.model_cfg.validate().map_err(|e| e.to_string())
    }
}

impl Drop for ParadoxAppState {
    fn drop(&mut self) {
        self.clear_sensitive_inputs();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn chat_never_contains_diag_tokens() {
        let mut st = ParadoxAppState::new_default();
        st.push_diag(LogLevel::Info, "STEP", "click 100,200".into());
        st.push_diag(LogLevel::Info, "RPC", "screenshot OK".into());
        st.push_diag(LogLevel::Info, "DELTA", "Sent frame #1".into());
        st.push_diag(LogLevel::Info, "WIN", "WDA_EXCLUDEFROMCAPTURE".into());
        st.push_chat(
            ChatRole::Assistant,
            "Opened Paint for you. (fast=2 · expert=1)",
            ReplyLang::En,
        );
        st.push_chat(ChatRole::Assistant, "STEP 1/16: click [8]", ReplyLang::En);

        assert_eq!(st.chat_messages.len(), 1);
        let msg = &st.chat_messages[0].text;
        assert_eq!(msg, "Opened Paint for you.");
        for bad in ["STEP", "RPC", "DELTA", "WIN", "(fast=", "expert="] {
            assert!(!msg.contains(bad), "unexpected token {bad} in chat: {msg}");
        }
        assert!(st.diag_events.len() >= 5);
    }

    #[test]
    fn corrupt_ui_prefs_falls_back_cleanly() {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!("paradox-prefs-{}-{nanos}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let p = dir.join("ui_prefs.json");
        fs::write(&p, "{corrupt json").unwrap();
        let loaded = UiPrefs::load(&p);
        assert_eq!(loaded.theme, ThemeId::Graphite);
        assert!(loaded.always_on_mic);
        assert!(loaded.auto_speak);
        assert!(loaded.sidebar_open);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn defaults_enable_hands_free_voice() {
        let st = ParadoxAppState::new_default();
        assert!(st.prefs.always_on_mic);
        assert!(st.prefs.auto_speak);
        assert_eq!(st.deck_tab, DeckTab::Chat);
        assert!(!st.remote_plugin_enabled);
        assert!(!st.orb_mode);
    }
}
