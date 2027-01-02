//! Local-first hybrid memory orchestrator combining best patterns from open-source systems:
//! - **Mem0**: atomic structured facts with explicit `Add` / `Update` / `Invalidate` conflict resolution
//! - **Zep / Graphiti**: bi-temporal validity (`valid_from`, `invalid_at`, `superseded_by`) + entity triples
//! - **Letta / MemGPT**: tiered context blocks (`Core`, `Procedures`, `Working`, `Recall`)
//! - **Hindsight**: pure-Rust BM25-lite + entity overlap + recency decay + salience retrieval (`<2ms`, 0 deps)
//!
//! Persisted atomically to `<paradox_dir>/memory_graph.json`, secret-redacted via [`redact_secrets`].

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::agent::self_improve::ArchiveEntry;
use crate::agent::trace_log::redact_secrets;
use crate::config::default_vault_path;

const MAX_ACTIVE_NODES: usize = 128;
const MAX_TOTAL_NODES: usize = 256;
const MAX_CONTEXT_CHARS: usize = 1500;
const MAX_INJECTED_PROCEDURES: usize = 6;
const MAX_INJECTED_RECALL: usize = 4;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryKind {
    #[default]
    Fact,
    Preference,
    Procedure,
    Alias,
    Entity,
}

impl MemoryKind {
    pub fn tag(self) -> &'static str {
        match self {
            MemoryKind::Fact => "FACT",
            MemoryKind::Preference => "PREF",
            MemoryKind::Procedure => "RULE",
            MemoryKind::Alias => "ALIAS",
            MemoryKind::Entity => "ENTITY",
        }
    }
}

/// Bi-temporal memory node (`invalid_at == None` means currently active).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MemoryNode {
    pub id: String,
    pub kind: MemoryKind,
    pub subject: String,
    pub relation: String,
    pub object: String,
    pub text: String,
    pub domain: String,
    pub salience: f32,
    pub hits: u32,
    pub valid_from: String,
    #[serde(default)]
    pub invalid_at: Option<String>,
    #[serde(default)]
    pub superseded_by: Option<String>,
    pub source: String,
}

impl MemoryNode {
    pub fn is_active(&self) -> bool {
        self.invalid_at.is_none()
    }
}

/// Mem0-style atomic mutation emitted by explicit capture or optional LLM extraction.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum MemoryOp {
    Add {
        kind: MemoryKind,
        subject: String,
        relation: String,
        object: String,
        text: String,
        domain: String,
        salience: f32,
    },
    Update {
        target_id: String,
        text: String,
        object: String,
    },
    Invalidate {
        target_id: String,
    },
}

/// Ranked recall hit from active graph nodes or cross-session `chat_archive.jsonl`.
#[derive(Debug, Clone, PartialEq)]
pub struct RecallHit {
    pub score: f32,
    pub source: &'static str, // "graph" | "archive"
    pub text: String,
    pub ts: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct GraphStoreData {
    #[serde(default)]
    nodes: Vec<MemoryNode>,
    #[serde(default)]
    migrated_legacy_facts: bool,
}

pub fn default_memory_graph_path() -> PathBuf {
    match default_vault_path().parent() {
        Some(dir) => dir.join("memory_graph.json"),
        None => PathBuf::from("memory_graph.json"),
    }
}

fn tokenize(text: &str) -> BTreeSet<String> {
    const STOP: &[&str] = &[
        "the", "and", "for", "that", "this", "with", "from", "have", "you", "your", "are",
        "was", "were", "can", "will", "just", "not", "but", "what", "when", "where", "how",
        "who", "hey", "pls", "please", "now", "then", "into", "about", "there", "here",
        "need", "want", "like", "know", "make", "give", "tell", "sure", "okay", "yeah",
    ];
    text.to_ascii_lowercase()
        .split(|c: char| !c.is_ascii_alphanumeric() && c != '+' && c != '_')
        .filter(|tok| tok.len() >= 2 && !STOP.contains(tok))
        .map(String::from)
        .collect()
}

fn recency_boost(ts_rfc3339: &str, now: DateTime<Utc>) -> f32 {
    let Ok(dt) = DateTime::parse_from_rfc3339(ts_rfc3339) else {
        return 0.25;
    };
    let hours = now
        .signed_duration_since(dt.with_timezone(&Utc))
        .num_minutes()
        .max(0) as f32
        / 60.0;
    // Gentle exponential decay (~72h half-life) so recent sessions stay warm without erasing rules.
    (-hours / 104.0).exp().clamp(0.08, 1.0)
}

fn bm25_lite(query_toks: &BTreeSet<String>, doc_text: &str) -> f32 {
    if query_toks.is_empty() {
        return 0.0;
    }
    let doc_toks = tokenize(doc_text);
    if doc_toks.is_empty() {
        return 0.0;
    }
    let mut overlap = 0.0f32;
    for q in query_toks {
        if doc_toks.contains(q) {
            overlap += 1.0;
        } else if doc_toks.iter().any(|d| d.starts_with(q) || q.starts_with(d)) {
            overlap += 0.55;
        }
    }
    let norm = (doc_toks.len() as f32).sqrt().max(1.5);
    (overlap / query_toks.len() as f32) * (1.0 + (overlap / norm))
}

fn short_id() -> String {
    uuid::Uuid::new_v4().to_string()[..8].to_string()
}

fn norm_key(s: &str) -> String {
    s.trim().to_ascii_lowercase()
}

fn guess_domain(text: &str) -> &'static str {
    let low = text.to_ascii_lowercase();
    if low.contains("tamil") || low.contains("tanglish") || low.contains("english") || low.contains("voice") {
        "language"
    } else if low.contains("alt space") || low.contains("alt+space") || low.contains("search") || low.contains("click") || low.contains("enter") || low.contains("shortcut") || low.contains("ctrl") {
        "workflow"
    } else if low.contains("music") || low.contains("song") || low.contains("apple music") || low.contains("spotify") {
        "media"
    } else if low.contains("whatsapp") || low.contains("linkedin") || low.contains("contact") || low.contains("send") {
        "comms"
    } else if low.contains("wallpaper") || low.contains("brightness") || low.contains("volume") || low.contains("setting") {
        "system"
    } else {
        "general"
    }
}

/// Detect whether a user message looks like a durable tip, preference, rule, or correction
/// worth running optional Mem0-style structured LLM extraction on.
pub fn should_extract_memories_llm(text: &str) -> bool {
    let low = text.trim().to_ascii_lowercase();
    const CUES: &[&str] = &[
        "remember", "always ", "never ", "from now on", "next time", "keep in mind",
        "note that", "prefer ", "don't forget", "dont forget", "my name is", "call ",
        "when you ", "instead of ", "not to click", "press enter", "i like ", "i use ",
    ];
    low.len() >= 14 && CUES.iter().any(|c| low.contains(c))
}

/// Parse an explicit remember/rule/alias/forget command without needing an LLM call.
fn parse_explicit_capture(raw: &str) -> Option<(MemoryKind, String, String, String, String)> {
    let trimmed = raw.trim().trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'));
    let low = trimmed.to_ascii_lowercase();

    const REMEMBER_PREFIXES: &[&str] = &[
        "you must remember that ",
        "always remember that ",
        "please remember that ",
        "remember that ",
        "you must remember ",
        "always remember ",
        "please remember ",
        "remember when ",
        "remember to ",
        "remember: ",
        "remember ",
        "keep in mind that ",
        "keep in mind ",
        "note that ",
        "don't forget that ",
        "dont forget that ",
        "don't forget ",
        "dont forget ",
        "from now on, ",
        "from now on ",
        "next time, ",
        "next time ",
    ];

    let body = REMEMBER_PREFIXES.iter().find_map(|p| {
        if low.starts_with(p) {
            Some((p, trimmed[p.len()..].trim()))
        } else {
            None
        }
    });
    let (prefix, content) = body?;
    if content.len() < 4 {
        return None;
    }
    let content_low = content.to_ascii_lowercase();

    // Procedural rule: "when you press alt space ... you need to press enter, not to click"
    if prefix.contains("when")
        || prefix.contains("next time")
        || prefix.contains("remember to")
        || content_low.starts_with("when ")
        || content_low.starts_with("always ")
        || content_low.starts_with("never ")
        || content_low.starts_with("after ")
        || content_low.contains("press enter")
        || content_low.contains("not to click")
        || content_low.contains("instead of ")
    {
        let subj = guess_domain(content).to_string();
        let text = if prefix.contains("remember when") && !content_low.starts_with("when ") {
            format!("When {content}")
        } else {
            content.to_string()
        };
        return Some((
            MemoryKind::Procedure,
            subj,
            "rule".into(),
            content.chars().take(120).collect(),
            text,
        ));
    }

    // Alias / structured key=value fact: "ppt means PowerPoint", "music app is Apple Music"
    for sep in [" means ", " stands for ", " is short for ", " alias for "] {
        if let Some((l, r)) = split_ci_once(content, sep) {
            let l = l.trim();
            let r = r.trim();
            if !l.is_empty() && !r.is_empty() && l.len() <= 24 && r.len() <= 48 {
                return Some((
                    MemoryKind::Alias,
                    norm_key(l),
                    "alias_of".into(),
                    r.to_string(),
                    format!("'{l}' means '{r}'"),
                ));
            }
        }
    }
    for sep in [" is ", " = "] {
        if let Some((l, r)) = split_ci_once(content, sep) {
            let l = l.trim();
            let r = r.trim();
            if !l.is_empty() && !r.is_empty() && l.len() <= 36 && r.len() <= 80 {
                let kind = if l.to_ascii_lowercase().contains("prefer")
                    || l.to_ascii_lowercase().contains("favorite")
                    || l.to_ascii_lowercase().contains("favourite")
                    || l.to_ascii_lowercase().contains("language")
                    || l.to_ascii_lowercase().contains("voice")
                {
                    MemoryKind::Preference
                } else {
                    MemoryKind::Fact
                };
                return Some((
                    kind,
                    norm_key(l),
                    "is".into(),
                    r.to_string(),
                    format!("{l} is {r}"),
                ));
            }
        }
    }

    // Preference vs general fact fallback.
    let kind = if prefix.contains("from now on")
        || content_low.contains("prefer ")
        || content_low.contains("i like ")
        || content_low.contains("speak ")
    {
        MemoryKind::Preference
    } else {
        MemoryKind::Fact
    };
    Some((
        kind,
        guess_domain(content).to_string(),
        "note".into(),
        content.chars().take(120).collect(),
        content.to_string(),
    ))
}

fn split_ci_once<'a>(haystack: &'a str, needle_lower: &str) -> Option<(&'a str, &'a str)> {
    let low = haystack.to_ascii_lowercase();
    let idx = low.find(needle_lower)?;
    Some((&haystack[..idx], &haystack[idx + needle_lower.len()..]))
}

/// Manages bi-temporal structured memory persisted at `<paradox_dir>/memory_graph.json`.
pub struct MemoryOrchestrator {
    path: PathBuf,
    data: GraphStoreData,
}

impl MemoryOrchestrator {
    pub fn load(
        path: PathBuf,
        legacy_facts: &[(String, String)],
        legacy_aliases: &BTreeMap<String, String>,
    ) -> Self {
        let data = fs::read_to_string(&path)
            .ok()
            .and_then(|s| serde_json::from_str::<GraphStoreData>(&s).ok())
            .unwrap_or_default();
        let mut s = Self { path, data };
        if !s.data.migrated_legacy_facts {
            let mut changed = false;
            for (k, v) in legacy_facts {
                s.add_or_supersede(
                    MemoryKind::Fact,
                    &norm_key(k),
                    "is",
                    v,
                    &format!("{k} is {v}"),
                    guess_domain(k),
                    0.75,
                    "legacy_memory",
                );
                changed = true;
            }
            for (k, v) in legacy_aliases {
                s.add_or_supersede(
                    MemoryKind::Alias,
                    &norm_key(k),
                    "alias_of",
                    v,
                    &format!("'{k}' means '{v}'"),
                    "app",
                    0.85,
                    "legacy_alias",
                );
                changed = true;
            }
            s.data.migrated_legacy_facts = true;
            if changed || !s.path.exists() {
                s.persist();
            }
        }
        s
    }

    pub fn load_default(
        legacy_facts: &[(String, String)],
        legacy_aliases: &BTreeMap<String, String>,
    ) -> Self {
        Self::load(default_memory_graph_path(), legacy_facts, legacy_aliases)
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

    /// Add a new node, invalidating conflicting prior active nodes with the same `(subject, relation)`
    /// for Facts/Preferences/Aliases (Graphiti bi-temporal superseding) or deduping matching rules.
    #[allow(clippy::too_many_arguments)]
    pub fn add_or_supersede(
        &mut self,
        kind: MemoryKind,
        subject: &str,
        relation: &str,
        object: &str,
        raw_text: &str,
        domain: &str,
        salience: f32,
        source: &str,
    ) -> MemoryNode {
        let clean_text: String = redact_secrets(raw_text).trim().chars().take(240).collect();
        let clean_obj: String = redact_secrets(object).trim().chars().take(160).collect();
        let subj_norm = norm_key(subject);
        let rel_norm = norm_key(relation);
        let text_norm = norm_key(&clean_text);
        let now = Utc::now().to_rfc3339();

        // Exact duplicate hit -> reinforce salience & hits instead of cloning.
        if let Some(existing) = self
            .data
            .nodes
            .iter_mut()
            .find(|n| n.is_active() && norm_key(&n.text) == text_norm)
        {
            existing.hits = existing.hits.saturating_add(1);
            existing.salience = (existing.salience + 0.05).min(1.0);
            existing.valid_from = now;
            let cloned = existing.clone();
            self.persist();
            return cloned;
        }

        let new_id = short_id();
        // Bi-temporal supersede for singular facts / preferences / aliases.
        if matches!(kind, MemoryKind::Fact | MemoryKind::Preference | MemoryKind::Alias)
            && !subj_norm.is_empty()
            && rel_norm != "note"
        {
            for n in &mut self.data.nodes {
                if n.is_active()
                    && n.kind == kind
                    && norm_key(&n.subject) == subj_norm
                    && norm_key(&n.relation) == rel_norm
                {
                    n.invalid_at = Some(now.clone());
                    n.superseded_by = Some(new_id.clone());
                }
            }
        }

        let node = MemoryNode {
            id: new_id,
            kind,
            subject: subject.trim().chars().take(48).collect(),
            relation: relation.trim().chars().take(24).collect(),
            object: clean_obj,
            text: clean_text,
            domain: domain.trim().chars().take(24).collect(),
            salience: salience.clamp(0.1, 1.0),
            hits: 1,
            valid_from: now,
            invalid_at: None,
            superseded_by: None,
            source: source.to_string(),
        };
        self.data.nodes.push(node.clone());
        self.prune();
        self.persist();
        node
    }

    fn prune(&mut self) {
        let active_count = self.data.nodes.iter().filter(|n| n.is_active()).count();
        if active_count > MAX_ACTIVE_NODES {
            let mut active_indices: Vec<usize> = self
                .data
                .nodes
                .iter()
                .enumerate()
                .filter(|(_, n)| n.is_active())
                .map(|(i, _)| i)
                .collect();
            active_indices.sort_by(|&a, &b| {
                let na = &self.data.nodes[a];
                let nb = &self.data.nodes[b];
                na.salience
                    .partial_cmp(&nb.salience)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then_with(|| na.hits.cmp(&nb.hits))
            });
            let drop_n = active_count - MAX_ACTIVE_NODES;
            let now = Utc::now().to_rfc3339();
            for idx in active_indices.into_iter().take(drop_n) {
                self.data.nodes[idx].invalid_at = Some(now.clone());
            }
        }
        if self.data.nodes.len() > MAX_TOTAL_NODES {
            // Drop oldest invalidated nodes first.
            let mut dead: Vec<usize> = self
                .data
                .nodes
                .iter()
                .enumerate()
                .filter(|(_, n)| !n.is_active())
                .map(|(i, _)| i)
                .collect();
            let over = self.data.nodes.len() - MAX_TOTAL_NODES;
            dead.truncate(over);
            dead.sort_unstable_by(|a, b| b.cmp(a));
            for idx in dead {
                self.data.nodes.remove(idx);
            }
        }
    }

    /// Capture natural remember/rule/alias/forget instructions directly (zero LLM tokens).
    pub fn capture_explicit_memory(&mut self, raw: &str) -> Option<String> {
        let trimmed = raw.trim();
        let low = trimmed
            .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
            .to_ascii_lowercase();

        if let Some(target) = low.strip_prefix("forget rule ").or_else(|| low.strip_prefix("forget ")) {
            let t = target.trim();
            if t.is_empty() || t.starts_with("hint ") {
                return None;
            }
            let now = Utc::now().to_rfc3339();
            let mut removed = 0usize;
            for n in &mut self.data.nodes {
                if n.is_active()
                    && (norm_key(&n.id) == t
                        || norm_key(&n.subject) == t
                        || norm_key(&n.text).contains(t))
                {
                    n.invalid_at = Some(now.clone());
                    removed += 1;
                }
            }
            if removed > 0 {
                self.persist();
                return Some(format!("Forgot {removed} saved memory item(s) matching '{t}'."));
            }
            return None;
        }

        let (kind, subject, relation, object, text) = parse_explicit_capture(trimmed)?;
        let domain = guess_domain(&text);
        let salience = match kind {
            MemoryKind::Procedure => 0.95,
            MemoryKind::Alias => 0.90,
            MemoryKind::Preference => 0.88,
            MemoryKind::Fact => 0.80,
            MemoryKind::Entity => 0.60,
        };
        let node = self.add_or_supersede(kind, &subject, &relation, &object, &text, domain, salience, "explicit");
        let reply = match node.kind {
            MemoryKind::Procedure => format!("Got it — I saved that rule for future tasks: {}", node.text),
            MemoryKind::Alias => format!("Saved alias: {}", node.text),
            MemoryKind::Preference => format!("Got it, I'll remember your preference: {}", node.text),
            _ => format!("Saved to local memory: {}", node.text),
        };
        Some(reply)
    }

    /// Resolve a user alias from active `Alias` nodes (e.g. `"resolve"` -> `"DaVinci Resolve"`).
    pub fn resolve_alias(&self, term: &str) -> Option<&str> {
        let q = norm_key(term);
        self.data
            .nodes
            .iter()
            .rev()
            .find(|n| n.is_active() && n.kind == MemoryKind::Alias && norm_key(&n.subject) == q)
            .map(|n| n.object.as_str())
    }

    /// Apply Mem0-style structured operations (`Add` / `Update` / `Invalidate`).
    pub fn apply_ops(&mut self, ops: Vec<MemoryOp>, source: &str) -> usize {
        let now = Utc::now().to_rfc3339();
        let mut applied = 0usize;
        for op in ops {
            match op {
                MemoryOp::Add {
                    kind,
                    subject,
                    relation,
                    object,
                    text,
                    domain,
                    salience,
                } => {
                    if text.trim().len() >= 6 {
                        self.add_or_supersede(
                            kind, &subject, &relation, &object, &text, &domain, salience, source,
                        );
                        applied += 1;
                    }
                }
                MemoryOp::Update {
                    target_id,
                    text,
                    object,
                } => {
                    if let Some(old) = self
                        .data
                        .nodes
                        .iter()
                        .find(|n| n.is_active() && n.id == target_id)
                        .cloned()
                    {
                        self.add_or_supersede(
                            old.kind,
                            &old.subject,
                            &old.relation,
                            &object,
                            &text,
                            &old.domain,
                            old.salience,
                            source,
                        );
                        applied += 1;
                    }
                }
                MemoryOp::Invalidate { target_id } => {
                    if let Some(n) = self
                        .data
                        .nodes
                        .iter_mut()
                        .find(|n| n.is_active() && n.id == target_id)
                    {
                        n.invalid_at = Some(now.clone());
                        applied += 1;
                    }
                }
            }
        }
        if applied > 0 {
            self.persist();
        }
        applied
    }

    /// Build prompt for optional Mem0-style Fast-LLM fact/rule extraction.
    pub fn build_extraction_prompt(&self, user_text: &str) -> String {
        let active_preview: String = self
            .data
            .nodes
            .iter()
            .filter(|n| n.is_active())
            .rev()
            .take(12)
            .map(|n| format!("- [{}|{}] {}", n.id, n.kind.tag(), n.text))
            .collect::<Vec<_>>()
            .join("\n");
        format!(
            "Extract durable user facts, app aliases, preferences, or desktop workflow rules as JSON.\n\
             Existing active memories:\n{active_preview}\n\
             User said: \"{user_text}\"\n\
             Ignore transient chatter. Reply ONLY JSON:\n\
             {{\"ops\":[{{\"op\":\"add\",\"kind\":\"procedure|preference|alias|fact\",\"subject\":\"...\",\"relation\":\"rule|is|alias_of\",\"object\":\"...\",\"text\":\"...\",\"domain\":\"workflow|app|language|media|comms|general\",\"salience\":0.85}}]}}"
        )
    }

    /// Parse LLM JSON output into validated [`MemoryOp`] entries.
    pub fn parse_ops_json(raw: &str) -> Vec<MemoryOp> {
        let (Some(s), Some(e)) = (raw.find('{'), raw.rfind('}')) else {
            return Vec::new();
        };
        if e <= s {
            return Vec::new();
        }
        let Ok(v) = serde_json::from_str::<Value>(&raw[s..=e]) else {
            return Vec::new();
        };
        let Some(arr) = v.get("ops").and_then(Value::as_array) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for item in arr.iter().take(4) {
            if let Ok(op) = serde_json::from_value::<MemoryOp>(item.clone()) {
                out.push(op);
            }
        }
        out
    }

    /// Pure-Rust hybrid BM25-lite + recency + salience retrieval across active graph AND archive.
    pub fn recall_hybrid(
        &self,
        query: &str,
        archive: &[ArchiveEntry],
        limit: usize,
    ) -> Vec<RecallHit> {
        let q_toks = tokenize(query);
        let now = Utc::now();
        let mut hits = Vec::new();

        for n in &self.data.nodes {
            if !n.is_active() {
                continue;
            }
            let doc = format!("{} {} {} {}", n.subject, n.object, n.text, n.domain);
            let bm = bm25_lite(&q_toks, &doc);
            let proc_bonus = if n.kind == MemoryKind::Procedure { 0.35 } else { 0.0 };
            let rec = recency_boost(&n.valid_from, now);
            let score = bm * 1.8 + n.salience * 0.45 + rec * 0.25 + proc_bonus;
            if bm > 0.0 || n.kind == MemoryKind::Procedure {
                hits.push(RecallHit {
                    score,
                    source: "graph",
                    text: format!("[{}] {}", n.kind.tag(), n.text),
                    ts: n.valid_from.clone(),
                });
            }
        }

        if !q_toks.is_empty() {
            for e in archive.iter().rev().take(80) {
                if !e.ok && e.error_kind.as_deref() == Some("cancelled") {
                    continue;
                }
                let doc = format!("{} {} {}", e.user, e.app.as_deref().unwrap_or(""), e.chat_reply);
                let bm = bm25_lite(&q_toks, &doc);
                if bm >= 0.45 {
                    let rec = recency_boost(&e.ts, now);
                    let score = bm * 1.5 + rec * 0.4;
                    hits.push(RecallHit {
                        score,
                        source: "archive",
                        text: format!(
                            "Past ({}): '{}' -> {}",
                            if e.ok { "ok" } else { "failed" },
                            e.user.chars().take(70).collect::<String>(),
                            e.chat_reply.chars().take(90).collect::<String>()
                        ),
                        ts: e.ts.clone(),
                    });
                }
            }
        }

        hits.sort_by(|a, b| b.score.partial_cmp(&a.score).unwrap_or(std::cmp::Ordering::Equal));
        let mut seen = BTreeSet::new();
        hits.into_iter()
            .filter(|h| seen.insert(norm_key(&h.text)))
            .take(limit)
            .collect()
    }

    /// Build Letta/MemGPT-style tiered context strictly bounded to `MAX_CONTEXT_CHARS`.
    pub fn build_tiered_context(
        &self,
        query: &str,
        working_block: &str,
        archive: &[ArchiveEntry],
    ) -> String {
        let mut sections: Vec<String> = Vec::new();

        // Tier 1: Core pinned procedures, preferences & aliases.
        let mut core_lines: Vec<String> = self
            .data
            .nodes
            .iter()
            .filter(|n| {
                n.is_active()
                    && matches!(
                        n.kind,
                        MemoryKind::Procedure | MemoryKind::Preference | MemoryKind::Alias
                    )
            })
            .rev()
            .take(MAX_INJECTED_PROCEDURES)
            .map(|n| format!("- [{}] {}", n.kind.tag(), n.text))
            .collect();
        core_lines.reverse();
        if !core_lines.is_empty() {
            sections.push(format!("CORE RULES & PREFERENCES:\n{}", core_lines.join("\n")));
        }

        // Tier 2: Working session state (from MemoryStore).
        if !working_block.trim().is_empty() {
            sections.push(working_block.trim().to_string());
        }

        // Tier 3: Relevant Recall from graph facts + cross-session chat_archive.jsonl.
        let recall = self.recall_hybrid(query, archive, MAX_INJECTED_RECALL + 2);
        let recall_lines: Vec<String> = recall
            .into_iter()
            .filter(|h| h.source == "archive" || h.text.starts_with("[FACT]"))
            .take(MAX_INJECTED_RECALL)
            .map(|h| format!("- {}", h.text))
            .collect();
        if !recall_lines.is_empty() {
            sections.push(format!("RELEVANT RECALL:\n{}", recall_lines.join("\n")));
        }

        let joined = sections.join("\n\n");
        joined.chars().take(MAX_CONTEXT_CHARS).collect()
    }

    pub fn snapshot_active(&self) -> Vec<MemoryNode> {
        self.data
            .nodes
            .iter()
            .filter(|n| n.is_active())
            .cloned()
            .collect()
    }

    pub fn delete_node(&mut self, id: &str) -> bool {
        let now = Utc::now().to_rfc3339();
        let mut hit = false;
        for n in &mut self.data.nodes {
            if n.is_active() && n.id == id {
                n.invalid_at = Some(now.clone());
                hit = true;
            }
        }
        if hit {
            self.persist();
        }
        hit
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn captures_real_user_alt_space_rule_and_pins_in_tiered_context() {
        let tmp = std::env::temp_dir().join(format!("paradox-graph-{}.json", short_id()));
        let mut orch = MemoryOrchestrator::load(tmp.clone(), &[], &BTreeMap::new());

        let msg = "You must remember that when you press alt space and searching for a specific application, after searching, you need to press enter, not to click...";
        let reply = orch.capture_explicit_memory(msg).expect("should capture rule");
        assert!(reply.contains("saved that rule"));

        let ctx = orch.build_tiered_context("open davinci resolve via alt space", "", &[]);
        assert!(ctx.contains("CORE RULES & PREFERENCES"), "got: {ctx}");
        assert!(ctx.contains("[RULE]"), "got: {ctx}");
        assert!(ctx.contains("press enter"), "got: {ctx}");

        let reloaded = MemoryOrchestrator::load(tmp.clone(), &[], &BTreeMap::new());
        assert_eq!(reloaded.snapshot_active().len(), 1);
        let _ = fs::remove_file(&tmp);
    }

    #[test]
    fn bitemporal_superseding_and_hybrid_archive_recall_work() {
        let tmp = std::env::temp_dir().join(format!("paradox-graph-bt-{}.json", short_id()));
        let mut orch = MemoryOrchestrator::load(tmp.clone(), &[], &BTreeMap::new());

        assert!(orch.capture_explicit_memory("remember that music app is Spotify").is_some());
        assert!(orch.capture_explicit_memory("remember that music app is Apple Music").is_some());
        let active = orch.snapshot_active();
        assert_eq!(active.len(), 1);
        assert_eq!(active[0].object, "Apple Music");

        assert!(orch.capture_explicit_memory("remember that resolve means DaVinci Resolve").is_some());
        assert_eq!(orch.resolve_alias("resolve"), Some("DaVinci Resolve"));

        let archive = vec![ArchiveEntry {
            ts: Utc::now().to_rfc3339(),
            user: "open Earth Presentation.pptx in PowerPoint".into(),
            chat_reply: "Opened Earth Presentation in PowerPoint.".into(),
            route: "OpenApp".into(),
            domain: "app".into(),
            app: Some("PowerPoint".into()),
            ok: true,
            language: crate::agent::conversational::ReplyLang::En,
            error_kind: None,
        }];
        let hits = orch.recall_hybrid("earth presentation", &archive, 3);
        assert!(hits.iter().any(|h| h.source == "archive" && h.text.contains("Earth Presentation")));
        let _ = fs::remove_file(&tmp);
    }
}
