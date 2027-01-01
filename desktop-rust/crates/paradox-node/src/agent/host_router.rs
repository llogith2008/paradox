//! Role 1: Deterministic API / Terminal-first host router (<1 ms, zero vision tokens).

/// Deterministic route chosen before invoking any VLM or chat call.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HostAction {
    SwitchWindow(String),
    OpenUrl(String),
    OpenApp(String),
    RunTerminal(String),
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
            if picked_option.is_none() && (p.to_ascii_lowercase().contains("opt") || p.bytes().all(|b| b.is_ascii_digit())) {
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

fn looks_like_url(tok: &str) -> bool {
    let t = tok.trim();
    if t.starts_with("http://") || t.starts_with("https://") {
        return true;
    }
    if t.contains(' ') {
        return false;
    }
    let host = t.split('/').next().unwrap_or("");
    let tlds = [".com", ".org", ".net", ".io", ".dev", ".ai", ".edu", ".gov", ".in", ".app", ".tech"];
    tlds.iter().any(|ext| host.ends_with(ext)) && host.contains('.')
}

/// Route a user prompt deterministically before spending any vision or LLM tokens.
pub fn route_host_intent(input: &str, recent_user_msgs: &[String]) -> HostAction {
    let trimmed = input.trim();
    if trimmed.is_empty() {
        return HostAction::Chat;
    }
    if let Some(resolved) = resolve_retry_goal(trimmed, recent_user_msgs) {
        let inner = route_host_intent(&resolved, &[]);
        return match inner {
            HostAction::Chat => HostAction::GuiCursor(resolved),
            other => other,
        };
    }
    let low = trimmed.to_ascii_lowercase();
    let clean_low = low.trim_end_matches(|c: char| matches!(c, '.' | '!' | '?')).trim();

    // Explicit terminal prefix.
    for prefix in ["run cmd:", "run terminal:", "powershell:", "terminal:", "cmd:", "shell:", "exec:"] {
        if let Some(rest) = low.strip_prefix(prefix) {
            let cmd = trimmed[trimmed.len() - rest.len()..].trim();
            if !cmd.is_empty() {
                return HostAction::RunTerminal(cmd.to_string());
            }
        }
    }

    // Safe read-only diagnostic shortcuts.
    match clean_low {
        "check winget" | "show winget" | "winget version" => {
            return HostAction::RunTerminal("winget --version".into());
        }
        "list processes" | "show processes" | "running processes" => {
            return HostAction::RunTerminal("get-process | select-object -first 20 name,id".into());
        }
        "check ip" | "show ip" | "ip address" | "my ip" => {
            return HostAction::RunTerminal("ipconfig".into());
        }
        "disk space" | "check disk space" | "show disk space" => {
            return HostAction::RunTerminal("get-volume".into());
        }
        "check python version" | "python version" => {
            return HostAction::RunTerminal("python --version".into());
        }
        _ => {}
    }

    // Window focus shortcuts.
    for prefix in ["switch to ", "switch window to ", "focus on ", "focus "] {
        if low.starts_with(prefix) {
            let target = trimmed[prefix.len()..].trim().trim_matches(|c: char| matches!(c, '.' | '!' | '?' | '"' | '\''));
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

    // Direct URL opening.
    for prefix in ["open ", "go to ", "visit ", "navigate to "] {
        if low.starts_with(prefix) {
            let arg = trimmed[prefix.len()..].trim().trim_end_matches(|c: char| matches!(c, '.' | ',' | ';' | '!' | '?'));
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

    // Pure app launch (single app, no follow-up action verb) -> native OPEN_APP.
    for prefix in ["open ", "launch ", "start "] {
        if low.starts_with(prefix) {
            let arg = trimmed[prefix.len()..].trim().trim_end_matches(|c: char| matches!(c, '.' | '!' | '?'));
            let arg_low = arg.to_ascii_lowercase();
            let words: Vec<&str> = arg_low.split_whitespace().collect();
            let compound_words = [
                "and", "then", "in", "on", "to", "for", "with", "from", "draw", "paint",
                "search", "send", "write", "type", "click", "play", "find", "create", "make",
            ];
            let mut is_compound = words.len() > 3 || words.iter().any(|w| compound_words.contains(w));
            if words == ["paint"] || words == ["ms", "paint"] || words == ["mspaint"] {
                is_compound = false;
            }
            if !is_compound && !words.is_empty() && words.len() <= 3 && arg.len() <= 32 {
                return HostAction::OpenApp(arg.to_string());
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
            | "pause"
            | "resume"
            | "skip"
            | "change"
            | "changge"
            | "search"
            | "scroll"
            | "type"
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
        assert_eq!(route_host_intent("switch to Paint", &[]), HostAction::SwitchWindow("Paint".into()));
        assert_eq!(
            route_host_intent("open blender.org/download", &[]),
            HostAction::OpenUrl("https://blender.org/download".into())
        );
        assert_eq!(route_host_intent("check winget", &[]), HostAction::RunTerminal("winget --version".into()));
        assert_eq!(route_host_intent("open chrome", &[]), HostAction::OpenApp("chrome".into()));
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
            Some("install blender or open chrome and search blender download (user selected: option2)".into())
        );
    }
}
