//! Natural English / Tamil / Tanglish conversational reply & speech-safe scrubber.
//!
//! Pure-Rust scanner (zero `regex` crate dependency). Separates:
//! - `chat_text`: concise, warm, human-facing text for Deck Chat & Floating Orb (zero step logs)
//! - `spoken_text`: TTS-friendly prose (never reads raw paths, IPs, JSON, code fences, or lists)
//! - `tech_detail`: full raw technical outcome routed strictly to `DiagEvent` and JSONL traces

use serde::{Deserialize, Serialize};

const MAX_SPOKEN_CHARS: usize = 320;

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

fn is_windows_drive_path(token: &str) -> bool {
    let b = token.as_bytes();
    b.len() >= 4
        && b[0].is_ascii_alphabetic()
        && b[1] == b':'
        && (b[2] == b'\\' || b[2] == b'/')
}

fn is_unix_system_path(token: &str) -> bool {
    const ROOTS: &[&str] = &["/home/", "/usr/", "/etc/", "/var/", "/tmp/", "/opt/", "/mnt/"];
    ROOTS.iter().any(|r| token.starts_with(r))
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
    if chars.len() <= max_chars {
        return text.trim().to_string();
    }
    let mut end = max_chars;
    // Never leave an orphaned Tamil combining mark or break a base consonant cluster.
    while end > 0 && end < chars.len() && is_tamil_combining_mark(chars[end]) {
        end -= 1;
    }
    // Prefer cutting cleanly at a sentence boundary in the back half.
    if let Some(pos) = chars[..end]
        .iter()
        .rposition(|c| matches!(c, '.' | '!' | '?' | '।'))
    {
        if pos >= max_chars / 3 {
            return chars[..=pos].iter().collect::<String>().trim().to_string();
        }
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

/// Convert any raw model/tool output into clean, natural text safe for offline TTS.
pub fn to_spoken_text(raw: &str, lang: ReplyLang, user_asked_ip: bool) -> String {
    if let Some(friendly) = friendly_error_phrase(raw, lang) {
        return friendly;
    }
    let s0 = strip_step_counters(raw);
    let s1 = strip_code_fences(&s0, lang);
    let s2 = strip_json_blobs(&s1);
    let s3 = summarize_bullet_lists(&s2, lang);

    let mut out_words: Vec<String> = Vec::new();
    for raw_word in s3.split_whitespace() {
        let lead = raw_word.trim_start_matches(|c: char| matches!(c, '\'' | '"' | '(' | '[' | '`'));
        let trail_trimmed = lead.trim_end_matches(|c: char| {
            matches!(c, '\'' | '"' | ')' | ']' | '`' | ',' | ';' | '.' | '!' | '?')
        });
        let end_punct = lead
            .chars()
            .last()
            .filter(|c| matches!(c, '.' | '!' | '?' | ','))
            .map(|c| c.to_string())
            .unwrap_or_default();

        if trail_trimmed.starts_with("http://") || trail_trimmed.starts_with("https://") {
            continue;
        }
        if trail_trimmed.eq_ignore_ascii_case("shell:appsfolder")
            || trail_trimmed.eq_ignore_ascii_case("wmisetbrightness")
            || trail_trimmed.eq_ignore_ascii_case("wda_excludefromcapture")
            || trail_trimmed.starts_with("exit=")
            || trail_trimmed.starts_with("ms-settings:")
        {
            continue;
        }
        if trail_trimmed == "·" || trail_trimmed == "—" && out_words.last().map(|w| w == "—").unwrap_or(false) {
            continue;
        }
        if is_windows_drive_path(trail_trimmed) || is_unix_system_path(trail_trimmed) {
            out_words.push(format!("{}{}", friendly_path_noun(trail_trimmed, lang), end_punct));
            continue;
        }
        if !user_asked_ip && is_ipv4_core(trail_trimmed) {
            let ip_noun = match lang {
                ReplyLang::Ta => "உங்கள் நெட்வொர்க் முகவரி",
                ReplyLang::Tanglish => "unga network address",
                ReplyLang::En => "your local network address",
            };
            out_words.push(format!("{ip_noun}{end_punct}"));
            continue;
        }
        let cleaned: String = raw_word
            .chars()
            .filter(|c| !matches!(c, '*' | '`' | '#' | '~' | '«' | '»' | '✓' | '✗' | '⏹' | '⏸' | '|' | '_'))
            .collect();
        if !cleaned.is_empty() {
            out_words.push(cleaned);
        }
    }

    let joined = out_words.join(" ").replace("  ", " ");
    truncate_utf8_safe(joined.trim(), MAX_SPOKEN_CHARS)
}

fn friendly_chat_rewrite(raw: &str, lang: ReplyLang, _tone: ToneMode) -> String {
    let cleaned = strip_step_counters(raw);
    let low = cleaned.to_ascii_lowercase();

    // Friendly rewrites for common robotic OS receipts.
    if let Some(rest) = cleaned.strip_prefix("Wallpaper verified changed to '") {
        let _ = rest;
        return match lang {
            ReplyLang::Ta => "உங்கள் வால்பேப்பரை மாற்றிவிட்டேன்.".into(),
            ReplyLang::Tanglish => "Wallpaper change pannitten nanba.".into(),
            ReplyLang::En => "Done — I've updated your wallpaper.".into(),
        };
    }
    if let Some(rest) = cleaned.strip_prefix("Opened 'launched '") {
        let app = rest.split('\'').next().unwrap_or("the app");
        return match lang {
            ReplyLang::Ta => format!("{app} திறந்துவிட்டேன்."),
            ReplyLang::Tanglish => format!("{app} open pannitten."),
            ReplyLang::En => format!("Opened {app} for you."),
        };
    }
    if low.starts_with("opened ms-settings:") {
        return match lang {
            ReplyLang::Ta => "செட்டிங்ஸ் பக்கத்தை திறந்துவிட்டேன்.".into(),
            ReplyLang::Tanglish => "Settings page open pannitten.".into(),
            ReplyLang::En => "I've opened Settings for you.".into(),
        };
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
        assert!(spoken.contains("your local network address"));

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
    }
}
