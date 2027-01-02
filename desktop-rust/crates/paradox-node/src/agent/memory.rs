//! Persistent working memory & context-aware follow-up resolver for PARADOX.
//!
//! Tracks ALL routes (not just `Chat`) — apps opened, brightness/volume/wallpaper changes,
//! active goals, and outcomes — so follow-ups like `"to full"`, `"reduce to 15"`,
//! `"still now it is not reduced"`, `"play tamil song"`, or `"change the background"`
//! resolve cleanly with real OS context instead of falling into hallucinated text chat.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use chrono::Utc;
use serde::{Deserialize, Serialize};

use crate::config::default_vault_path;

const MAX_TURN_HISTORY: usize = 16;
const MAX_FACTS: usize = 64;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskDomain {
    #[default]
    None,
    Brightness,
    Volume,
    Wallpaper,
    Settings,
    Media,
    App,
    Terminal,
    Forge,
    Chat,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TurnMemory {
    pub user: String,
    pub route: String,
    pub domain: TaskDomain,
    pub app: Option<String>,
    pub ok: bool,
    pub summary: String,
    pub ts: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct PersistentMemoryData {
    #[serde(default)]
    pub facts: BTreeMap<String, String>,
    #[serde(default)]
    pub turns: Vec<TurnMemory>,
    #[serde(default)]
    pub last_domain: TaskDomain,
    #[serde(default)]
    pub last_app: Option<String>,
    #[serde(default)]
    pub last_settings_pane: Option<String>,
    #[serde(default)]
    pub last_brightness_target: Option<u8>,
    #[serde(default)]
    pub last_volume_target: Option<u8>,
    #[serde(default)]
    pub previous_wallpaper_path: Option<String>,
    #[serde(default)]
    pub current_wallpaper_path: Option<String>,
}

/// Result of resolving a conversational follow-up against [`MemoryStore`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ContextualRewrite {
    pub prompt: String,
    pub injected_app: Option<String>,
    pub recheck_domain: Option<TaskDomain>,
}

pub fn default_memory_path() -> PathBuf {
    match default_vault_path().parent() {
        Some(dir) => dir.join("memory.json"),
        None => PathBuf::from("memory.json"),
    }
}

/// Thread-owned memory store persisted atomically to `<paradox_dir>/memory.json`.
pub struct MemoryStore {
    path: PathBuf,
    data: PersistentMemoryData,
}

impl MemoryStore {
    pub fn load(path: PathBuf) -> Self {
        let data = fs::read_to_string(&path)
            .ok()
            .and_then(|s| serde_json::from_str::<PersistentMemoryData>(&s).ok())
            .unwrap_or_default();
        Self { path, data }
    }

    pub fn load_default() -> Self {
        Self::load(default_memory_path())
    }

    fn persist(&self) {
        if let Some(parent) = self.path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let Ok(json) = serde_json::to_string_pretty(&self.data) else {
            return;
        };
        let tmp = self.path.with_extension("json.tmp");
        if fs::write(&tmp, json.as_bytes()).is_ok() {
            let _ = fs::rename(&tmp, &self.path);
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn data(&self) -> &PersistentMemoryData {
        &self.data
    }

    pub fn last_app(&self) -> Option<&str> {
        self.data.last_app.as_deref()
    }

    pub fn last_domain(&self) -> TaskDomain {
        self.data.last_domain
    }

    pub fn last_brightness_target(&self) -> Option<u8> {
        self.data.last_brightness_target
    }

    pub fn last_volume_target(&self) -> Option<u8> {
        self.data.last_volume_target
    }

    pub fn set_brightness_target(&mut self, pct: u8) {
        self.data.last_brightness_target = Some(pct.min(100));
        self.data.last_domain = TaskDomain::Brightness;
        self.persist();
    }

    pub fn set_volume_target(&mut self, pct: u8) {
        self.data.last_volume_target = Some(pct.min(100));
        self.data.last_domain = TaskDomain::Volume;
        self.persist();
    }

    pub fn set_last_settings_pane(&mut self, uri: &str) {
        self.data.last_settings_pane = Some(uri.to_string());
        self.data.last_app = Some("Settings".into());
        self.persist();
    }

    pub fn previous_wallpaper(&self) -> Option<&str> {
        self.data.previous_wallpaper_path.as_deref()
    }

    pub fn record_wallpaper_change(&mut self, before: Option<&str>, after: &str) {
        if let Some(prev) = before.filter(|s| !s.trim().is_empty() && *s != after) {
            self.data.previous_wallpaper_path = Some(prev.to_string());
        }
        self.data.current_wallpaper_path = Some(after.to_string());
        self.data.last_domain = TaskDomain::Wallpaper;
        self.persist();
    }

    /// Record any completed turn (including `GuiCursor`, `SystemControl`, `OpenApp`, `OpenSettings`).
    pub fn record_turn(
        &mut self,
        user: &str,
        route: &str,
        domain: TaskDomain,
        app: Option<String>,
        ok: bool,
        summary: &str,
    ) {
        if domain != TaskDomain::None && domain != TaskDomain::Chat {
            self.data.last_domain = domain;
        }
        if let Some(a) = &app {
            if !a.trim().is_empty() {
                self.data.last_app = Some(a.trim().to_string());
            }
        }
        self.data.turns.push(TurnMemory {
            user: user.chars().take(240).collect(),
            route: route.chars().take(80).collect(),
            domain,
            app,
            ok,
            summary: summary.chars().take(240).collect(),
            ts: Utc::now().to_rfc3339(),
        });
        if self.data.turns.len() > MAX_TURN_HISTORY {
            let drop_n = self.data.turns.len() - MAX_TURN_HISTORY;
            self.data.turns.drain(0..drop_n);
        }
        self.persist();
    }

    /// Handle explicit memory commands (`"remember that ..."`, `"what did you just do"`, `"forget ..."`).
    pub fn handle_memory_command(&mut self, raw: &str) -> Option<String> {
        let trimmed = raw.trim();
        let low = trimmed
            .to_ascii_lowercase()
            .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
            .to_string();

        for prefix in ["remember that ", "remember: ", "remember "] {
            if low.starts_with(prefix) {
                let body = trimmed[prefix.len()..].trim();
                if body.len() >= 3 {
                    let (k, v) = if let Some((left, right)) = body.split_once(" is ") {
                        (left.trim().to_ascii_lowercase(), right.trim().to_string())
                    } else if let Some((left, right)) = body.split_once(" = ") {
                        (left.trim().to_ascii_lowercase(), right.trim().to_string())
                    } else {
                        let key = format!("note_{}", self.data.facts.len() + 1);
                        (key, body.to_string())
                    };
                    if self.data.facts.len() >= MAX_FACTS && !self.data.facts.contains_key(&k) {
                        if let Some(first_key) = self.data.facts.keys().next().cloned() {
                            self.data.facts.remove(&first_key);
                        }
                    }
                    self.data.facts.insert(k.clone(), v.clone());
                    self.persist();
                    return Some(format!("Saved to local memory: {k} = {v}"));
                }
            }
        }

        if let Some(rest) = low.strip_prefix("forget ") {
            let key = rest.trim().to_ascii_lowercase();
            if self.data.facts.remove(&key).is_some() {
                self.persist();
                return Some(format!("Forgot '{key}'."));
            }
            return Some(format!("No memory entry found for '{key}'."));
        }

        if matches!(
            low.as_str(),
            "show memory" | "what do you remember" | "list memory" | "my memory"
        ) {
            if self.data.facts.is_empty() && self.data.turns.is_empty() {
                return Some("Local memory is empty right now.".into());
            }
            let mut lines = Vec::new();
            if !self.data.facts.is_empty() {
                lines.push("Saved facts:".to_string());
                for (k, v) in &self.data.facts {
                    lines.push(format!("- {k}: {v}"));
                }
            }
            if let Some(last) = self.data.turns.last() {
                lines.push(format!(
                    "Last action: '{}' -> {} ({})",
                    last.user,
                    if last.ok { "OK" } else { "FAILED/INCOMPLETE" },
                    last.summary
                ));
            }
            return Some(lines.join("\n"));
        }

        if matches!(
            low.as_str(),
            "what did you just do" | "what happened" | "last action"
        ) {
            if let Some(last) = self.data.turns.last() {
                return Some(format!(
                    "Last task: '{}' [{}]\nRoute: {}\nOutcome: {}",
                    last.user,
                    if last.ok { "OK" } else { "FAILED/INCOMPLETE" },
                    last.route,
                    last.summary
                ));
            }
            return Some("No recorded desktop actions yet in this session.".into());
        }

        None
    }

    /// Resolve short/elliptical follow-ups (`"to full"`, `"reduce to 15"`, `"still not reduced"`,
    /// `"play tamil song"`) using recent working context so they never fall into blind Chat.
    pub fn resolve_follow_up(&self, raw: &str) -> ContextualRewrite {
        let trimmed = raw.trim();
        let low = trimmed
            .to_ascii_lowercase()
            .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
            .trim()
            .to_string();

        // 1. Complaint / "not changed" follow-up -> trigger real OS readback verification.
        let is_complaint = [
            "still not",
            "still now it is not",
            "not reduced",
            "not increased",
            "not changed",
            "did not change",
            "didn't change",
            "didnt change",
            "nothing changed",
            "still bright",
            "still too bright",
            "still dark",
            "still loud",
            "still quiet",
        ]
        .iter()
        .any(|p| low.contains(p));
        if is_complaint {
            let recheck = if low.contains("bright") || low.contains("dark") {
                Some(TaskDomain::Brightness)
            } else if low.contains("loud") || low.contains("quiet") || low.contains("vol") {
                Some(TaskDomain::Volume)
            } else if matches!(
                self.data.last_domain,
                TaskDomain::Brightness | TaskDomain::Volume | TaskDomain::Wallpaper
            ) {
                Some(self.data.last_domain)
            } else {
                None
            };
            if recheck.is_some() {
                return ContextualRewrite {
                    prompt: trimmed.to_string(),
                    injected_app: self.data.last_app.clone(),
                    recheck_domain: recheck,
                };
            }
        }

        // 2. Elliptical numeric/max adjustments tied to the last Brightness or Volume action.
        if matches!(self.data.last_domain, TaskDomain::Brightness | TaskDomain::Volume) {
            let domain_word = if self.data.last_domain == TaskDomain::Brightness {
                "brightness"
            } else {
                "volume"
            };
            let explicit_domain = low.contains("bright")
                || low.contains("volum")
                || low.contains("volume")
                || low.contains("sound")
                || low.contains("wallpaper")
                || low.contains("background");
            if !explicit_domain {
                if matches!(
                    low.as_str(),
                    "to full" | "full" | "max" | "to max" | "maximum" | "100" | "100%" | "all the way"
                ) {
                    return ContextualRewrite {
                        prompt: format!("set {domain_word} to 100%"),
                        injected_app: None,
                        recheck_domain: None,
                    };
                }
                if let Some(pct) = parse_elliptical_percent(&low) {
                    return ContextualRewrite {
                        prompt: format!("set {domain_word} to {pct}%"),
                        injected_app: None,
                        recheck_domain: None,
                    };
                }
            }
        }

        // 3. Inject last active app for short media/settings follow-ups.
        let mut injected_app = None;
        if (low.starts_with("play ") || low == "play")
            && !low.contains("apple music")
            && !low.contains("spotify")
            && !low.contains("youtube")
        {
            if let Some(app) = &self.data.last_app {
                let a_low = app.to_ascii_lowercase();
                if a_low.contains("music") || a_low.contains("spotify") || a_low.contains("media") {
                    injected_app = Some(app.clone());
                }
            }
        }
        if (low.contains("wallpaper") || low.contains("background"))
            && self.data.last_app.as_deref() == Some("Settings")
        {
            injected_app = Some("Settings".into());
        }

        ContextualRewrite {
            prompt: trimmed.to_string(),
            injected_app,
            recheck_domain: None,
        }
    }

    /// Compact context block injected into LLM chat & Skydive prompts.
    pub fn render_context_block(&self) -> String {
        let mut lines = Vec::new();
        if !self.data.facts.is_empty() {
            let facts: String = self
                .data
                .facts
                .iter()
                .take(8)
                .map(|(k, v)| format!("{k}={v}"))
                .collect::<Vec<_>>()
                .join(", ");
            lines.push(format!("Saved user memory: {facts}"));
        }
        if let Some(app) = &self.data.last_app {
            lines.push(format!("Last active app: {app}"));
        }
        if self.data.last_domain != TaskDomain::None {
            lines.push(format!("Last domain: {:?}", self.data.last_domain));
        }
        if let Some(b) = self.data.last_brightness_target {
            lines.push(format!("Last requested brightness: {b}%"));
        }
        if let Some(v) = self.data.last_volume_target {
            lines.push(format!("Last requested volume: {v}%"));
        }
        if let Some(prev) = &self.data.previous_wallpaper_path {
            lines.push(format!("Previous wallpaper: {prev}"));
        }
        let recent: Vec<String> = self
            .data
            .turns
            .iter()
            .rev()
            .take(5)
            .rev()
            .map(|t| {
                format!(
                    "- User: \"{}\" -> [{}|{}] {}",
                    t.user,
                    t.route,
                    if t.ok { "OK" } else { "FAILED" },
                    t.summary.chars().take(100).collect::<String>()
                )
            })
            .collect();
        if !recent.is_empty() {
            lines.push("Recent desktop actions (truth):".into());
            lines.extend(recent);
        }
        lines.join("\n")
    }

    /// Concise list of recent user messages for retry resolution.
    pub fn recent_user_messages(&self) -> Vec<String> {
        self.data.turns.iter().map(|t| t.user.clone()).collect()
    }

    /// Snapshot of saved user facts for the `Memory` UI tab.
    pub fn snapshot_facts(&self) -> Vec<(String, String)> {
        self.data
            .facts
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect()
    }
}

fn parse_elliptical_percent(low: &str) -> Option<u8> {
    let prefixes = [
        "reduce to ",
        "lower to ",
        "decrease to ",
        "increase to ",
        "raise to ",
        "set to ",
        "make it ",
        "to ",
        "reduce ",
        "set ",
    ];
    let rest = prefixes
        .iter()
        .find_map(|p| low.strip_prefix(p))
        .unwrap_or(low)
        .trim();
    let tok = rest.trim_end_matches('%').trim();
    if !tok.is_empty() && tok.bytes().all(|b| b.is_ascii_digit()) {
        return tok.parse::<u8>().ok().map(|v| v.min(100));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_brightness_and_complaint_followups_from_real_log() {
        let tmp = std::env::temp_dir().join(format!("paradox-mem-test-{}.json", uuid::Uuid::new_v4()));
        let mut store = MemoryStore::load(tmp.clone());

        store.set_brightness_target(15);
        store.record_turn(
            "increase the brightness",
            "SystemControl(BrightnessUp)",
            TaskDomain::Brightness,
            None,
            true,
            "Brightness set to 15%.",
        );

        let r1 = store.resolve_follow_up("to full");
        assert_eq!(r1.prompt, "set brightness to 100%");

        let r2 = store.resolve_follow_up("reduce to 15");
        assert_eq!(r2.prompt, "set brightness to 15%");

        let r3 = store.resolve_follow_up("still now it is not reduced");
        assert_eq!(r3.recheck_domain, Some(TaskDomain::Brightness));

        // Memory persists across reloads.
        store.handle_memory_command("remember that music app is Apple Music");
        let reloaded = MemoryStore::load(tmp.clone());
        assert!(reloaded.render_context_block().contains("music app=Apple Music"));
        assert!(reloaded.render_context_block().contains("increase the brightness"));

        // Injects Apple Music for short "play tamil song" follow-up.
        let mut store2 = reloaded;
        store2.record_turn(
            "open apple music",
            "OpenApp",
            TaskDomain::App,
            Some("Apple Music".into()),
            true,
            "Opened Apple Music",
        );
        assert_eq!(
            store2.resolve_follow_up("play tamil song").injected_app,
            Some("Apple Music".into())
        );

        let _ = fs::remove_file(&tmp);
    }
}
