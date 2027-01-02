//! Cross-session redacted chat archive, preference distillation, and self-improvement hints.
//!
//! Stores:
//! - `<paradox_dir>/chat_archive.jsonl`: append-only rotated archive (5 MB cap, 2 rotated backups)
//! - `<paradox_dir>/profile.json`: distilled language/tone prefs, aliases, and capped `learned_hints` (<= 20)

use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;

use chrono::Utc;
use serde::{Deserialize, Serialize};

use crate::agent::conversational::{ReplyLang, ToneMode};
use crate::agent::trace_log::redact_secrets;
use crate::config::default_vault_path;

pub const MAX_ARCHIVE_BYTES: u64 = 5 * 1024 * 1024;
pub const MAX_LEARNED_HINTS: usize = 20;
const MAX_INJECTED_HINTS: usize = 8;
const DISTILL_EVERY_N_TURNS: u32 = 10;

/// Single actionable lesson distilled from past failures, retries, or user corrections.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LearnedHint {
    pub id: String,
    pub text: String,
    pub domain: String,
    pub hits: u32,
    pub updated_ts: String,
}

/// Persisted cross-session user profile and distilled self-improvement hints.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct UserProfile {
    #[serde(default)]
    pub preferred_language: Option<ReplyLang>,
    #[serde(default)]
    pub preferred_tone: Option<ToneMode>,
    #[serde(default)]
    pub aliases: BTreeMap<String, String>,
    #[serde(default)]
    pub learned_hints: Vec<LearnedHint>,
    #[serde(default)]
    pub turns_since_distill: u32,
    #[serde(default)]
    pub last_distilled_ts: Option<String>,
    #[serde(default)]
    pub archive_count: u64,
}

/// One secret-redacted archived conversation turn.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArchiveEntry {
    pub ts: String,
    pub user: String,
    pub chat_reply: String,
    pub route: String,
    pub domain: String,
    pub app: Option<String>,
    pub ok: bool,
    pub language: ReplyLang,
    pub error_kind: Option<String>,
}

/// Detect when the user is correcting PARADOX's previous attempt.
pub fn is_correction_phrase(text: &str) -> bool {
    let low = text.trim().to_ascii_lowercase();
    const PATTERNS: &[&str] = &[
        "no not that",
        "not that",
        "wrong app",
        "wrong one",
        "still not",
        "didn't work",
        "didnt work",
        "try again",
        "not reduced",
        "not increased",
        "change back",
        "thappu",
        "அல்ல",
        "தவறு",
    ];
    PATTERNS.iter().any(|p| low.contains(p))
}

fn default_dir() -> PathBuf {
    match default_vault_path().parent() {
        Some(dir) => dir.to_path_buf(),
        None => PathBuf::from("."),
    }
}

/// Manages `<dir>/chat_archive.jsonl` and `<dir>/profile.json`.
pub struct SelfImprover {
    dir: PathBuf,
    profile: UserProfile,
    recent_buffer: Vec<ArchiveEntry>,
}

impl SelfImprover {
    pub fn load(dir: PathBuf) -> Self {
        let _ = fs::create_dir_all(&dir);
        let profile_path = dir.join("profile.json");
        let profile = fs::read_to_string(&profile_path)
            .ok()
            .and_then(|s| serde_json::from_str::<UserProfile>(&s).ok())
            .unwrap_or_default();
        let mut s = Self {
            dir,
            profile,
            recent_buffer: Vec::new(),
        };
        s.recent_buffer = s.read_recent_archive(40);
        s
    }

    pub fn load_default() -> Self {
        Self::load(default_dir())
    }

    pub fn profile(&self) -> &UserProfile {
        &self.profile
    }

    pub fn set_preferred_tone(&mut self, tone: ToneMode) {
        self.profile.preferred_tone = Some(tone);
        self.persist_profile();
    }

    pub fn set_preferred_language(&mut self, lang: Option<ReplyLang>) {
        self.profile.preferred_language = lang;
        self.persist_profile();
    }

    fn archive_path(&self) -> PathBuf {
        self.dir.join("chat_archive.jsonl")
    }

    fn profile_path(&self) -> PathBuf {
        self.dir.join("profile.json")
    }

    fn persist_profile(&self) {
        let _ = fs::create_dir_all(&self.dir);
        let Ok(json) = serde_json::to_string_pretty(&self.profile) else {
            return;
        };
        let tmp = self.profile_path().with_extension("json.tmp");
        if fs::write(&tmp, json.as_bytes()).is_ok() {
            let _ = fs::rename(&tmp, self.profile_path());
        }
    }

    pub fn should_rotate_archive(size_bytes: u64) -> bool {
        size_bytes >= MAX_ARCHIVE_BYTES
    }

    fn rotate_archive_if_needed(&self) {
        let active = self.archive_path();
        let Ok(meta) = fs::metadata(&active) else {
            return;
        };
        if !Self::should_rotate_archive(meta.len()) {
            return;
        }
        let backup1 = self.dir.join("chat_archive.jsonl.1");
        let backup2 = self.dir.join("chat_archive.jsonl.2");
        let _ = fs::remove_file(&backup2);
        if backup1.exists() {
            let _ = fs::rename(&backup1, &backup2);
        }
        let _ = fs::rename(&active, &backup1);
    }

    /// Record a redacted conversation turn into `chat_archive.jsonl`.
    pub fn record_turn(&mut self, mut entry: ArchiveEntry) {
        entry.user = redact_secrets(&entry.user).chars().take(400).collect();
        entry.chat_reply = redact_secrets(&entry.chat_reply).chars().take(600).collect();
        entry.error_kind = entry
            .error_kind
            .map(|e| redact_secrets(&e).chars().take(120).collect());

        let _ = fs::create_dir_all(&self.dir);
        self.rotate_archive_if_needed();
        if let Ok(mut line) = serde_json::to_string(&entry) {
            line.push('\n');
            if let Ok(mut f) = OpenOptions::new()
                .create(true)
                .append(true)
                .open(self.archive_path())
            {
                let _ = f.write_all(line.as_bytes());
            }
        }
        self.profile.archive_count = self.profile.archive_count.saturating_add(1);
        self.profile.turns_since_distill = self.profile.turns_since_distill.saturating_add(1);
        self.recent_buffer.push(entry);
        if self.recent_buffer.len() > 60 {
            let drop_n = self.recent_buffer.len() - 60;
            self.recent_buffer.drain(0..drop_n);
        }
        self.persist_profile();
    }

    pub fn should_distill(&self, user_text: &str, ok: bool) -> bool {
        let was_cancel = self
            .recent_buffer
            .last()
            .map(|e| e.error_kind.as_deref() == Some("cancelled"))
            .unwrap_or(false);
        if was_cancel {
            return false;
        }
        !ok || is_correction_phrase(user_text) || self.profile.turns_since_distill >= DISTILL_EVERY_N_TURNS
    }

    pub fn upsert_hint(&mut self, domain: &str, raw_text: &str) -> bool {
        let clean: String = redact_secrets(raw_text)
            .trim()
            .chars()
            .take(120)
            .collect();
        if clean.len() < 6 {
            return false;
        }
        let norm_key = clean.to_ascii_lowercase();
        let now = Utc::now().to_rfc3339();
        if let Some(existing) = self
            .profile
            .learned_hints
            .iter_mut()
            .find(|h| h.text.to_ascii_lowercase() == norm_key)
        {
            existing.hits = existing.hits.saturating_add(1);
            existing.updated_ts = now;
            return true;
        }
        let short_id = uuid::Uuid::new_v4().to_string()[..8].to_string();
        self.profile.learned_hints.push(LearnedHint {
            id: short_id,
            text: clean,
            domain: domain.to_string(),
            hits: 1,
            updated_ts: now,
        });
        if self.profile.learned_hints.len() > MAX_LEARNED_HINTS {
            self.profile
                .learned_hints
                .sort_by(|a, b| b.hits.cmp(&a.hits).then_with(|| b.updated_ts.cmp(&a.updated_ts)));
            self.profile.learned_hints.truncate(MAX_LEARNED_HINTS);
        }
        true
    }

    /// Apply LLM-extracted `(domain, hint)` pairs with secret redaction & cap.
    pub fn apply_llm_hints(&mut self, hints: Vec<(String, String)>) {
        for (domain, text) in hints {
            self.upsert_hint(&domain, &text);
        }
        self.profile.last_distilled_ts = Some(Utc::now().to_rfc3339());
        self.profile.turns_since_distill = 0;
        self.persist_profile();
    }

    /// Zero-API offline distillation across recent turns (language preference + repeated failures).
    pub fn distill_deterministic(&mut self) -> bool {
        let mut changed = false;
        let before_lang = self.profile.preferred_language;

        // Only update preferred_language when there is a strong >= 70% majority across >= 4 turns,
        // and never overwrite Tamil back to English from noisy STT-only runs.
        let mut counts = (0usize, 0usize, 0usize); // (en, ta, tanglish)
        for e in self.recent_buffer.iter().rev().take(10) {
            match e.language {
                ReplyLang::En => counts.0 += 1,
                ReplyLang::Ta => counts.1 += 1,
                ReplyLang::Tanglish => counts.2 += 1,
            }
        }
        let total = counts.0 + counts.1 + counts.2;
        if total >= 4 {
            let ta_share = (counts.1 + counts.2) as f32 / total as f32;
            let en_share = counts.0 as f32 / total as f32;
            let next_lang = if ta_share >= 0.4 {
                if counts.1 >= counts.2 {
                    Some(ReplyLang::Ta)
                } else {
                    Some(ReplyLang::Tanglish)
                }
            } else if en_share >= 0.7 && before_lang != Some(ReplyLang::Ta) {
                Some(ReplyLang::En)
            } else {
                None
            };
            if let Some(nl) = next_lang {
                self.profile.preferred_language = Some(nl);
                if self.profile.preferred_language != before_lang {
                    changed = true;
                }
            }
        }

        // Detect repeated REAL failures by (domain, app) — ignore user cancellations.
        let mut fail_counts: BTreeMap<(String, String), usize> = BTreeMap::new();
        for e in self.recent_buffer.iter().rev().take(20) {
            if !e.ok && e.error_kind.as_deref() != Some("cancelled") {
                let app = e.app.clone().unwrap_or_else(|| "general".into());
                *fail_counts.entry((e.domain.clone(), app)).or_insert(0) += 1;
            }
        }
        for ((domain, app), count) in fail_counts {
            if count >= 2 {
                let hint = if app == "general" {
                    format!("Verify '{domain}' actions with OS readback before claiming success.")
                } else {
                    format!("Recent '{app}' ({domain}) attempts failed — prefer UIA focus or native shortcuts first.")
                };
                if self.upsert_hint(&domain, &hint) {
                    changed = true;
                }
            }
        }

        self.profile.last_distilled_ts = Some(Utc::now().to_rfc3339());
        self.profile.turns_since_distill = 0;
        self.persist_profile();
        changed
    }

    pub fn delete_hint(&mut self, id: &str) -> bool {
        let len_before = self.profile.learned_hints.len();
        self.profile.learned_hints.retain(|h| h.id != id);
        let removed = self.profile.learned_hints.len() != len_before;
        if removed {
            self.persist_profile();
        }
        removed
    }

    pub fn clear_hints(&mut self) {
        self.profile.learned_hints.clear();
        self.persist_profile();
    }

    pub fn read_recent_archive(&self, limit: usize) -> Vec<ArchiveEntry> {
        let Ok(raw) = fs::read_to_string(self.archive_path()) else {
            return Vec::new();
        };
        let mut entries: Vec<ArchiveEntry> = raw
            .lines()
            .filter_map(|l| serde_json::from_str::<ArchiveEntry>(l).ok())
            .collect();
        if entries.len() > limit {
            entries.drain(0..entries.len() - limit);
        }
        entries
    }

    /// Compact block (`<= 8` hints) injected into planner, chat, and ToolForge prompts.
    pub fn render_hints_block(&self) -> String {
        let mut lines = Vec::new();
        if let Some(lang) = self.profile.preferred_language {
            lines.push(format!("Preferred language: {}", lang.label()));
        }
        if !self.profile.aliases.is_empty() {
            let pairs: Vec<String> = self
                .profile
                .aliases
                .iter()
                .take(6)
                .map(|(k, v)| format!("{k} -> {v}"))
                .collect();
            lines.push(format!("User aliases: {}", pairs.join(", ")));
        }
        if !self.profile.learned_hints.is_empty() {
            lines.push("Learned self-improvement hints:".into());
            for h in self.profile.learned_hints.iter().take(MAX_INJECTED_HINTS) {
                lines.push(format!("- {}", h.text));
            }
        }
        lines.join("\n")
    }
}

/// Handle explicit self-improvement inspection/deletion commands from chat.
pub fn handle_self_improve_command(si: &mut SelfImprover, raw: &str) -> Option<String> {
    let low = raw
        .trim()
        .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
        .to_ascii_lowercase();
    if matches!(
        low.as_str(),
        "what did you learn" | "show learned hints" | "list hints" | "self improvement"
    ) {
        let hints = &si.profile().learned_hints;
        if hints.is_empty() {
            return Some("I haven't saved any self-improvement hints yet.".into());
        }
        let mut lines = vec![format!(
            "Here's what I've learned across {} archived turns:",
            si.profile().archive_count
        )];
        for h in hints.iter().take(MAX_INJECTED_HINTS) {
            lines.push(format!("- [{}] {}", h.id, h.text));
        }
        return Some(lines.join("\n"));
    }
    if let Some(rest) = low.strip_prefix("forget hint ") {
        let id = rest.trim();
        if si.delete_hint(id) {
            return Some(format!("Removed learned hint {id}."));
        }
        return Some(format!("I couldn't find a learned hint with id {id}."));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_entry(user: &str, reply: &str, domain: &str, app: Option<&str>, ok: bool, lang: ReplyLang) -> ArchiveEntry {
        ArchiveEntry {
            ts: Utc::now().to_rfc3339(),
            user: user.into(),
            chat_reply: reply.into(),
            route: "test".into(),
            domain: domain.into(),
            app: app.map(String::from),
            ok,
            language: lang,
            error_kind: if ok { None } else { Some("failed".into()) },
        }
    }

    #[test]
    fn redacts_secrets_in_archive_and_hints() {
        let dir = std::env::temp_dir().join(format!("paradox-si-sec-{}", uuid::Uuid::new_v4()));
        let mut si = SelfImprover::load(dir.clone());
        si.record_turn(mk_entry(
            "use Bearer sk-secret1234567890",
            "key=AIzaSySecret1234567890",
            "chat",
            None,
            true,
            ReplyLang::En,
        ));
        si.upsert_hint("chat", "Never log Bearer sk-secret1234567890 or AIzaSySecret1234567890");
        si.apply_llm_hints(vec![]);

        let archive_raw = fs::read_to_string(dir.join("chat_archive.jsonl")).unwrap();
        let profile_raw = fs::read_to_string(dir.join("profile.json")).unwrap();
        assert!(!archive_raw.contains("sk-secret1234567890"));
        assert!(!archive_raw.contains("AIzaSySecret1234567890"));
        assert!(!profile_raw.contains("sk-secret1234567890"));
        assert!(!profile_raw.contains("AIzaSySecret1234567890"));
        assert!(archive_raw.contains("[REDACTED]"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn distills_failures_corrections_and_caps_hints_at_20() {
        let dir = std::env::temp_dir().join(format!("paradox-si-cap-{}", uuid::Uuid::new_v4()));
        let mut si = SelfImprover::load(dir.clone());
        for i in 0..25 {
            si.upsert_hint("app", &format!("Unique lesson number {i} for desktop tasks"));
        }
        si.upsert_hint("app", "Unique lesson number 24 for desktop tasks");
        assert_eq!(si.profile().learned_hints.len(), MAX_LEARNED_HINTS);
        let merged = si
            .profile()
            .learned_hints
            .iter()
            .find(|h| h.text.contains("number 24"))
            .unwrap();
        assert_eq!(merged.hits, 2);

        let block_lines = si.render_hints_block().lines().count();
        assert!(block_lines <= MAX_INJECTED_HINTS + 3);

        // Two failures trigger deterministic hint creation.
        si.record_turn(mk_entry("play song", "failed", "media", Some("Apple Music"), false, ReplyLang::Ta));
        si.record_turn(mk_entry("play song again", "failed", "media", Some("Apple Music"), false, ReplyLang::Ta));
        assert!(si.should_distill("wrong app", true));
        assert!(si.distill_deterministic());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn delete_hint_and_reload_persists() {
        let dir = std::env::temp_dir().join(format!("paradox-si-del-{}", uuid::Uuid::new_v4()));
        let mut si = SelfImprover::load(dir.clone());
        si.record_turn(mk_entry("hi", "hello", "chat", None, true, ReplyLang::En));
        si.upsert_hint("chat", "Keep answers short and warm for greetings");
        si.apply_llm_hints(vec![]);
        let id = si.profile().learned_hints[0].id.clone();
        assert!(si.delete_hint(&id));

        let reloaded = SelfImprover::load(dir.clone());
        assert!(reloaded.profile().learned_hints.is_empty());
        assert_eq!(reloaded.profile().archive_count, 1);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn detects_rotation_and_language_preference() {
        assert!(!SelfImprover::should_rotate_archive(MAX_ARCHIVE_BYTES - 1));
        assert!(SelfImprover::should_rotate_archive(MAX_ARCHIVE_BYTES));

        let dir = std::env::temp_dir().join(format!("paradox-si-lang-{}", uuid::Uuid::new_v4()));
        let mut si = SelfImprover::load(dir.clone());
        for _ in 0..4 {
            si.record_turn(mk_entry("வணக்கம்", "வணக்கம் நண்பா", "chat", None, true, ReplyLang::Ta));
        }
        si.record_turn(mk_entry("hi", "hey", "chat", None, true, ReplyLang::En));
        si.distill_deterministic();
        assert_eq!(si.profile().preferred_language, Some(ReplyLang::Ta));
        let _ = fs::remove_dir_all(&dir);
    }
}
