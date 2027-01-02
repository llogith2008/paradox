//! Role 1: Deterministic OS / API / Terminal-first host router (<1 ms, zero vision tokens).

use crate::agent::conversational::ReplyLang;
use crate::agent::sys_control::{SnapDir, SystemCommand, VDeskAction};

/// Native system volume adjustment executed directly via OS media keys (0 vision tokens).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VolumeAction {
    Max,
    Mute,
    Unmute,
    Up,
    Down,
    SetPercent(u8),
}

/// Native media transport keys executed directly via OS media keys (0 vision tokens).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MediaAction {
    PlayPause,
    Next,
    Prev,
}

/// Deterministic route chosen before invoking any VLM or chat call.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HostAction {
    SwitchWindow(String),
    MaximizeWindow(Option<String>),
    CloseApp(String),
    DescribeScreen(String),
    PressKey(String),
    KeySequence(Vec<String>),
    TypeText { text: String, press_enter: bool },
    SetLanguage(ReplyLang),
    OpenUrl(String),
    OpenApp(String),
    OpenSettings(String),
    SystemVolume(VolumeAction),
    MediaKey(MediaAction),
    SystemControl(SystemCommand),
    RunTerminal(String),
    ForgeCreate(String),
    AutoForgeAndRun(String),
    ForgeRun { name: String, input_json: String },
    GuiCursor(String),
    Chat,
}

fn is_bare_retry(s: &str) -> bool {
    let low = s
        .trim()
        .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
        .to_ascii_lowercase();
    matches!(
        low.as_str(),
        "try again"
            | "retry"
            | "retry it"
            | "retry that"
            | "do it again"
            | "do that again"
            | "again"
            | "one more time"
            | "fix it"
            | "repeat"
            | "continue"
            | "finish it"
            | "not working"
            | "still not working"
    )
}

fn is_non_goal_followup(s: &str) -> bool {
    let low = s
        .trim()
        .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
        .to_ascii_lowercase();
    if matches!(
        low.as_str(),
        "yes" | "yeah" | "yep" | "no" | "nope" | "ok" | "okay" | "sure" | "cancel" | "stop" | "approve"
    ) {
        return true;
    }
    if low.starts_with("option") || low.starts_with("opt") {
        let rest = low
            .trim_start_matches("option")
            .trim_start_matches("opt")
            .trim();
        if !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit()) {
            return true;
        }
    }
    !low.is_empty() && low.bytes().all(|b| b.is_ascii_digit())
}

/// Resolve a bare `"retry"` / `"try again"` to the last real user goal, skipping `"yes"` and `"option2"`.
pub fn resolve_retry_goal(input: &str, recent_user_msgs: &[String]) -> Option<String> {
    if !is_bare_retry(input) {
        return None;
    }
    let mut picked_option: Option<String> = None;
    for prev in recent_user_msgs.iter().rev() {
        let p = prev.trim();
        if p.is_empty() || is_bare_retry(p) {
            continue;
        }
        if is_non_goal_followup(p) {
            if picked_option.is_none()
                && (p.to_ascii_lowercase().contains("opt") || p.bytes().all(|b| b.is_ascii_digit()))
            {
                picked_option = Some(p.to_string());
            }
            continue;
        }
        return Some(match picked_option {
            Some(opt) => format!("{p} (user selected: {opt})"),
            None => p.to_string(),
        });
    }
    None
}

/// Strip leading conversational filler phrases like `"hey "`, `"please "`, `"can you "`, `"bro "`.
pub fn strip_conversational_prefix(raw: &str) -> &str {
    let mut s = raw.trim();
    const PREFIXES: &[&str] = &[
        "hey paradox",
        "hi paradox",
        "yo paradox",
        "ok paradox",
        "okay paradox",
        "paradox",
        "hey bro",
        "hey buddy",
        "hey man",
        "hey",
        "hi",
        "hello",
        "yo",
        "please",
        "pls",
        "plz",
        "kindly",
        "buddy",
        "bro",
        "man",
        "ok",
        "okay",
        "can you please",
        "could you please",
        "would you please",
        "can you",
        "could you",
        "would you",
        "help me",
        "just",
        "go ahead and",
        "now",
    ];
    loop {
        let low = s.to_ascii_lowercase();
        let mut matched = false;
        for &p in PREFIXES {
            if let Some(after) = low.strip_prefix(p) {
                let next = after.chars().next();
                if matches!(next, Some(' ' | ',' | ':' | ';' | '!')) {
                    let trimmed = s[p.len()..]
                        .trim_start_matches(|c: char| matches!(c, ' ' | ',' | ':' | ';' | '!' | '\t'));
                    if !trimmed.is_empty() {
                        s = trimmed;
                        matched = true;
                        break;
                    }
                }
            }
        }
        if !matched {
            break;
        }
    }
    s
}

fn looks_like_url(tok: &str) -> bool {
    let t = tok.trim();
    if t.starts_with("http://") || t.starts_with("https://") {
        return true;
    }
    if t.contains(' ') {
        return false;
    }
    let host = t.split('/').next().unwrap_or("");
    let tlds = [
        ".com", ".org", ".net", ".io", ".dev", ".ai", ".edu", ".gov", ".in", ".app", ".tech",
    ];
    tlds.iter().any(|ext| host.ends_with(ext)) && host.contains('.')
}

fn extract_percent(low: &str) -> Option<u8> {
    for tok in low.split_whitespace() {
        let clean = tok.trim_matches(|c: char| !c.is_ascii_digit() && c != '%');
        if let Some(num) = clean.strip_suffix('%') {
            if let Ok(v) = num.parse::<u8>() {
                return Some(v.min(100));
            }
        } else if !clean.is_empty() && clean.bytes().all(|b| b.is_ascii_digit()) {
            if let Ok(v) = clean.parse::<u8>() {
                if v <= 100 {
                    return Some(v);
                }
            }
        }
    }
    None
}

fn detect_volume_intent(low: &str) -> Option<VolumeAction> {
    let mentions_vol = low.contains("volume")
        || low.contains("volum")
        || low.contains("vol ")
        || low.ends_with(" vol")
        || low.contains("sound level")
        || (low.contains("seeting") && low.contains("incres"))
        || (low.contains("setting") && low.contains("increas"));
    let has_up = ["increase", "increse", "incres", "raise", "turn up", "boost", "louder", "up", "high", "higher"]
        .iter()
        .any(|k| low.contains(k));
    let has_down = ["decrease", "decrese", "lower", "turn down", "quieter", "down", "softer", "low", "reduce"]
        .iter()
        .any(|k| low.contains(k));
    let has_max = ["full", "max", "maximum", "100", "highest", "all the way"]
        .iter()
        .any(|k| low.contains(k));
    let has_mute = low == "mute"
        || low == "mute audio"
        || low == "mute volume"
        || low == "mute sound"
        || low.contains("mute the");
    let has_unmute = low == "unmute"
        || low == "unmute audio"
        || low == "unmute volume"
        || low == "unmute sound"
        || low.contains("unmute the");

    if has_unmute {
        return Some(VolumeAction::Unmute);
    }
    if has_mute {
        return Some(VolumeAction::Mute);
    }
    if !mentions_vol {
        return None;
    }
    if has_max {
        return Some(VolumeAction::Max);
    }
    if let Some(pct) = extract_percent(low) {
        return Some(VolumeAction::SetPercent(pct));
    }
    if has_up {
        return Some(VolumeAction::Up);
    }
    if has_down {
        return Some(VolumeAction::Down);
    }
    None
}

fn detect_media_key(clean_low: &str) -> Option<MediaAction> {
    match clean_low {
        "pause" | "pause song" | "pause music" | "pause the song" | "pause playback"
        | "resume" | "resume song" | "resume music" | "play pause" | "play/pause" => {
            Some(MediaAction::PlayPause)
        }
        "next" | "next song" | "next track" | "skip" | "skip song" | "skip track" => {
            Some(MediaAction::Next)
        }
        "previous" | "prev" | "previous song" | "prev song" | "previous track" => {
            Some(MediaAction::Prev)
        }
        _ => None,
    }
}

fn detect_settings_uri(low: &str) -> Option<&'static str> {
    let mentions_settings = ["setting", "settings", "seeting", "seetings", "seting", "setings"]
        .iter()
        .any(|k| low.contains(k));
    if !mentions_settings {
        return None;
    }
    if ["sound", "audio", "volume", "volum", "speaker"].iter().any(|k| low.contains(k)) {
        return Some("ms-settings:sound");
    }
    if ["display", "brightness", "screen"].iter().any(|k| low.contains(k)) {
        return Some("ms-settings:display");
    }
    if ["wifi", "wi-fi", "network", "internet"].iter().any(|k| low.contains(k)) {
        return Some("ms-settings:network-wifi");
    }
    if low.contains("bluetooth") {
        return Some("ms-settings:bluetooth");
    }
    if ["battery", "power saver", "power"].iter().any(|k| low.contains(k)) {
        return Some("ms-settings:batterysaver");
    }
    if ["wallpaper", "wallerpaper", "background", "personaliz", "personlaztion", "personalzation"]
        .iter()
        .any(|k| low.contains(k))
    {
        return Some("ms-settings:personalization-background");
    }
    if ["theme", "color", "colour", "dark", "light", "appearance"].iter().any(|k| low.contains(k)) {
        return Some("ms-settings:colors");
    }
    if low.contains("update") {
        return Some("ms-settings:windowsupdate");
    }
    if low.contains("privacy") {
        return Some("ms-settings:privacy");
    }
    if ["installed app", "apps", "uninstall"].iter().any(|k| low.contains(k)) {
        return Some("ms-settings:appsfeatures");
    }
    if low.contains("taskbar") {
        return Some("ms-settings:taskbar");
    }
    if low.contains("storage") {
        return Some("ms-settings:storage");
    }
    Some("ms-settings:")
}

/// Normalize common typed & TinyASR STT misrecognitions of "wallpaper" / "brightness" / "personalization".
pub fn normalize_os_typos(low: &str) -> String {
    low.replace("bright ness", "brightness")
        .replace("wallerpaper", "wallpaper")
        .replace("wall paper", "wallpaper")
        .replace("valve pepper", "wallpaper")
        .replace("well pepper", "wallpaper")
        .replace("wall pepper", "wallpaper")
        .replace("mile purple", "wallpaper")
        .replace("personlaztion", "personalization")
        .replace("personalzation", "personalization")
}

/// True when the user asks to revert/restore the previous wallpaper (including STT variants).
pub fn is_wallpaper_undo_request(raw: &str) -> bool {
    let norm = normalize_os_typos(&raw.to_ascii_lowercase());
    if !norm.contains("wallpaper") && !norm.contains("background") {
        return false;
    }
    [
        "change back",
        "switch back",
        "go back",
        "restore",
        "revert",
        "previous",
        "previously",
        "before you changed",
        "before you have changed",
        "old wallpaper",
    ]
    .iter()
    .any(|k| norm.contains(k))
}

fn detect_system_command(raw_trimmed: &str, clean_low: &str) -> Option<SystemCommand> {
    // Normalize common spaced/transposed typos & TinyASR STT variants seen in real user logs first.
    let norm_owned = normalize_os_typos(clean_low);
    let clean_low = norm_owned.as_str();

    // Wallpaper / background changes with an explicit verb run natively even if the user
    // also says "open setting and change the wallpaper...". Never treat undo requests as a
    // keyword search against random Downloads files.
    let mentions_wp = clean_low.contains("wallpaper") || clean_low.contains("background");
    let wp_verb = clean_low.split_whitespace().any(|w| {
        matches!(w, "change" | "changing" | "set" | "switch" | "apply" | "update")
    });
    if mentions_wp && wp_verb && !is_wallpaper_undo_request(raw_trimmed) {
        return Some(SystemCommand::SetWallpaper(raw_trimmed.to_string()));
    }

    // Let explicit settings phrases route to `OpenSettings` instead of toggling hardware directly.
    if ["setting", "settings", "seeting", "seetings", "seting", "setings"]
        .iter()
        .any(|k| clean_low.contains(k))
    {
        return None;
    }

    // Notifications ("notify <msg>" / "send notification <msg>") preserve original casing.
    let stripped_low = raw_trimmed.to_ascii_lowercase();
    for prefix in ["send notification ", "notify me ", "notify "] {
        if stripped_low.starts_with(prefix) {
            let body = raw_trimmed[prefix.len()..]
                .trim()
                .trim_matches(|c: char| matches!(c, '"' | '\'' | '.'));
            if !body.is_empty() {
                return Some(SystemCommand::Notify {
                    title: "PARADOX".into(),
                    body: body.to_string(),
                });
            }
        }
    }

    // Exact or simple phrase controls first.
    match clean_low {
        "dark mode" | "turn on dark mode" | "enable dark mode" | "switch to dark mode"
        | "set dark mode" => return Some(SystemCommand::ThemeDark),
        "light mode" | "turn on light mode" | "enable light mode" | "switch to light mode"
        | "set light mode" | "turn off dark mode" | "disable dark mode" => {
            return Some(SystemCommand::ThemeLight)
        }
        "lock" | "lock screen" | "lock pc" | "lock computer" | "lock laptop" | "lock my pc" => {
            return Some(SystemCommand::LockScreen)
        }
        "sleep" | "sleep pc" | "sleep computer" | "sleep laptop" | "go to sleep" | "suspend" => {
            return Some(SystemCommand::Sleep)
        }
        "empty recycle bin" | "clear recycle bin" | "empty trash" | "clear trash" => {
            return Some(SystemCommand::EmptyRecycleBin)
        }
        "snap left" | "snap window left" | "move window left" => {
            return Some(SystemCommand::WindowSnap(SnapDir::Left))
        }
        "snap right" | "snap window right" | "move window right" => {
            return Some(SystemCommand::WindowSnap(SnapDir::Right))
        }
        "maximize" | "maximize window" | "maximise" | "maximise window" => {
            return Some(SystemCommand::WindowSnap(SnapDir::Maximize))
        }
        "minimize" | "minimize window" | "minimise" | "minimise window" => {
            return Some(SystemCommand::WindowSnap(SnapDir::Minimize))
        }
        "show desktop" | "minimize all" | "hide windows" => {
            return Some(SystemCommand::ShowDesktop)
        }
        "task view" | "show task view" | "open task view" | "window overview" => {
            return Some(SystemCommand::TaskView)
        }
        "close window" | "close active window" | "close this window" => {
            return Some(SystemCommand::CloseWindow)
        }
        "new desktop" | "create virtual desktop" | "create new desktop" => {
            return Some(SystemCommand::VirtualDesktop(VDeskAction::New))
        }
        "next desktop" | "switch to next desktop" => {
            return Some(SystemCommand::VirtualDesktop(VDeskAction::Next))
        }
        "prev desktop" | "previous desktop" | "switch to previous desktop" => {
            return Some(SystemCommand::VirtualDesktop(VDeskAction::Prev))
        }
        "battery" | "check battery" | "battery status" | "battery level" | "show battery" => {
            return Some(SystemCommand::BatteryStatus)
        }
        "check ip" | "show ip" | "ip address" | "my ip" | "network info" => {
            return Some(SystemCommand::NetworkInfo)
        }
        "disk" | "check disk" | "disk space" | "check disk space" | "show disk space" | "disk info" | "disk usage" | "free space" | "check storage" => {
            return Some(SystemCommand::DiskInfo)
        }
        "ram" | "check ram" | "ram usage" | "memory info" | "check memory usage" => {
            return Some(SystemCommand::MemoryInfo)
        }
        "cpu" | "check cpu" | "cpu usage" | "processor load" => {
            return Some(SystemCommand::CpuInfo)
        }
        "list processes" | "show processes" | "running processes" | "top processes" => {
            return Some(SystemCommand::TopProcesses)
        }
        "take screenshot" | "take a screenshot" | "screenshot" | "capture screen"
        | "save screenshot" => return Some(SystemCommand::TakeScreenshot),
        _ => {}
    }

    // Brightness controls (also handle "check brightness" and typos like "bright ness").
    if clean_low.contains("brightness") || clean_low == "dim screen" || clean_low == "brighter screen" {
        if clean_low.contains("check") || clean_low.contains("what is") || clean_low.contains("current") {
            return Some(SystemCommand::GetBrightness);
        }
        if let Some(pct) = extract_percent(clean_low) {
            return Some(SystemCommand::BrightnessSet(pct));
        }
        if ["down", "decrease", "decrese", "lower", "dim", "reduce"]
            .iter()
            .any(|k| clean_low.contains(k))
        {
            return Some(SystemCommand::BrightnessDown);
        }
        if ["up", "increase", "increse", "raise", "brighter", "higher", "max", "full"]
            .iter()
            .any(|k| clean_low.contains(k))
        {
            if clean_low.contains("max") || clean_low.contains("full") {
                return Some(SystemCommand::BrightnessSet(100));
            }
            return Some(SystemCommand::BrightnessUp);
        }
    }

    // Wi-Fi & Bluetooth toggles.
    let has_on = ["turn on", "enable", "switch on"].iter().any(|k| clean_low.contains(k))
        || clean_low.ends_with(" on");
    let has_off = ["turn off", "disable", "switch off"].iter().any(|k| clean_low.contains(k))
        || clean_low.ends_with(" off");
    if clean_low.contains("wifi") || clean_low.contains("wi-fi") {
        if has_off {
            return Some(SystemCommand::Wifi(false));
        }
        if has_on {
            return Some(SystemCommand::Wifi(true));
        }
    }
    if clean_low.contains("bluetooth") {
        if has_off {
            return Some(SystemCommand::Bluetooth(false));
        }
        if has_on {
            return Some(SystemCommand::Bluetooth(true));
        }
    }

    // Power profiles.
    if clean_low.contains("power saver") || clean_low.contains("battery saver") || clean_low == "eco mode" {
        return Some(SystemCommand::PowerProfile("power-saver".into()));
    }
    if clean_low.contains("performance mode")
        || clean_low.contains("high performance")
        || clean_low.contains("power profile to performance")
    {
        return Some(SystemCommand::PowerProfile("performance".into()));
    }
    if clean_low.contains("balanced mode")
        || clean_low.contains("balanced power")
        || clean_low.contains("power profile to balanced")
    {
        return Some(SystemCommand::PowerProfile("balanced".into()));
    }

    None
}

/// Extract a likely app name when a compound GUI goal starts with `"open <app> and/any/then ..."`.
pub fn extract_app_from_goal(goal: &str) -> Option<String> {
    let stripped = strip_conversational_prefix(goal);
    let low = stripped.to_ascii_lowercase();
    for prefix in ["open ", "launch ", "start "] {
        if let Some(rest_len) = low.strip_prefix(prefix).map(|r| r.len()) {
            let rest = stripped[stripped.len() - rest_len..].trim();
            let rest_low = rest.to_ascii_lowercase();
            // Split on conjunctions (including typo "any" seen in real user logs: "open apple music any play").
            let mut cut = rest.len();
            for sep in [" and ", " then ", " to ", " any play", " any draw", " any search", " & ", ","] {
                if let Some(idx) = rest_low.find(sep) {
                    cut = cut.min(idx);
                }
            }
            let raw_app = rest[..cut]
                .trim()
                .trim_matches(|c: char| matches!(c, '.' | '!' | '?' | '"' | '\''));
            if raw_app.is_empty() || raw_app.len() > 36 || looks_like_url(raw_app) {
                return None;
            }
            let app_low = raw_app.to_ascii_lowercase();
            let mapped = match app_low.as_str() {
                "ms paint" | "paint" | "mspaint" => "mspaint",
                "apple music" | "applemusic" | "music" => "Apple Music",
                "solitaire" | "microsoft solitaire" => "Solitaire",
                "settings" | "setting" | "seeting" | "seetings" | "seting" => "ms-settings:",
                "chrome" | "google chrome" => "chrome",
                "edge" | "ms edge" => "msedge",
                "notepad" => "notepad",
                "calculator" | "calc" => "calc",
                "whatsapp" => "WhatsApp",
                "spotify" => "Spotify",
                _ => raw_app,
            };
            return Some(mapped.to_string());
        }
    }
    None
}

fn normalize_single_key_token(tok: &str) -> &str {
    match tok {
        "control" | "cntl" => "ctrl",
        "windows" | "command" | "cmd" | "super" => "win",
        "return" => "enter",
        "esc" => "escape",
        "spacebar" => "space",
        "bksp" => "backspace",
        "del" => "delete",
        "pgup" => "pageup",
        "pgdn" => "pagedown",
        other => other,
    }
}

fn is_mod_key(k: &str) -> bool {
    matches!(k, "ctrl" | "alt" | "shift" | "win" | "meta")
}

fn is_named_or_single_key(k: &str) -> bool {
    (k.len() == 1 && k.bytes().all(|b| b.is_ascii_alphanumeric()))
        || matches!(
            k,
            "enter" | "escape" | "tab" | "space" | "backspace" | "delete" | "insert" | "up"
                | "down" | "left" | "right" | "home" | "end" | "pageup" | "pagedown" | "f1"
                | "f2" | "f3" | "f4" | "f5" | "f6" | "f7" | "f8" | "f9" | "f10" | "f11" | "f12"
                | "plus" | "equal" | "minus" | "comma" | "period" | "slash" | "backslash"
                | "semicolon" | "quote" | "lbracket" | "rbracket" | "backtick" | "capslock"
                | "numlock" | "printscreen"
        )
}

fn normalize_key_chord(raw: &str) -> Option<String> {
    let cleaned = raw
        .trim()
        .trim_matches(|c: char| matches!(c, '.' | '!' | '?' | ',' | '"' | '\''))
        .to_ascii_lowercase()
        .replace(" plus ", "+")
        .replace(" + ", "+")
        .replace(" +", "+")
        .replace("+ ", "+");
    // Support both `"ctrl+m"` and space-separated TinyASR `"control m"` / `"alt tab"`.
    let candidate = if cleaned.contains('+') {
        cleaned.split_whitespace().next()?.to_string()
    } else {
        let toks: Vec<&str> = cleaned.split_whitespace().collect();
        if toks.len() >= 2 && toks.len() <= 3 {
            let m: Vec<&str> = toks.iter().map(|t| normalize_single_key_token(t)).collect();
            if m[..m.len() - 1].iter().all(|k| is_mod_key(k)) && is_named_or_single_key(m[m.len() - 1])
            {
                m.join("+")
            } else {
                toks[0].to_string()
            }
        } else {
            toks.first()?.to_string()
        }
    };
    let parts: Vec<&str> = candidate
        .split('+')
        .map(normalize_single_key_token)
        .filter(|s| !s.is_empty())
        .collect();
    if parts.is_empty() {
        return None;
    }
    if parts.len() == 1 {
        return is_named_or_single_key(parts[0]).then(|| parts[0].to_string());
    }
    if parts.len() <= 3
        && parts[..parts.len() - 1].iter().all(|k| is_mod_key(k))
        && is_named_or_single_key(parts[parts.len() - 1])
    {
        return Some(parts.join("+"));
    }
    None
}

fn detect_shortcut_phrase(clean_low: &str) -> Option<HostAction> {
    match clean_low {
        "select all" | "select everything" | "highlight all" => {
            Some(HostAction::PressKey("ctrl+a".into()))
        }
        "select all and delete" | "select all and clear" | "delete all text" | "clear all text"
        | "clear text" | "clear the text" | "clear search" | "clear this" => {
            Some(HostAction::KeySequence(vec!["ctrl+a".into(), "backspace".into()]))
        }
        "select all and copy" | "copy all" | "copy everything" => {
            Some(HostAction::KeySequence(vec!["ctrl+a".into(), "ctrl+c".into()]))
        }
        "copy" | "copy that" | "copy this" | "copy selected" => {
            Some(HostAction::PressKey("ctrl+c".into()))
        }
        "paste" | "paste here" | "paste that" | "paste it" => {
            Some(HostAction::PressKey("ctrl+v".into()))
        }
        "cut" | "cut that" | "cut this" | "cut selected" => {
            Some(HostAction::PressKey("ctrl+x".into()))
        }
        "undo" | "undo that" | "undo last" => Some(HostAction::PressKey("ctrl+z".into())),
        "redo" | "redo that" => Some(HostAction::PressKey("ctrl+y".into())),
        "save" | "save file" | "save this" | "save document" | "save presentation" => {
            Some(HostAction::PressKey("ctrl+s".into()))
        }
        "save as" => Some(HostAction::PressKey("ctrl+shift+s".into())),
        "find" | "find on page" | "search on page" => Some(HostAction::PressKey("ctrl+f".into())),
        "new tab" | "open new tab" => Some(HostAction::PressKey("ctrl+t".into())),
        "close tab" | "close this tab" => Some(HostAction::PressKey("ctrl+w".into())),
        "reopen tab" | "reopen closed tab" => Some(HostAction::PressKey("ctrl+shift+t".into())),
        "refresh" | "refresh page" | "reload" | "reload page" => {
            Some(HostAction::PressKey("ctrl+r".into()))
        }
        "new slide" | "add new slide" | "add a slide" | "add one more slide"
        | "insert new slide" | "add a new slide" | "add new slide in this ppt"
        | "add one more slide in this ppt" => Some(HostAction::PressKey("ctrl+m".into())),
        "start slideshow" | "present slideshow" | "play slideshow" | "run slideshow" => {
            Some(HostAction::PressKey("f5".into()))
        }
        _ => None,
    }
}

fn detect_direct_type(raw_trimmed: &str, low: &str) -> Option<HostAction> {
    for prefix in ["type ", "write "] {
        if let Some(rest_len) = low.strip_prefix(prefix).map(|r| r.len()) {
            let mut body = raw_trimmed[raw_trimmed.len() - rest_len..].trim();
            if body.is_empty() {
                return None;
            }
            // Leave `"type hello into search box"` / `"type hi in notepad"` to GuiCursor so it clicks first.
            let body_low = body.to_ascii_lowercase();
            let quoted = (body.starts_with('"') && body.ends_with('"'))
                || (body.starts_with('\'') && body.ends_with('\''));
            if !quoted && [" into ", " in the ", " in search", " in chrome", " in notepad", " in whatsapp", " on the "]
                .iter()
                .any(|k| body_low.contains(k))
            {
                return None;
            }
            let mut press_enter = false;
            for suffix in [" and press enter", " and hit enter", " and enter", " then enter"] {
                if body_low.ends_with(suffix) && body.len() > suffix.len() {
                    body = body[..body.len() - suffix.len()].trim();
                    press_enter = true;
                    break;
                }
            }
            if ((body.starts_with('"') && body.ends_with('"'))
                || (body.starts_with('\'') && body.ends_with('\'')))
                && body.len() >= 2
            {
                body = &body[1..body.len() - 1];
            }
            if !body.is_empty() && body.len() <= 500 {
                return Some(HostAction::TypeText {
                    text: body.to_string(),
                    press_enter,
                });
            }
        }
    }
    None
}

fn detect_language_switch(raw_trimmed: &str, clean_low: &str) -> Option<ReplyLang> {
    if ["தமிழில் பேசு", "தமிழில்", "தமிழ்ல பேசு", "தமிழ் மோடு"]
        .iter()
        .any(|k| raw_trimmed.contains(k))
    {
        return Some(ReplyLang::Ta);
    }
    let mentions_tamil = clean_low.contains("tamil") || clean_low.contains("intamil") || clean_low.contains("tmail");
    let mentions_en = clean_low.contains("english");
    let mentions_tg = clean_low.contains("tanglish");
    let switch_cue = [
        "speak in ", "speak ", "talk in ", "reply in ", "switch to ", "change to ", "use ",
        "mode", "in tamil", "in english", "in tanglish",
    ]
    .iter()
    .any(|k| clean_low.contains(k));
    if switch_cue && !clean_low.contains("song") && !clean_low.contains("music") && !clean_low.contains("video") {
        if mentions_tg {
            return Some(ReplyLang::Tanglish);
        }
        if mentions_tamil {
            return Some(ReplyLang::Ta);
        }
        if mentions_en {
            return Some(ReplyLang::En);
        }
    }
    None
}

fn resolve_known_site(arg: &str) -> Option<&'static str> {
    let low = arg
        .trim()
        .trim_end_matches(|c: char| matches!(c, '.' | ',' | ';' | '!' | '?'))
        .to_ascii_lowercase();
    match low.as_str() {
        "youtube" | "you tube" | "you two" | "yt" => Some("https://youtube.com"),
        "google" => Some("https://google.com"),
        "gmail" | "google mail" => Some("https://mail.google.com"),
        "github" => Some("https://github.com"),
        "chatgpt" | "chat gpt" => Some("https://chatgpt.com"),
        "whatsapp web" => Some("https://web.whatsapp.com"),
        "linkedin" => Some("https://www.linkedin.com"),
        "reddit" => Some("https://www.reddit.com"),
        "instagram" => Some("https://www.instagram.com"),
        "twitter" | "x" => Some("https://x.com"),
        "netflix" => Some("https://www.netflix.com"),
        "spotify" | "spotify web" => Some("https://open.spotify.com"),
        "wikipedia" => Some("https://www.wikipedia.org"),
        "amazon" => Some("https://www.amazon.in"),
        _ => None,
    }
}

fn detect_maximize_target(clean_low: &str) -> Option<Option<String>> {
    let wants_max = clean_low.contains("full screen")
        || clean_low.contains("fullscreen")
        || clean_low.contains("maximize")
        || clean_low.contains("maximise");
    if !wants_max {
        return None;
    }
    if clean_low.contains("ppt") || clean_low.contains("powerpoint") || clean_low.contains("power point") {
        return Some(Some("PowerPoint".into()));
    }
    if clean_low.contains("chrome") {
        return Some(Some("Chrome".into()));
    }
    if clean_low.contains("edge") {
        return Some(Some("Edge".into()));
    }
    if clean_low.contains("paint") {
        return Some(Some("Paint".into()));
    }
    if clean_low.contains("notepad") {
        return Some(Some("Notepad".into()));
    }
    if clean_low.contains("apple music") {
        return Some(Some("Apple Music".into()));
    }
    if clean_low.contains("whatsapp") {
        return Some(Some("WhatsApp".into()));
    }
    if clean_low.contains("code") || clean_low.contains("vscode") {
        return Some(Some("Visual Studio Code".into()));
    }
    Some(None)
}

/// True when a message contains verbs/nouns that strongly suggest an OS or desktop action
/// rather than pure Q&A chat (used to trigger the cheap LLM micro-router fallback).
pub fn looks_actionable(input: &str) -> bool {
    let low = strip_conversational_prefix(input).to_ascii_lowercase();
    const CUES: &[&str] = &[
        "open", "launch", "start", "close", "switch", "focus", "click", "draw", "paint",
        "sketch", "play", "pause", "skip", "song", "music", "volume", "volum", "mute",
        "sound", "bright", "type", "write", "send", "search", "scroll", "drag", "save",
        "install", "download", "build", "create", "forge", "run ", "execute", "check ",
        "calculate", "compute", "convert", "count ", "parse ", "generate ",
        "setting", "seeting", "seting", "wifi", "bluetooth", "terminal", "screenshot",
        "go to ", "navigate", "resize", "full screen", "fullscreen", "maximize", "maximise",
        "minimize", "minimise", "press ", "hit ", "ctrl+", "ctrl +", "alt+", "shift+",
        "shortcut", "new slide", "add one more", "add a slide", "youtube", "website",
        "speak in tamil", "switch to tamil", "speak in english", "switch to english",
        "speak in tanglish", "select all", "control plus", "ctrl plus", "save as",
        "new tab", "close tab", "reopen tab", "clear text", "clear search", "undo", "redo",
        "copy that", "paste here", "cut that", "slideshow", "what is visible",
        "currently visible", "on my screen", "do you see", "close ", "describe screen",
    ];
    CUES.iter().any(|c| low.contains(c))
}

/// Route a user prompt deterministically before spending any vision or LLM tokens.
pub fn route_host_intent(input: &str, recent_user_msgs: &[String]) -> HostAction {
    let raw_trimmed = input.trim();
    if raw_trimmed.is_empty() {
        return HostAction::Chat;
    }
    let trimmed = strip_conversational_prefix(raw_trimmed);
    if let Some(resolved) = resolve_retry_goal(trimmed, recent_user_msgs) {
        let inner = route_host_intent(&resolved, &[]);
        return match inner {
            HostAction::Chat => HostAction::GuiCursor(resolved),
            other => other,
        };
    }

    let low = trimmed.to_ascii_lowercase();
    let clean_low = low
        .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
        .trim();

    // Explicit terminal prefix.
    for prefix in [
        "run cmd:",
        "run terminal:",
        "powershell:",
        "terminal:",
        "cmd:",
        "shell:",
        "exec:",
    ] {
        if let Some(rest) = low.strip_prefix(prefix) {
            let cmd = trimmed[trimmed.len() - rest.len()..].trim();
            if !cmd.is_empty() {
                return HostAction::RunTerminal(cmd.to_string());
            }
        }
    }

    // Self-building ToolForge routes.
    for prefix in [
        "build a tool ",
        "build tool ",
        "create a tool ",
        "create tool ",
        "make a tool ",
        "forge a tool ",
        "forge tool ",
    ] {
        if low.starts_with(prefix) {
            return HostAction::ForgeCreate(trimmed.to_string());
        }
    }
    if let Some(rest) = low.strip_prefix("run tool ") {
        let after = trimmed[trimmed.len() - rest.len()..].trim();
        let mut parts = after.splitn(2, char::is_whitespace);
        let name = parts.next().unwrap_or("").trim().to_string();
        let input_json = parts.next().unwrap_or("{}").trim().to_string();
        if !name.is_empty() {
            return HostAction::ForgeRun { name, input_json };
        }
    }

    // Native OS language switch (updates STT pack + TTS voice immediately).
    if let Some(lang) = detect_language_switch(trimmed, clean_low) {
        return HostAction::SetLanguage(lang);
    }

    // Native keyboard shortcut execution ("press ctrl+m", "control plus m", "press ctrl m", "hit enter").
    for prefix in [
        "you need to press ",
        "just press ",
        "please press ",
        "press ",
        "hit ",
    ] {
        if let Some(rest) = clean_low.strip_prefix(prefix) {
            if let Some(chord) = normalize_key_chord(rest) {
                return HostAction::PressKey(chord);
            }
        }
    }

    // Native selection / editing / slide / browser shortcuts (0 vision tokens).
    if let Some(shortcut_act) = detect_shortcut_phrase(clean_low) {
        return shortcut_act;
    }

    // Direct typing into currently focused target (leaves "type ... into ..." to GuiCursor).
    if let Some(type_act) = detect_direct_type(trimmed, &low) {
        return type_act;
    }

    // Live screen inspection ("what is currently visible?", "what's on my screen?", "what do you see?").
    if [
        "what is visible",
        "what are you seeing",
        "what do you see",
        "what's on my screen",
        "whats on my screen",
        "what is on my screen",
        "what is currently visible",
        "what you are currently visible",
        "can you see my screen",
        "describe my screen",
        "describe the screen",
        "read my screen",
        "look at my screen",
    ]
    .iter()
    .any(|k| clean_low.contains(k))
    {
        return HostAction::DescribeScreen(trimmed.to_string());
    }

    // Native graceful app close ("close chrome", "close the resolve", "exit notepad").
    let clean_trimmed = trimmed
        .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'))
        .trim();
    for prefix in ["close ", "quit ", "exit "] {
        if let Some(rest) = clean_low.strip_prefix(prefix) {
            let mut app = clean_trimmed
                .get(prefix.len()..)
                .unwrap_or(rest)
                .trim();
            let app_low = app.to_ascii_lowercase();
            if matches!(
                app_low.as_str(),
                "tab" | "this tab" | "window" | "active window" | "this window"
            ) {
                break;
            }
            for lead in ["the ", "to "] {
                if app_low.starts_with(lead) && app.len() > lead.len() {
                    app = app[lead.len()..].trim();
                    break;
                }
            }
            for tail in [" also", " app", " application", " window"] {
                let l2 = app.to_ascii_lowercase();
                if l2.ends_with(tail) && app.len() > tail.len() {
                    app = app[..app.len() - tail.len()].trim();
                }
            }
            if !app.is_empty() && app.len() <= 36 {
                return HostAction::CloseApp(app.to_string());
            }
        }
    }

    // Resize / fullscreen / maximize window ("resize the ppt to full screen", "maximize chrome").
    if let Some(target) = detect_maximize_target(clean_low) {
        if !clean_low.contains("how ") && !clean_low.contains("what ") {
            return HostAction::MaximizeWindow(target);
        }
    }

    // Native OS volume, media transport & system controls (0 vision tokens).
    if let Some(vol) = detect_volume_intent(clean_low) {
        return HostAction::SystemVolume(vol);
    }
    if let Some(media) = detect_media_key(clean_low) {
        return HostAction::MediaKey(media);
    }
    if let Some(sys_cmd) = detect_system_command(trimmed, clean_low) {
        return HostAction::SystemControl(sys_cmd);
    }

    // Safe read-only diagnostic shortcuts.
    match clean_low {
        "check winget" | "show winget" | "winget version" => {
            return HostAction::RunTerminal("winget --version".into());
        }
        "check python version" | "python version" => {
            return HostAction::RunTerminal("python --version".into());
        }
        _ => {}
    }

    // Window focus shortcuts.
    for prefix in ["switch to ", "switch window to ", "focus on ", "focus "] {
        if low.starts_with(prefix) {
            let target = trimmed[prefix.len()..]
                .trim()
                .trim_matches(|c: char| matches!(c, '.' | '!' | '?' | '"' | '\''));
            if !target.is_empty() && target.len() <= 60 {
                return HostAction::SwitchWindow(target.to_string());
            }
        }
    }
    if let Some(rest) = low.strip_prefix("bring ") {
        if let Some(idx) = rest.find(" to front") {
            let target = trimmed[6..6 + idx].trim();
            if !target.is_empty() {
                return HostAction::SwitchWindow(target.to_string());
            }
        }
    }

    // Direct URL or well-known website opening (including STT "go to you two" -> YouTube).
    for prefix in ["open ", "go to ", "visit ", "navigate to "] {
        if low.starts_with(prefix) {
            let arg = trimmed[prefix.len()..]
                .trim()
                .trim_end_matches(|c: char| matches!(c, '.' | ',' | ';' | '!' | '?'));
            if let Some(site_url) = resolve_known_site(arg) {
                return HostAction::OpenUrl(site_url.to_string());
            }
            if let Some(rest) = arg.split(',').next() {
                if let Some(site_url) = resolve_known_site(rest) {
                    return HostAction::OpenUrl(site_url.to_string());
                }
            }
            let first_tok = arg.split_whitespace().next().unwrap_or("");
            if looks_like_url(first_tok) {
                let full = if first_tok.starts_with("http://") || first_tok.starts_with("https://") {
                    first_tok.to_string()
                } else {
                    format!("https://{first_tok}")
                };
                return HostAction::OpenUrl(full);
            }
        }
    }

    // Direct Settings URI shortcut (e.g. "open sound settings", "open seeting").
    if ["open ", "launch ", "start "].iter().any(|p| low.starts_with(p)) {
        if let Some(uri) = detect_settings_uri(clean_low) {
            // Never swallow compound tasks like "open setting and change the wallpaper...".
            let extra_action = [
                "draw", "paint", "search", "type", "click", "install", "change", "set ",
                "apply", "switch",
            ]
            .iter()
            .any(|v| clean_low.contains(v));
            if !extra_action {
                return HostAction::OpenSettings(uri.to_string());
            }
        }
    }

    // Pure app launch (single app, no follow-up action verb) -> native OPEN_APP.
    for prefix in ["open ", "launch ", "start "] {
        if low.starts_with(prefix) {
            let arg = trimmed[prefix.len()..]
                .trim()
                .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'));
            let arg_low = arg.to_ascii_lowercase();
            let words: Vec<&str> = arg_low.split_whitespace().collect();
            let compound_words = [
                "and", "then", "any", "in", "on", "to", "for", "with", "from", "draw", "paint",
                "search", "send", "write", "type", "click", "play", "find", "create", "make",
            ];
            let mut is_compound =
                words.len() > 3 || words.iter().any(|w| compound_words.contains(w));
            if words == ["paint"] || words == ["ms", "paint"] || words == ["mspaint"] {
                is_compound = false;
            }
            if !is_compound && !words.is_empty() && words.len() <= 3 && arg.len() <= 32 {
                let mut clean_app = arg.trim();
                for suffix in [" browser", " application", " app"] {
                    if clean_app.len() > suffix.len()
                        && clean_app.to_ascii_lowercase().ends_with(suffix)
                    {
                        clean_app = clean_app[..clean_app.len() - suffix.len()].trim();
                        break;
                    }
                }
                return HostAction::OpenApp(clean_app.to_string());
            }
            return HostAction::GuiCursor(trimmed.to_string());
        }
    }

    // Direct GUI / media verbs -> Two-Brain SkydiveCursorAgent.
    let first_word = clean_low.split_whitespace().next().unwrap_or("");
    if matches!(
        first_word,
        "draw"
            | "paint"
            | "sketch"
            | "click"
            | "double-click"
            | "right-click"
            | "drag"
            | "play"
            | "search"
            | "scroll"
            | "type"
            | "change"
            | "changge"
    ) {
        return HostAction::GuiCursor(trimmed.to_string());
    }

    HostAction::Chat
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn host_router_routes_native_first_and_resolves_retries() {
        assert_eq!(
            route_host_intent("switch to Paint", &[]),
            HostAction::SwitchWindow("Paint".into())
        );
        assert_eq!(
            route_host_intent("open blender.org/download", &[]),
            HostAction::OpenUrl("https://blender.org/download".into())
        );
        assert_eq!(
            route_host_intent("check winget", &[]),
            HostAction::RunTerminal("winget --version".into())
        );
        assert_eq!(
            route_host_intent("open chrome", &[]),
            HostAction::OpenApp("chrome".into())
        );
        assert!(matches!(
            route_host_intent("open ms paint and draw a house", &[]),
            HostAction::GuiCursor(_)
        ));
        let hist = vec![
            "install blender or open chrome and search blender download".to_string(),
            "option2".to_string(),
        ];
        assert_eq!(
            resolve_retry_goal("retry", &hist),
            Some(
                "install blender or open chrome and search blender download (user selected: option2)"
                    .into()
            )
        );
    }

    #[test]
    fn host_router_fixes_all_screenshot_regressions() {
        // Img 4: "hey " conversational prefix MUST NOT fall into Chat!
        assert!(matches!(
            route_host_intent("hey open ms paint and draw a simly emoji", &[]),
            HostAction::GuiCursor(_)
        ));
        assert_eq!(
            extract_app_from_goal("hey open ms paint and draw a simly emoji"),
            Some("mspaint".into())
        );

        // Img 6 & 5: volume typos & full volume MUST route to native SystemVolume!
        assert_eq!(
            route_host_intent("increase the volume", &[]),
            HostAction::SystemVolume(VolumeAction::Up)
        );
        assert_eq!(
            route_host_intent("increse the volume to full", &[]),
            HostAction::SystemVolume(VolumeAction::Max)
        );
        assert_eq!(
            route_host_intent("set volume to 40%", &[]),
            HostAction::SystemVolume(VolumeAction::SetPercent(40))
        );
        assert_eq!(
            route_host_intent("mute", &[]),
            HostAction::SystemVolume(VolumeAction::Mute)
        );

        // Img 5: "open seeting and increses" routes natively instead of blind taskbar clicks!
        assert_eq!(
            route_host_intent("open seeting and increses", &[]),
            HostAction::SystemVolume(VolumeAction::Up)
        );
        assert_eq!(
            route_host_intent("open sound settings", &[]),
            HostAction::OpenSettings("ms-settings:sound".into())
        );

        // Img 7: "Open apple music any play any tamil song" extracts Apple Music for pre-launch!
        assert!(matches!(
            route_host_intent("Open apple music any play any tamil song", &[]),
            HostAction::GuiCursor(_)
        ));
        assert_eq!(
            extract_app_from_goal("Open apple music any play any tamil song"),
            Some("Apple Music".into())
        );

        // Self-building ToolForge routes.
        assert!(matches!(
            route_host_intent("build a tool to count lines in a file", &[]),
            HostAction::ForgeCreate(_)
        ));
        assert_eq!(
            route_host_intent("run tool adder {\"a\":1,\"b\":2}", &[]),
            HostAction::ForgeRun {
                name: "adder".into(),
                input_json: "{\"a\":1,\"b\":2}".into(),
            }
        );
    }

    #[test]
    fn host_router_routes_cross_platform_system_controls_and_settings() {
        assert_eq!(
            route_host_intent("set brightness to 70%", &[]),
            HostAction::SystemControl(SystemCommand::BrightnessSet(70))
        );
        assert_eq!(
            route_host_intent("turn on dark mode", &[]),
            HostAction::SystemControl(SystemCommand::ThemeDark)
        );
        assert_eq!(
            route_host_intent("wifi off", &[]),
            HostAction::SystemControl(SystemCommand::Wifi(false))
        );
        assert_eq!(
            route_host_intent("enable bluetooth", &[]),
            HostAction::SystemControl(SystemCommand::Bluetooth(true))
        );
        assert_eq!(
            route_host_intent("power saver mode", &[]),
            HostAction::SystemControl(SystemCommand::PowerProfile("power-saver".into()))
        );
        assert_eq!(
            route_host_intent("lock screen", &[]),
            HostAction::SystemControl(SystemCommand::LockScreen)
        );
        assert_eq!(
            route_host_intent("sleep pc", &[]),
            HostAction::SystemControl(SystemCommand::Sleep)
        );
        assert_eq!(
            route_host_intent("empty recycle bin", &[]),
            HostAction::SystemControl(SystemCommand::EmptyRecycleBin)
        );
        assert_eq!(
            route_host_intent("snap left", &[]),
            HostAction::SystemControl(SystemCommand::WindowSnap(SnapDir::Left))
        );
        assert_eq!(
            route_host_intent("next desktop", &[]),
            HostAction::SystemControl(SystemCommand::VirtualDesktop(VDeskAction::Next))
        );
        assert_eq!(
            route_host_intent("check battery", &[]),
            HostAction::SystemControl(SystemCommand::BatteryStatus)
        );
        assert_eq!(
            route_host_intent("check ip", &[]),
            HostAction::SystemControl(SystemCommand::NetworkInfo)
        );
        assert_eq!(
            route_host_intent("take a screenshot", &[]),
            HostAction::SystemControl(SystemCommand::TakeScreenshot)
        );
        assert_eq!(
            route_host_intent("notify Backup Done", &[]),
            HostAction::SystemControl(SystemCommand::Notify {
                title: "PARADOX".into(),
                body: "Backup Done".into(),
            })
        );
        assert_eq!(
            route_host_intent("open battery settings", &[]),
            HostAction::OpenSettings("ms-settings:batterysaver".into())
        );
        assert_eq!(
            route_host_intent("open update settings", &[]),
            HostAction::OpenSettings("ms-settings:windowsupdate".into())
        );
        assert_eq!(
            route_host_intent("open storage settings", &[]),
            HostAction::OpenSettings("ms-settings:storage".into())
        );
        assert_eq!(
            route_host_intent("reduce the bright ness to 15", &[]),
            HostAction::SystemControl(SystemCommand::BrightnessSet(15))
        );
        assert!(matches!(
            route_host_intent("open setting and change the wallerpaper to tuf wallpaper in personlaztion", &[]),
            HostAction::SystemControl(SystemCommand::SetWallpaper(_))
        ));
        assert_eq!(
            route_host_intent("open wallpaper settings", &[]),
            HostAction::OpenSettings("ms-settings:personalization-background".into())
        );
        assert!(is_wallpaper_undo_request("change back to that well pepper?"));
        assert!(is_wallpaper_undo_request("Change my laptop's valve pepper previously I had that valve pepper"));
        assert!(!is_wallpaper_undo_request("change my wallpaper to sunset"));
        assert_eq!(
            route_host_intent("check disk", &[]),
            HostAction::SystemControl(SystemCommand::DiskInfo)
        );
        assert_eq!(
            route_host_intent("check ram", &[]),
            HostAction::SystemControl(SystemCommand::MemoryInfo)
        );
        assert_eq!(
            route_host_intent("check cpu", &[]),
            HostAction::SystemControl(SystemCommand::CpuInfo)
        );
        assert!(!matches!(
            route_host_intent("change back to previous wallpaper", &[]),
            HostAction::SystemControl(SystemCommand::SetWallpaper(_))
        ));
        assert_eq!(
            route_host_intent("Open Google Chrome browser", &[]),
            HostAction::OpenApp("Google Chrome".into())
        );
        assert_eq!(
            route_host_intent("go to youtube", &[]),
            HostAction::OpenUrl("https://youtube.com".into())
        );
        assert_eq!(
            route_host_intent("Go to you two, he said.", &[]),
            HostAction::OpenUrl("https://youtube.com".into())
        );
        assert_eq!(
            route_host_intent("resize the ppt to full screen", &[]),
            HostAction::MaximizeWindow(Some("PowerPoint".into()))
        );
        assert_eq!(
            route_host_intent("you need to press ctrl +m", &[]),
            HostAction::PressKey("ctrl+m".into())
        );
        assert_eq!(
            route_host_intent("Speak in Intamil, you need to speak in Tamil.", &[]),
            HostAction::SetLanguage(ReplyLang::Ta)
        );
        assert_eq!(
            route_host_intent("தமிழில் பேசு", &[]),
            HostAction::SetLanguage(ReplyLang::Ta)
        );
        assert_eq!(
            route_host_intent("switch to english", &[]),
            HostAction::SetLanguage(ReplyLang::En)
        );
        assert_eq!(
            route_host_intent("press control plus m", &[]),
            HostAction::PressKey("ctrl+m".into())
        );
        assert_eq!(
            route_host_intent("press ctrl m", &[]),
            HostAction::PressKey("ctrl+m".into())
        );
        assert_eq!(
            route_host_intent("select all and delete", &[]),
            HostAction::KeySequence(vec!["ctrl+a".into(), "backspace".into()])
        );
        assert_eq!(
            route_host_intent("add one more slide in this ppt", &[]),
            HostAction::PressKey("ctrl+m".into())
        );
        assert_eq!(
            route_host_intent("type \"hello world\" and press enter", &[]),
            HostAction::TypeText {
                text: "hello world".into(),
                press_enter: true,
            }
        );
        assert!(matches!(
            route_host_intent("type hello into search box", &[]),
            HostAction::GuiCursor(_)
        ));
        assert!(matches!(
            route_host_intent("Okay, what you are currently visible?", &[]),
            HostAction::DescribeScreen(_)
        ));
        assert_eq!(
            route_host_intent("Close the resolve", &[]),
            HostAction::CloseApp("resolve".into())
        );
        assert_eq!(
            route_host_intent("Close the chrome also.", &[]),
            HostAction::CloseApp("chrome".into())
        );
    }
}
