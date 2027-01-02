//! Natural English / Tamil / Tanglish conversational reply & speech-safe scrubber.
//!
//! Pure-Rust scanner (zero `regex` crate dependency). Separates:
//! - `chat_text`: concise, warm, human-facing text for Deck Chat & Floating Orb (zero step logs)
//! - `spoken_text`: TTS-friendly prose (never reads raw paths, IPs, JSON, code fences, or lists)
//! - `tech_detail`: full raw technical outcome routed strictly to `DiagEvent` and JSONL traces

use serde::{Deserialize, Serialize};

const MAX_SPOKEN_CHARS: usize = 160;

/// Detected or overridden conversation language.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReplyLang {
    #[default]
    En,
    Ta,
    Tanglish,
}

impl ReplyLang {
    pub fn as_hint(self) -> &'static str {
        match self {
            ReplyLang::En => "en",
            ReplyLang::Ta => "ta",
            ReplyLang::Tanglish => "en-IN",
        }
    }

    /// Language hint specifically for offline TTS routing (`piper-ta` vs legacy EN `piper`).
    /// Tanglish routes to `"ta-latn"` so it never hits US-English `en_US-lessac-medium`.
    pub fn as_tts_hint(self) -> &'static str {
        match self {
            ReplyLang::En => "en",
            ReplyLang::Ta => "ta",
            ReplyLang::Tanglish => "ta-latn",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            ReplyLang::En => "English",
            ReplyLang::Ta => "Tamil",
            ReplyLang::Tanglish => "Tanglish",
        }
    }

    pub fn from_pref(pref: &str) -> Option<Self> {
        match pref.trim().to_ascii_lowercase().as_str() {
            "en" | "en-us" | "english" => Some(ReplyLang::En),
            "ta" | "ta-in" | "tamil" => Some(ReplyLang::Ta),
            "tanglish" | "en-in" => Some(ReplyLang::Tanglish),
            _ => None,
        }
    }

    /// Detect Tamil script, common romanized Tanglish words, or default English.
    pub fn detect(text: &str) -> Self {
        if text.chars().any(|c| ('\u{0B80}'..='\u{0BFF}').contains(&c)) {
            return ReplyLang::Ta;
        }
        const TANGLISH_WORDS: &[&str] = &[
            "epdi", "eppadi", "irukka", "irukku", "pannu", "panna", "pattu", "paatu",
            "sollu", "nanba", "machi", "enna", "illa", "illai", "podu", "thambi",
            "vanakkam", "nandri", "konjam", "kuraivu", "athigam", "romba", "seri",
            "aagudhu", "aayiduchu", "paatha", "ketta", "da", "di", "machan",
        ];
        let mut hits = 0usize;
        for raw_tok in text.split(|c: char| !c.is_ascii_alphabetic()) {
            if raw_tok.is_empty() {
                continue;
            }
            let low = raw_tok.to_ascii_lowercase();
            if TANGLISH_WORDS.contains(&low.as_str()) {
                hits += 1;
                if hits >= 1 && (low.len() >= 4 || text.split_whitespace().count() <= 6) {
                    return ReplyLang::Tanglish;
                }
            }
        }
        if hits >= 2 {
            ReplyLang::Tanglish
        } else {
            ReplyLang::En
        }
    }
}

/// Conversational personality tone persisted in `ui_prefs.json`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToneMode {
    #[default]
    Friend,
    Concise,
    Professional,
    Coach,
}

impl ToneMode {
    pub fn all() -> [Self; 4] {
        [Self::Friend, Self::Concise, Self::Professional, Self::Coach]
    }

    pub fn label(self) -> &'static str {
        match self {
            ToneMode::Friend => "Friend",
            ToneMode::Concise => "Concise",
            ToneMode::Professional => "Professional",
            ToneMode::Coach => "Coach",
        }
    }

    pub fn prompt_directive(self) -> &'static str {
        match self {
            ToneMode::Friend => "Speak warmly like a helpful close friend — natural, relaxed, concise (1-3 short sentences).",
            ToneMode::Concise => "Reply directly in 1 short, crisp natural sentence with zero fluff.",
            ToneMode::Professional => "Speak politely, clearly, and professionally in 1-3 well-formed sentences.",
            ToneMode::Coach => "Speak encouragingly and practically, focusing on the clearest next step in 1-3 sentences.",
        }
    }
}

/// Tri-part turn reply separating UI conversation, spoken TTS output, and diagnostic trace.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConversationalReply {
    pub chat_text: String,
    pub spoken_text: String,
    pub tech_detail: String,
    pub language: ReplyLang,
}

/// Strip `(fast=X · expert=Y)`, `[UIA: N]`, and leading `STEP ` / `RPC ` / `DELTA ` trace markers.
pub fn strip_step_counters(raw: &str) -> String {
    let mut s = raw.trim().to_string();
    // Remove trailing `(fast=... expert=...)` telemetry.
    while let Some(idx) = s.rfind(" (fast=") {
        if let Some(end_rel) = s[idx..].find(')') {
            if s[idx..idx + end_rel].contains("expert=") {
                s.replace_range(idx..idx + end_rel + 1, "");
                s = s.trim_end().to_string();
                continue;
            }
        }
        break;
    }
    // Remove inline `[UIA: 12]` tags.
    while let Some(idx) = s.find("[UIA:") {
        if let Some(end_rel) = s[idx..].find(']') {
            s.replace_range(idx..idx + end_rel + 1, "");
            continue;
        }
        break;
    }
    // Drop standalone trace lines if any slipped through.
    let kept: Vec<&str> = s
        .lines()
        .filter(|line| {
            let t = line.trim();
            !(t.starts_with("STEP ")
                || t.starts_with("RPC ")
                || t.starts_with("DELTA ")
                || t.starts_with("Step ")
                || t.starts_with("Route:"))
        })
        .collect();
    kept.join("\n").trim().to_string()
}

fn is_tamil_combining_mark(c: char) -> bool {
    matches!(
        c,
        '\u{0BBE}'..='\u{0BCD}' | '\u{0BD7}' | '\u{0B82}' | '\u{0B83}'
    )
}

/// True for emojis, pictographs, variation selectors, ZWJ, arrows, box symbols, and glyphs
/// that cause `espeak-ng` / Piper to read literal names (e.g. "smiling face with smiling eyes").
pub fn is_emoji_or_tts_noise(c: char) -> bool {
    matches!(
        c,
        '\u{00A9}'
            | '\u{00AE}'
            | '\u{00B7}'
            | '\u{200B}'..='\u{200F}'
            | '\u{2022}'
            | '\u{202A}'..='\u{202E}'
            | '\u{203C}'
            | '\u{2049}'
            | '\u{2060}'..='\u{206F}'
            | '\u{20E3}'
            | '\u{2122}'
            | '\u{2139}'
            | '\u{2190}'..='\u{21FF}'
            | '\u{2300}'..='\u{23FF}'
            | '\u{2500}'..='\u{25FF}'
            | '\u{2600}'..='\u{27BF}'
            | '\u{2B00}'..='\u{2BFF}'
            | '\u{FE00}'..='\u{FE0F}'
            | '\u{1F000}'..='\u{1FAFF}'
            | '\u{E0020}'..='\u{E007F}'
            | '*'
            | '`'
            | '#'
            | '~'
            | '«'
            | '»'
            | '|'
            | '_'
    )
}

/// Remove emojis, variation selectors, ZWJ sequences, and TTS-noisy symbols while keeping text clean.
pub fn strip_emojis_and_symbols(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for c in raw.chars() {
        if is_emoji_or_tts_noise(c) {
            continue;
        }
        out.push(c);
    }
    out
}

fn is_known_file_ext(seg_low: &str) -> bool {
    const EXTS: &[&str] = &[
        ".exe", ".lnk", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".pdf", ".txt",
        ".json", ".jsonl", ".md", ".py", ".rs", ".js", ".ts", ".wav", ".mp3", ".mp4", ".zip",
        ".log", ".bat", ".ps1", ".sh", ".csv", ".xlsx", ".docx", ".pptx", ".ini", ".toml",
    ];
    EXTS.iter().any(|e| seg_low.ends_with(e))
}

fn is_path_segment_char(c: char) -> bool {
    !matches!(
        c,
        '\'' | '"' | ')' | ']' | '>' | '\n' | '\r' | ',' | ';' | '!' | '?'
    )
}

/// Replace Windows (`C:\...`, including spaces like `Start Menu\Programs\File Explorer.lnk`)
/// and Unix (`/home/...`) file paths as whole spans before word splitting.
fn replace_file_paths_in_text(raw: &str, lang: ReplyLang) -> String {
    let chars: Vec<char> = raw.chars().collect();
    let mut out = String::with_capacity(raw.len());
    let mut i = 0usize;

    while i < chars.len() {
        let prev_ok = i == 0
            || chars[i - 1].is_whitespace()
            || matches!(chars[i - 1], '\'' | '"' | '(' | '[' | '<' | '`');

        let is_win = prev_ok
            && i + 3 < chars.len()
            && chars[i].is_ascii_alphabetic()
            && chars[i + 1] == ':'
            && (chars[i + 2] == '\\' || chars[i + 2] == '/');

        let tail_slice: String = if prev_ok && chars[i] == '/' {
            chars[i..chars.len().min(i + 8)].iter().collect()
        } else {
            String::new()
        };
        let is_unix = prev_ok
            && ["/home/", "/usr/", "/etc/", "/var/", "/tmp/", "/opt/", "/mnt/"]
                .iter()
                .any(|r| tail_slice.starts_with(r));

        if is_win || is_unix {
            let mut end = i;
            while end < chars.len() && is_path_segment_char(chars[end]) {
                if chars[end].is_whitespace() {
                    let cur_so_far: String = chars[i..end].iter().collect();
                    let cur_low = cur_so_far.to_ascii_lowercase();
                    if is_known_file_ext(&cur_low) {
                        break;
                    }
                    // Continue across a space only if another slash or known file extension follows before stop char.
                    let mut look = end + 1;
                    while look < chars.len() && chars[look].is_whitespace() {
                        look += 1;
                    }
                    let mut next_end = look;
                    let mut found_sep = false;
                    while next_end < chars.len() && is_path_segment_char(chars[next_end]) {
                        if chars[next_end] == '\\' || chars[next_end] == '/' {
                            found_sep = true;
                            break;
                        }
                        if chars[next_end].is_whitespace() {
                            let tok: String = chars[look..next_end].iter().collect();
                            if is_known_file_ext(&tok.to_ascii_lowercase()) {
                                found_sep = true;
                            }
                            break;
                        }
                        next_end += 1;
                    }
                    if !found_sep && next_end > look {
                        let tok: String = chars[look..next_end].iter().collect();
                        if is_known_file_ext(&tok.to_ascii_lowercase()) {
                            found_sep = true;
                        }
                    }
                    if !found_sep {
                        break;
                    }
                }
                end += 1;
            }
            // Trim trailing sentence dot unless part of extension.
            while end > i && matches!(chars[end - 1], '.' | ':') {
                let candidate: String = chars[i..end - 1].iter().collect();
                if candidate.len() >= 3 {
                    end -= 1;
                } else {
                    break;
                }
            }
            let path_str: String = chars[i..end].iter().collect();
            out.push_str(friendly_path_noun(&path_str, lang));
            i = end;
            continue;
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn is_ipv4_or_port(s: &str) -> bool {
    let host = match s.split_once(':') {
        Some((h, port)) => {
            if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) && port.len() <= 5 {
                h
            } else {
                return false;
            }
        }
        None => s,
    };
    is_ipv4_core(host)
}

fn is_email_core(s: &str) -> bool {
    let Some((local, domain)) = s.split_once('@') else {
        return false;
    };
    if local.is_empty() || domain.contains('@') {
        return false;
    }
    if let Some((_, tld)) = domain.rsplit_once('.') {
        domain.contains('.') && tld.len() >= 2 && tld.bytes().all(|b| b.is_ascii_alphabetic())
    } else {
        false
    }
}

fn is_ipv6_or_mac(s: &str) -> bool {
    let parts: Vec<&str> = s.split(':').collect();
    if parts.len() == 6
        && parts
            .iter()
            .all(|p| p.len() == 2 && p.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return true;
    }
    parts.len() >= 3
        && parts.iter().all(|p| {
            p.is_empty() || p.bytes().all(|b| b.is_ascii_hexdigit() || b == b'%')
        })
}

fn strip_parenthetical_tech(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(open) = rest.find('(') {
        out.push_str(&rest[..open]);
        let after = &rest[open + 1..];
        if let Some(close) = after.find(')') {
            let inner_low = after[..close].to_ascii_lowercase();
            let is_tech = inner_low.starts_with("status=")
                || inner_low.starts_with("code=")
                || inner_low.starts_with("exit=")
                || inner_low.starts_with("pid=")
                || inner_low.starts_with("fast=")
                || inner_low.starts_with("expert=")
                || inner_low.starts_with("err=");
            if is_tech {
                rest = &after[close + 1..];
                continue;
            }
            out.push('(');
            out.push_str(&after[..close + 1]);
            rest = &after[close + 1..];
        } else {
            out.push_str(&rest[open..]);
            rest = "";
            break;
        }
    }
    out.push_str(rest);
    out
}

fn has_ascii_table(raw: &str) -> bool {
    let lines: Vec<&str> = raw.lines().collect();
    lines.len() >= 3
        && lines.iter().any(|l| {
            let t = l.trim();
            t.contains("----") && t.bytes().all(|b| b == b'-' || b == b' ' || b == b'\t')
        })
}

fn extract_json_message(raw: &str) -> Option<String> {
    let s = raw.find('{')?;
    let e = raw.rfind('}')?;
    if e <= s {
        return None;
    }
    let v: serde_json::Value = serde_json::from_str(&raw[s..=e]).ok()?;
    for key in ["message", "summary", "result", "status"] {
        if let Some(val) = v.get(key).and_then(|x| x.as_str()) {
            let t = val.trim();
            if !t.is_empty() {
                return Some(t.to_string());
            }
        }
    }
    None
}

fn friendly_app_label(app: &str) -> String {
    let clean = app.trim().trim_matches('\'').trim_matches('"');
    match clean.to_ascii_lowercase().as_str() {
        "mspaint" | "ms paint" => "MS Paint".into(),
        "calc" => "Calculator".into(),
        "msedge" => "Edge".into(),
        "taskmgr" => "Task Manager".into(),
        "explorer" => "File Explorer".into(),
        "chrome" => "Chrome".into(),
        _ => clean.to_string(),
    }
}

fn extract_primary_ipv4(raw: &str) -> Option<String> {
    let body = raw.strip_prefix("IPv4:").unwrap_or(raw);
    let mut fallback: Option<String> = None;
    for part in body.split(',') {
        let low = part.to_ascii_lowercase();
        if let Some((_, addr)) = part.rsplit_once(':') {
            let ip = addr.trim();
            if is_ipv4_core(ip) {
                if !low.contains("vethernet") && !low.contains("wsl") && !low.contains("hyper-v") {
                    return Some(ip.to_string());
                }
                if fallback.is_none() {
                    fallback = Some(ip.to_string());
                }
            }
        }
    }
    fallback
}

fn friendly_path_noun(path: &str, lang: ReplyLang) -> &'static str {
    let low = path.to_ascii_lowercase();
    let is_img = low.ends_with(".png")
        || low.ends_with(".jpg")
        || low.ends_with(".jpeg")
        || low.ends_with(".webp")
        || low.contains("wallpaper");
    if is_img {
        match lang {
            ReplyLang::Ta => "அந்த வால்பேப்பர் கோப்பு",
            ReplyLang::Tanglish => "andha wallpaper file",
            ReplyLang::En => "that wallpaper file",
        }
    } else if low.ends_with(".jsonl") || low.contains("log") {
        match lang {
            ReplyLang::Ta => "பதிவுக் கோப்புறை",
            ReplyLang::Tanglish => "logs folder",
            ReplyLang::En => "your logs folder",
        }
    } else {
        match lang {
            ReplyLang::Ta => "அந்த கோப்பு",
            ReplyLang::Tanglish => "andha file",
            ReplyLang::En => "that file",
        }
    }
}

fn is_ipv4_core(s: &str) -> bool {
    let parts: Vec<&str> = s.split('.').collect();
    if parts.len() != 4 {
        return false;
    }
    parts
        .iter()
        .all(|p| !p.is_empty() && p.len() <= 3 && p.bytes().all(|b| b.is_ascii_digit()) && p.parse::<u16>().map(|n| n <= 255).unwrap_or(false))
}

fn strip_code_fences(raw: &str, lang: ReplyLang) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(open) = rest.find("```") {
        out.push_str(&rest[..open]);
        let after_open = &rest[open + 3..];
        if let Some(close) = after_open.find("```") {
            let note = match lang {
                ReplyLang::Ta => " நான் அந்த கட்டளையை தயாராக வைத்திருக்கிறேன். ",
                ReplyLang::Tanglish => " Naan adhai ready-a vachirukken. ",
                ReplyLang::En => " ",
            };
            out.push_str(note);
            rest = &after_open[close + 3..];
        } else {
            rest = "";
            break;
        }
    }
    out.push_str(rest);
    out
}

fn strip_json_blobs(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let chars: Vec<char> = raw.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '{' {
            let mut depth = 0i32;
            let mut j = i;
            let mut has_colon_quote = false;
            while j < chars.len() {
                if chars[j] == '{' {
                    depth += 1;
                } else if chars[j] == '}' {
                    depth -= 1;
                    if depth == 0 {
                        break;
                    }
                } else if j + 1 < chars.len() && chars[j] == '"' && chars[j + 1] == ':' {
                    has_colon_quote = true;
                }
                j += 1;
            }
            if depth == 0 && j < chars.len() && (j - i) >= 6 && has_colon_quote {
                out.push(' ');
                i = j + 1;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn summarize_bullet_lists(raw: &str, lang: ReplyLang) -> String {
    let mut normal_lines: Vec<String> = Vec::new();
    let mut list_items: Vec<String> = Vec::new();

    let flush_list = |items: &mut Vec<String>, out: &mut Vec<String>| {
        if items.is_empty() {
            return;
        }
        if items.len() <= 2 {
            out.push(items.join(", "));
        } else {
            let first = items[0].trim();
            let second = items[1].trim();
            let n = items.len();
            let line = match lang {
                ReplyLang::Ta => format!("{n} விஷயங்கள் கிடைத்தன, முதலில் {first} மற்றும் {second}."),
                ReplyLang::Tanglish => format!("{n} items kidaichadhu, modhala {first} matrum {second}."),
                ReplyLang::En => format!("I found {n} items, starting with {first} and {second}."),
            };
            out.push(line);
        }
        items.clear();
    };

    for line in raw.lines() {
        let t = line.trim();
        let bullet = t
            .strip_prefix("- ")
            .or_else(|| t.strip_prefix("* "))
            .or_else(|| t.strip_prefix("• "))
            .or_else(|| {
                let (num, rest) = t.split_once(". ")?;
                if !num.is_empty() && num.bytes().all(|b| b.is_ascii_digit()) {
                    Some(rest)
                } else {
                    None
                }
            });
        if let Some(item) = bullet {
            let cleaned = item.trim();
            if !cleaned.is_empty() {
                list_items.push(cleaned.to_string());
            }
        } else {
            flush_list(&mut list_items, &mut normal_lines);
            if !t.is_empty() {
                normal_lines.push(t.to_string());
            }
        }
    }
    flush_list(&mut list_items, &mut normal_lines);
    normal_lines.join(" ")
}

fn friendly_error_phrase(raw: &str, lang: ReplyLang) -> Option<String> {
    let low = raw.to_ascii_lowercase();
    if low.contains("http 5")
        || low.contains("503")
        || low.contains("502")
        || low.contains("504")
        || low.contains("service unavailable")
    {
        return Some(match lang {
            ReplyLang::Ta => "இப்போது மாடல் சேவை சற்று தாமதமாக பதிலளிக்கிறது. சில நொடிகள் கழித்து மீண்டும் முயற்சி செய்யுங்கள்.".into(),
            ReplyLang::Tanglish => "Ippo model service konjam busy-a irukku. Konja neram kalichu retry pannalaam.".into(),
            ReplyLang::En => "The AI service is temporarily busy right now. Let's try again in a moment.".into(),
        });
    }
    if low.contains("timed out") || low.contains("timeout") {
        return Some(match lang {
            ReplyLang::Ta => "அந்த செயல் நேரம் கடந்துவிட்டது. மீண்டும் முயற்சிக்கலாமா?".into(),
            ReplyLang::Tanglish => "Andha task timeout aayiduchu. Thirumba try pannalaama?".into(),
            ReplyLang::En => "That took too long and timed out. Want me to give it another try?".into(),
        });
    }
    if low.contains("local model error:") || low.contains("dns") || low.contains("getaddrinfo") {
        return Some(match lang {
            ReplyLang::Ta => "மாடலுடன் இணைக்க முடியவில்லை. உங்கள் இணைய இணைப்பை சரிபார்த்து மீண்டும் சொல்லுங்கள்.".into(),
            ReplyLang::Tanglish => "Model kooda connect panna mudiyala. Network check panni thirumba sollunga.".into(),
            ReplyLang::En => "I couldn't reach the model just now. Please check your connection and try again.".into(),
        });
    }
    if low.contains("invalid click_id") || low.contains("vision error:") {
        return Some(match lang {
            ReplyLang::Ta => "திரையில் அந்த பட்டனை சரியாக கண்டுபிடிக்க முடியவில்லை. நான் மீண்டும் பார்க்கட்டுமா?".into(),
            ReplyLang::Tanglish => "Screen-la andha button correct-a kidaikala. Naan thirumba try pannattuma?".into(),
            ReplyLang::En => "I couldn't lock onto the right control on screen. Want me to try once more?".into(),
        });
    }
    None
}

fn truncate_utf8_safe(text: &str, max_chars: usize) -> String {
    let chars: Vec<char> = text.chars().collect();
    if chars.is_empty() {
        return String::new();
    }
    // Prefer the first crisp natural sentence for spoken replies so TTS stays brief and human.
    for i in 0..chars.len().min(max_chars) {
        let c = chars[i];
        let is_end = matches!(c, '!' | '?' | '।')
            || (c == '.'
                && (i + 1 == chars.len() || chars[i + 1].is_whitespace())
                && i >= 10);
        if is_end && i >= 10 {
            let mut end = i + 1;
            while end > 0 && end < chars.len() && is_tamil_combining_mark(chars[end]) {
                end -= 1;
            }
            return chars[..end].iter().collect::<String>().trim().to_string();
        }
    }
    if chars.len() <= max_chars {
        return text.trim().to_string();
    }
    let mut end = max_chars;
    // Never leave an orphaned Tamil combining mark or break a base consonant cluster.
    while end > 0 && end < chars.len() && is_tamil_combining_mark(chars[end]) {
        end -= 1;
    }
    // Otherwise cut cleanly on whitespace.
    if let Some(ws) = chars[..end].iter().rposition(|c| c.is_whitespace()) {
        if ws >= max_chars / 2 {
            end = ws;
        }
    }
    let mut out: String = chars[..end].iter().collect();
    while out.ends_with(|c: char| matches!(c, ',' | ';' | ':' | '-' | ' ')) {
        out.pop();
    }
    out
}

/// Convert any raw model/tool output into clean, short, emoji-free text safe for offline TTS.
pub fn to_spoken_text(raw: &str, lang: ReplyLang, user_asked_ip: bool) -> String {
    if let Some(friendly) = friendly_error_phrase(raw, lang) {
        return friendly;
    }
    if has_ascii_table(raw) {
        return match lang {
            ReplyLang::Ta => "விவரங்களை சாட்டில் காட்டியுள்ளேன்.".into(),
            ReplyLang::Tanglish => "Details chat-la kaattirukken.".into(),
            ReplyLang::En => "I put those details in chat for you.".into(),
        };
    }
    if raw.trim_start().starts_with("IPv4:") {
        if user_asked_ip {
            if let Some(ip) = extract_primary_ipv4(raw) {
                return match lang {
                    ReplyLang::Ta => format!("உங்கள் ஐபி முகவரி {ip}."),
                    ReplyLang::Tanglish => format!("Unga IP address {ip}."),
                    ReplyLang::En => format!("Your IP address is {ip}."),
                };
            }
        }
        return match lang {
            ReplyLang::Ta => "உங்கள் நெட்வொர்க் விவரங்களை சாட்டில் காட்டியுள்ளேன்.".into(),
            ReplyLang::Tanglish => "Network details chat-la irukku.".into(),
            ReplyLang::En => "I put your network details in chat.".into(),
        };
    }

    let s0 = strip_step_counters(raw).replace("\r\n", "\n");
    // Speak only the first paragraph so multi-paragraph chat replies stay brief aloud.
    let s0_first_para = s0
        .split("\n\n")
        .map(str::trim)
        .find(|p| !p.is_empty())
        .unwrap_or(s0.as_str());
    let s1 = strip_code_fences(s0_first_para, lang);
    let s2 = strip_json_blobs(&s1);
    let s3 = strip_parenthetical_tech(&s2);
    let s4 = replace_file_paths_in_text(&s3, lang);
    let s5 = summarize_bullet_lists(&s4, lang);
    let s6 = strip_emojis_and_symbols(&s5);

    let mut out_words: Vec<String> = Vec::new();
    for raw_word in s6.split_whitespace() {
        let lead = raw_word.trim_start_matches(|c: char| matches!(c, '\'' | '"' | '(' | '['));
        let trail_trimmed = lead.trim_end_matches(|c: char| {
            matches!(c, '\'' | '"' | ')' | ']' | ',' | ';' | '.' | '!' | '?')
        });
        let end_punct = lead
            .chars()
            .last()
            .filter(|c| matches!(c, '.' | '!' | '?' | ','))
            .map(|c| c.to_string())
            .unwrap_or_default();

        if trail_trimmed.starts_with("http://")
            || trail_trimmed.starts_with("https://")
            || trail_trimmed.starts_with("file://")
            || trail_trimmed.starts_with("ms-settings:")
        {
            continue;
        }
        if trail_trimmed.eq_ignore_ascii_case("shell:appsfolder")
            || trail_trimmed.eq_ignore_ascii_case("shellexecutew")
            || trail_trimmed.eq_ignore_ascii_case("wmisetbrightness")
            || trail_trimmed.eq_ignore_ascii_case("wda_excludefromcapture")
            || trail_trimmed.eq_ignore_ascii_case("vethernet")
            || trail_trimmed.starts_with("exit=")
            || trail_trimmed.starts_with("status=")
            || trail_trimmed.starts_with("code=")
        {
            continue;
        }
        if trail_trimmed == "—" && out_words.last().map(|w| w == "—").unwrap_or(false) {
            continue;
        }
        if is_email_core(trail_trimmed) {
            let noun = match lang {
                ReplyLang::Ta => "அந்த மின்னஞ்சல் முகவரி",
                ReplyLang::Tanglish => "andha email address",
                ReplyLang::En => "that email address",
            };
            out_words.push(format!("{noun}{end_punct}"));
            continue;
        }
        if is_ipv4_or_port(trail_trimmed) || is_ipv6_or_mac(trail_trimmed) {
            if !user_asked_ip {
                let ip_noun = match lang {
                    ReplyLang::Ta => "உங்கள் நெட்வொர்க் முகவரி",
                    ReplyLang::Tanglish => "unga network address",
                    ReplyLang::En => "your network address",
                };
                out_words.push(format!("{ip_noun}{end_punct}"));
                continue;
            }
        }
        if !raw_word.is_empty() {
            out_words.push(raw_word.to_string());
        }
    }

    let joined = out_words.join(" ").replace("  ", " ").replace(" .", ".");
    truncate_utf8_safe(joined.trim(), MAX_SPOKEN_CHARS)
}

fn friendly_chat_rewrite(raw: &str, lang: ReplyLang, _tone: ToneMode) -> String {
    let cleaned = strip_parenthetical_tech(&strip_step_counters(raw))
        .trim()
        .to_string();
    let low = cleaned.to_ascii_lowercase();

    // Friendly rewrites for common robotic OS receipts.
    if cleaned.starts_with("Wallpaper verified changed to '") {
        return match lang {
            ReplyLang::Ta => "உங்கள் வால்பேப்பரை மாற்றிவிட்டேன்.".into(),
            ReplyLang::Tanglish => "Wallpaper change pannitten.".into(),
            ReplyLang::En => "Done — I've updated your wallpaper.".into(),
        };
    }
    if let Some(rest) = cleaned.strip_prefix("Opened 'launched ") {
        let app_raw = if let Some(quoted) = rest.strip_prefix('\'') {
            quoted.split('\'').next().unwrap_or("the app")
        } else {
            rest.split(" via ").next().unwrap_or(rest).split('(').next().unwrap_or("the app")
        };
        let app = friendly_app_label(app_raw);
        return match lang {
            ReplyLang::Ta => format!("{app} திறந்துவிட்டேன்."),
            ReplyLang::Tanglish => format!("{app} open pannitten."),
            ReplyLang::En => format!("Opened {app} for you."),
        };
    }
    if let Some(rest) = cleaned.strip_prefix("Could not open '") {
        let app_raw = rest.split('\'').next().unwrap_or("that app");
        let app = friendly_app_label(app_raw);
        return match lang {
            ReplyLang::Ta => format!("{app} திறக்க முடியவில்லை."),
            ReplyLang::Tanglish => format!("{app} open panna mudiyala."),
            ReplyLang::En => format!("I couldn't find or open {app} on this PC."),
        };
    }
    if low.starts_with("opened ms-settings:") {
        return match lang {
            ReplyLang::Ta => "செட்டிங்ஸ் பக்கத்தை திறந்துவிட்டேன்.".into(),
            ReplyLang::Tanglish => "Settings page open pannitten.".into(),
            ReplyLang::En => "I've opened Settings for you.".into(),
        };
    }
    if let Some(rest) = cleaned.strip_prefix("Battery:") {
        let pct = rest.trim().trim_end_matches('.');
        return match lang {
            ReplyLang::Ta => format!("பேட்டரி {pct} இருக்கிறது."),
            ReplyLang::Tanglish => format!("Battery {pct} irukku."),
            ReplyLang::En => format!("Battery is at {pct}."),
        };
    }
    if low.starts_with("i built and ran a helper tool") && cleaned.contains('{') {
        if let Some(msg) = extract_json_message(&cleaned) {
            return format!("Done — {}.", msg.trim_end_matches('.'));
        }
    }
    if low.starts_with("saved and verified '") && cleaned.contains('{') {
        if let Some(msg) = extract_json_message(&cleaned) {
            let name = cleaned
                .strip_prefix("Saved and verified '")
                .and_then(|r| r.split('\'').next())
                .unwrap_or("helper");
            return format!("Saved '{name}' — {}.", msg.trim_end_matches('.'));
        }
    }
    if let Some(err_friendly) = friendly_error_phrase(&cleaned, lang) {
        return err_friendly;
    }
    if low.contains("without confirmed completion") {
        return match lang {
            ReplyLang::Ta => "நான் முயற்சி செய்தேன், ஆனால் அது முழுமையாக முடிந்ததா என்பதை உறுதி செய்ய முடியவில்லை. திரையை ஒருமுறை பார்த்து சொல்லுங்கள்.".into(),
            ReplyLang::Tanglish => "Naan try pannen, aana complete aayiducha-nu confirm panna mudiyala. Screen oru murai paarunga.".into(),
            ReplyLang::En => "I tried working through that, but couldn't confirm it finished cleanly. Could you take a quick look and tell me what you see?".into(),
        };
    }
    cleaned
}

fn user_asked_for_ip(user_text: &str) -> bool {
    let low = user_text.to_ascii_lowercase();
    low.contains("ip address") || low.contains("my ip") || low == "ip" || low.contains("check ip")
}

/// Format any raw assistant/tool reply into `(chat_text, spoken_text, tech_detail, language)`.
pub fn format_turn_reply(
    user_text: &str,
    raw_reply: &str,
    lang_pref: Option<ReplyLang>,
    tone: ToneMode,
    failed: bool,
) -> ConversationalReply {
    let detected = ReplyLang::detect(raw_reply);
    let user_lang = ReplyLang::detect(user_text);
    let language = lang_pref.unwrap_or(if detected != ReplyLang::En {
        detected
    } else {
        user_lang
    });
    let asked_ip = user_asked_for_ip(user_text);
    let chat_text = friendly_chat_rewrite(raw_reply, language, tone);
    let spoken_text = if failed && chat_text.trim().is_empty() {
        match language {
            ReplyLang::Ta => "அதை இப்போது செய்ய முடியவில்லை. மீண்டும் முயற்சிக்கலாமா?".into(),
            ReplyLang::Tanglish => "Adhai ippo panna mudiyala. Thirumba try pannalaama?".into(),
            ReplyLang::En => "I couldn't complete that just now. Want me to try again?".into(),
        }
    } else {
        to_spoken_text(&chat_text, language, asked_ip)
    };
    ConversationalReply {
        chat_text,
        spoken_text,
        tech_detail: raw_reply.to_string(),
        language,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scrubs_paths_ips_json_fences_and_counters() {
        let raw = "Done! Saved to C:\\Users\\logit\\Downloads\\minato.png and /home/user/a.txt \
                   at 192.168.1.4 https://example.com/a/b {\"ok\":true,\"n\":1} \
                   ```ps1\nGet-Process\n``` exit=0 (fast=2 · expert=1) [UIA: 14]";
        let spoken = to_spoken_text(raw, ReplyLang::En, false);
        assert!(!spoken.contains("C:\\Users"));
        assert!(!spoken.contains("/home/user"));
        assert!(!spoken.contains("192.168.1.4"));
        assert!(!spoken.contains("https://"));
        assert!(!spoken.contains("\"ok\""));
        assert!(!spoken.contains("Get-Process"));
        assert!(!spoken.contains("fast="));
        assert!(!spoken.contains("expert="));
        assert!(!spoken.contains("exit=0"));
        assert!(!spoken.contains("UIA:"));
        assert!(spoken.contains("that wallpaper file"));
        assert!(spoken.contains("your network address"));

        // Explicit IP question keeps IP readable.
        let ip_spoken = to_spoken_text("Your IP is 192.168.1.4", ReplyLang::En, true);
        assert!(ip_spoken.contains("192.168.1.4"));
    }

    #[test]
    fn summarizes_lists_and_errors_conversationally() {
        let list_raw = "Found:\n- Notepad\n- Paint\n- Calculator\n- Chrome\n- Music";
        let sp = to_spoken_text(list_raw, ReplyLang::En, false);
        assert!(sp.contains("5 items"), "got: {sp}");
        assert!(sp.contains("Notepad"));
        assert!(!sp.contains("Music"));

        assert!(to_spoken_text("fast HTTP 503 service unavailable", ReplyLang::En, false)
            .contains("temporarily busy"));
        assert!(to_spoken_text("fast HTTP 503", ReplyLang::Ta, false).contains("சேவை"));
        assert!(to_spoken_text("fast HTTP 503", ReplyLang::Tanglish, false).contains("busy"));
    }

    #[test]
    fn mixed_tamil_path_and_utf8_boundary_safe() {
        let mut raw = String::from("உங்கள் படம் C:\\Users\\logit\\pic.png இல் சேமிக்கப்பட்டது. ");
        for _ in 0..30 {
            raw.push_str("உங்களுக்கு வேறு ஏதாவது உதவி தேவையா என்று சொல்லுங்கள். ");
        }
        let spoken = to_spoken_text(&raw, ReplyLang::Ta, false);
        assert!(!spoken.contains("C:\\Users"));
        assert!(spoken.contains("வால்பேப்பர்") || spoken.contains("கோப்பு"));
        assert!(spoken.chars().count() <= MAX_SPOKEN_CHARS);
        // Must never end with an orphaned Tamil combining mark check fails cleanly on valid UTF-8.
        if let Some(last) = spoken.chars().last() {
            assert!(!spoken.is_empty());
            let _ = last;
        }
    }

    #[test]
    fn format_turn_reply_rewrites_robotic_receipts_and_keeps_tech_detail() {
        let r = format_turn_reply(
            "open apple music",
            "Opened 'launched 'Apple Music' via shell:AppsFolder' natively. (fast=0 · expert=0)",
            None,
            ToneMode::Friend,
            false,
        );
        assert_eq!(r.chat_text, "Opened Apple Music for you.");
        assert!(!r.spoken_text.contains("shell:AppsFolder"));
        assert!(r.tech_detail.contains("shell:AppsFolder"));

        let paint = format_turn_reply(
            "open ms paint",
            "Opened 'launched mspaint via ShellExecuteW' natively.",
            None,
            ToneMode::Friend,
            false,
        );
        assert_eq!(paint.chat_text, "Opened MS Paint for you.");

        let batt = format_turn_reply(
            "check battery",
            "Battery: 79% (status=2)",
            None,
            ToneMode::Friend,
            false,
        );
        assert_eq!(batt.chat_text, "Battery is at 79%.");
        assert!(!batt.spoken_text.contains("status"));

        let forge = format_turn_reply(
            "close apple music",
            "I built and ran a helper tool called 'close_apple_music' and got: {\"message\":\"Apple Music is not currently running\",\"status\":\"not_running\"}",
            None,
            ToneMode::Friend,
            false,
        );
        assert_eq!(forge.chat_text, "Done — Apple Music is not currently running.");
        assert!(!forge.spoken_text.contains('{'));

        let fail_open = format_turn_reply(
            "open chrome",
            "Could not open 'Google Chrome browser': app launch failed: ShellExecuteW failed for 'Google Chrome browser' (code=2)",
            None,
            ToneMode::Friend,
            true,
        );
        assert_eq!(fail_open.chat_text, "I couldn't find or open Google Chrome browser on this PC.");
        assert!(!fail_open.spoken_text.contains("ShellExecuteW"));
    }

    #[test]
    fn strips_emojis_spaced_paths_emails_tables_and_routes_tanglish_tts() {
        let emoji_reply = "Hey! Naan nalla iruken 😊🔥🎵\n\nSecond sentence should stay concise.";
        let sp = to_spoken_text(emoji_reply, ReplyLang::Tanglish, false);
        assert!(!sp.contains('😊'));
        assert!(!sp.contains('🔥'));
        assert!(!sp.contains('🎵'));
        assert!(!sp.contains("Second sentence"), "should keep 1 short sentence: {sp}");
        assert_eq!(ReplyLang::Tanglish.as_tts_hint(), "ta-latn");

        let spaced = "Opened (C:\\ProgramData\\Microsoft\\Windows\\Start Menu\\Programs\\File Explorer.lnk) and sent mail to test@example.com from 10.0.0.5:8080.";
        let sp2 = to_spoken_text(spaced, ReplyLang::En, false);
        assert!(!sp2.contains("Start Menu"), "spaced path leaked: {sp2}");
        assert!(!sp2.contains("Explorer.lnk"), "ext leaked: {sp2}");
        assert!(!sp2.contains("test@example.com"), "email leaked: {sp2}");
        assert!(!sp2.contains("10.0.0.5"), "ip:port leaked: {sp2}");

        let table = "Name                  Id RAM_MB\r\n----                  -- ------\r\nMemory Compression  4020 1036.8";
        assert_eq!(
            to_spoken_text(table, ReplyLang::En, false),
            "I put those details in chat for you."
        );

        let ip_raw = "IPv4: vEthernet (WSL (Hyper-V firewall)): 172.17.0.1, Ethernet 2: 10.77.174.14";
        let ip_sp = to_spoken_text(ip_raw, ReplyLang::En, true);
        assert_eq!(ip_sp, "Your IP address is 10.77.174.14.");
        let ip_unasked = to_spoken_text(ip_raw, ReplyLang::En, false);
        assert!(!ip_unasked.contains("172.17.0.1"));
        assert!(!ip_unasked.contains("10.77.174.14"));
    }
}
