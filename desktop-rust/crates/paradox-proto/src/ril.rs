//! PARADOX-RIL parser mirroring `paradox/planner/ril.py`.

use serde::{Deserialize, Serialize};
use serde_json::json;

const MAX_PLAN_STEPS: usize = 12;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RilStep {
    pub tool: String,
    pub args: serde_json::Value,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RilPlan {
    pub goal: String,
    pub steps: Vec<RilStep>,
    pub format: String,
}

fn strip_quotes(raw: &str) -> String {
    let s = raw.trim();
    let mut chars = s.chars();
    let first = chars.next();
    let last = chars.last();
    if let (Some(f), Some(l)) = (first, last) {
        if f == l && (f == '"' || f == '\'') && s.len() >= 2 {
            let inner = &s[f.len_utf8()..s.len() - l.len_utf8()];
            return inner.replace("\\\"", "\"").replace("\\'", "'");
        }
    }
    s.to_string()
}

fn split_first_whitespace(s: &str) -> (&str, &str) {
    let trimmed = s.trim();
    // Accept function-call style `click(879, 27)` / `click_id(8)` emitted by Qwen4-35B-A3B.
    if let Some(paren_pos) = trimmed.find('(') {
        let before = trimmed[..paren_pos].trim();
        let ws_pos = trimmed.find(char::is_whitespace).unwrap_or(usize::MAX);
        if !before.is_empty() && paren_pos < ws_pos && trimmed.ends_with(')') {
            let inner = &trimmed[paren_pos + 1..trimmed.len() - 1];
            return (before, inner.trim());
        }
    }
    if let Some(pos) = trimmed.find(char::is_whitespace) {
        let head = &trimmed[..pos];
        let rest = trimmed[pos..].trim_start();
        (head, rest)
    } else {
        (trimmed, "")
    }
}

fn parse_signed_int(s: &str) -> Option<i64> {
    if s.is_empty() {
        return None;
    }
    let digits = s.strip_prefix('-').unwrap_or(s);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse::<i64>().ok()
}

fn parse_coords(raw: &str) -> Option<(i64, i64)> {
    let clean = raw
        .trim()
        .trim_start_matches(['(', '['])
        .trim_end_matches([')', ']']);
    let (lhs, rhs) = clean.split_once(',')?;
    let x = parse_signed_int(lhs.trim_end())?;
    let y = parse_signed_int(rhs.trim_start())?;
    Some((x, y))
}

fn parse_points(raw: &str) -> Vec<[i64; 2]> {
    let mut out = Vec::new();
    let bytes = raw.as_bytes();
    let mut i = 0;
    while i < bytes.len() && out.len() < 256 {
        // Scan first signed int
        let start_x = i;
        if bytes[i] == b'-' {
            i += 1;
        }
        let digits_x = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        if i == digits_x {
            i = start_x + 1;
            continue;
        }
        let x_str = &raw[start_x..i];
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b',' {
            continue;
        }
        i += 1; // skip ','
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let start_y = i;
        if i < bytes.len() && bytes[i] == b'-' {
            i += 1;
        }
        let digits_y = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        if i == digits_y {
            continue;
        }
        let y_str = &raw[start_y..i];
        if let (Ok(x), Ok(y)) = (x_str.parse::<i64>(), y_str.parse::<i64>()) {
            out.push([x, y]);
        }
    }
    out
}

fn parse_ascii_uint(s: &str) -> Option<i64> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    Some(s.parse::<i64>().unwrap_or(i64::MAX))
}

/// Parse the inside of a single `«...»` RIL command into a `RilStep`.
pub fn parse_ril_command(body: &str) -> Option<RilStep> {
    let text = body.trim();
    if text.is_empty() {
        return None;
    }
    let (verb_raw, arg_str) = split_first_whitespace(text);
    let verb = verb_raw.to_ascii_lowercase();

    match verb.as_str() {
        "click" | "rclick" | "dclick" | "doubleclick" => {
            // Also accept `«Click [8]»` / `«dclick [12]»` emitted by Qwen4-35B-A3B for SoM box IDs.
            let id_candidate = arg_str.trim();
            if id_candidate.starts_with('[') && id_candidate.ends_with(']') && !id_candidate.contains(',') {
                if let Some(cid) = parse_ascii_uint(id_candidate.trim_matches(['[', ']', ' '])) {
                    if (1..=200).contains(&cid) {
                        let mut args = json!({ "id": cid });
                        if verb == "dclick" || verb == "doubleclick" {
                            args["double"] = json!(true);
                        }
                        return Some(RilStep {
                            tool: "CLICK_ID".to_string(),
                            args,
                            reason: format!("RIL {verb} [id]"),
                        });
                    }
                }
            }
            let mut button = if verb == "rclick" { "right" } else { "left" }.to_string();
            let double = verb == "dclick" || verb == "doubleclick";
            let tokens: Vec<&str> = arg_str.split_whitespace().collect();
            let coord_raw = if tokens.len() == 2 {
                let first_low = tokens[0].to_ascii_lowercase();
                if matches!(first_low.as_str(), "left" | "right" | "middle") {
                    button = first_low;
                    tokens[1]
                } else {
                    arg_str
                }
            } else {
                arg_str
            };
            let (x, y) = parse_coords(coord_raw)?;
            let mut args = json!({
                "x": x,
                "y": y,
                "button": button,
            });
            if double {
                args["double"] = json!(true);
            }
            Some(RilStep {
                tool: "CLICK_SCREEN".to_string(),
                args,
                reason: format!("RIL {verb}"),
            })
        }
        "type" | "type!" => {
            if arg_str.is_empty() {
                return None;
            }
            let val = strip_quotes(arg_str);
            if val.is_empty() {
                return None;
            }
            let mut args = json!({ "text": val });
            if verb == "type!" {
                args["press_enter"] = json!(true);
            }
            Some(RilStep {
                tool: "TYPE_TEXT".to_string(),
                args,
                reason: format!("RIL {verb}"),
            })
        }
        "key" | "hotkey" | "shortcut" | "press" => {
            if arg_str.is_empty() {
                return None;
            }
            let norm = strip_quotes(arg_str)
                .to_ascii_lowercase()
                .replace("control", "ctrl")
                .replace("command", "win")
                .replace("windows", "win")
                .replace(" plus ", "+")
                .replace(" + ", "+")
                .replace(" +", "+")
                .replace("+ ", "+");
            let norm = match norm.trim() {
                "return" => "enter".to_string(),
                "esc" => "escape".to_string(),
                other => other.to_string(),
            };
            Some(RilStep {
                tool: "PRESS_KEY".to_string(),
                args: json!({ "key": norm }),
                reason: "RIL key".to_string(),
            })
        }
        "scroll" => {
            let mut direction = "down".to_string();
            let mut amount: i64 = 3;
            for tok in arg_str.split_whitespace() {
                let low = tok.to_ascii_lowercase();
                if matches!(low.as_str(), "up" | "down" | "left" | "right") {
                    direction = low;
                } else if let Some(n) = parse_ascii_uint(tok) {
                    amount = n.clamp(1, 20);
                }
            }
            Some(RilStep {
                tool: "SCROLL".to_string(),
                args: json!({
                    "direction": direction,
                    "clicks": amount,
                }),
                reason: "RIL scroll".to_string(),
            })
        }
        "click_id" | "dclick_id" => {
            let raw_id = arg_str.trim().trim_matches(|c: char| {
                matches!(c, '[' | ']' | '#' | '(' | ')' | '.' | ',' | ' ')
            });
            let cid = parse_ascii_uint(raw_id)?;
            if !(1..=200).contains(&cid) {
                return None;
            }
            let mut args = json!({ "id": cid });
            if verb == "dclick_id" {
                args["double"] = json!(true);
            }
            Some(RilStep {
                tool: "CLICK_ID".to_string(),
                args,
                reason: format!("RIL {verb}"),
            })
        }
        "click_ui" => {
            let target = strip_quotes(arg_str);
            if target.is_empty() {
                return None;
            }
            Some(RilStep {
                tool: "CLICK_UI".to_string(),
                args: json!({ "name": target }),
                reason: "RIL click_ui".to_string(),
            })
        }
        "focus" => {
            let target = strip_quotes(arg_str);
            if target.is_empty() {
                return None;
            }
            Some(RilStep {
                tool: "FOCUS_WINDOW".to_string(),
                args: json!({ "title_query": target }),
                reason: "RIL focus".to_string(),
            })
        }
        "move" => {
            let pts = parse_points(arg_str);
            if pts.len() != 1 {
                return None;
            }
            Some(RilStep {
                tool: "MOVE_MOUSE".to_string(),
                args: json!({ "x": pts[0][0], "y": pts[0][1] }),
                reason: "RIL move".to_string(),
            })
        }
        "drag" => {
            let pts = parse_points(arg_str);
            if pts.len() != 2 {
                return None;
            }
            Some(RilStep {
                tool: "DRAG_MOUSE".to_string(),
                args: json!({
                    "x1": pts[0][0],
                    "y1": pts[0][1],
                    "x2": pts[1][0],
                    "y2": pts[1][1],
                }),
                reason: "RIL drag".to_string(),
            })
        }
        "draw" => {
            let pts = parse_points(arg_str);
            if pts.len() < 2 {
                return None;
            }
            Some(RilStep {
                tool: "DRAW_PATH".to_string(),
                args: json!({ "points": pts }),
                reason: "RIL draw".to_string(),
            })
        }
        "done" => Some(RilStep {
            tool: "DONE".to_string(),
            args: json!({ "summary": strip_quotes(arg_str) }),
            reason: "RIL done".to_string(),
        }),
        "open" => {
            let target = strip_quotes(arg_str);
            if target.is_empty() {
                return None;
            }
            Some(RilStep {
                tool: "OPEN_APP".to_string(),
                args: json!({ "app_name": target }),
                reason: "RIL open".to_string(),
            })
        }
        "url" => {
            let target = strip_quotes(arg_str);
            if !target.starts_with("http://") && !target.starts_with("https://") {
                return None;
            }
            Some(RilStep {
                tool: "OPEN_URL".to_string(),
                args: json!({ "url": target }),
                reason: "RIL url".to_string(),
            })
        }
        "shot" => Some(RilStep {
            tool: "SCREENSHOT".to_string(),
            args: json!({}),
            reason: "RIL screenshot".to_string(),
        }),
        "wait" => {
            let ms = if !arg_str.is_empty() {
                parse_ascii_uint(arg_str)
                    .map(|n| n.clamp(50, 5000))
                    .unwrap_or(250)
            } else {
                250
            };
            Some(RilStep {
                tool: "WAIT_SETTLE".to_string(),
                args: json!({ "ms": ms }),
                reason: "RIL wait".to_string(),
            })
        }
        _ => None,
    }
}

/// Extract one or more `«...»` RIL commands into a standard plan structure.
pub fn parse_ril_plan(text: &str) -> Option<RilPlan> {
    if !text.contains('«') || !text.contains('»') {
        return None;
    }
    let mut steps = Vec::new();
    let mut rest = text;
    while let Some(open_idx) = rest.find('«') {
        let after_open = &rest[open_idx + '«'.len_utf8()..];
        let next_open = after_open.find('«');
        let next_close = after_open.find('»');
        match (next_open, next_close) {
            (Some(o), Some(c)) if o < c => {
                // Nested/unclosed `«` before `»`: mirror Python regex `[^«»]+?`.
                rest = &after_open[o..];
            }
            (_, Some(c)) => {
                let inner = after_open[..c].trim();
                if !inner.is_empty() {
                    if let Some(step) = parse_ril_command(inner) {
                        if step.tool != "DONE" {
                            steps.push(step);
                            if steps.len() >= MAX_PLAN_STEPS {
                                break;
                            }
                        }
                    }
                }
                rest = &after_open[c + '»'.len_utf8()..];
            }
            (_, None) => break,
        }
    }
    if steps.is_empty() {
        return None;
    }
    Some(RilPlan {
        goal: format!("Execute {}", steps[0].tool),
        steps,
        format: "ril".to_string(),
    })
}

/// Return true when text starts with a PARADOX-RIL command after leading whitespace.
pub fn is_ril_prefix(text: &str) -> bool {
    text.trim_start().starts_with('«')
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_qwen4_observed_ril_dialects() {
        let s1 = parse_ril_command("Click [423, 119]").unwrap();
        assert_eq!(s1.tool, "CLICK_SCREEN");
        assert_eq!(s1.args["x"], 423);
        assert_eq!(s1.args["y"], 119);

        let s2 = parse_ril_command("click(879, 27)").unwrap();
        assert_eq!(s2.tool, "CLICK_SCREEN");
        assert_eq!(s2.args["x"], 879);
        assert_eq!(s2.args["y"], 27);

        let s3 = parse_ril_command("Click [8]").unwrap();
        assert_eq!(s3.tool, "CLICK_ID");
        assert_eq!(s3.args["id"], 8);

        let s4 = parse_ril_command("click_id(3)").unwrap();
        assert_eq!(s4.tool, "CLICK_ID");
        assert_eq!(s4.args["id"], 3);

        let s5 = parse_ril_command("hotkey \"Ctrl + M\"").unwrap();
        assert_eq!(s5.tool, "PRESS_KEY");
        assert_eq!(s5.args["key"], "ctrl+m");

        let s6 = parse_ril_command("press control plus s").unwrap();
        assert_eq!(s6.tool, "PRESS_KEY");
        assert_eq!(s6.args["key"], "ctrl+s");
    }
}
