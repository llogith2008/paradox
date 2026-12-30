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
    let (lhs, rhs) = raw.split_once(',')?;
    let x = parse_signed_int(lhs.trim_end())?;
    let y = parse_signed_int(rhs.trim_start())?;
    Some((x, y))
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
        "key" => {
            if arg_str.is_empty() {
                return None;
            }
            Some(RilStep {
                tool: "PRESS_KEY".to_string(),
                args: json!({ "key": strip_quotes(arg_str) }),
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
                        steps.push(step);
                        if steps.len() >= MAX_PLAN_STEPS {
                            break;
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
