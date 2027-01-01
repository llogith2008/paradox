//! Multi-task prompt decomposition & receipt formatting for sequential verified execution.

const MAX_SUBTASKS: usize = 6;

const INDEPENDENT_TASK_VERBS: &[&str] = &[
    "open ",
    "launch ",
    "start ",
    "switch to ",
    "focus ",
    "increase ",
    "increse ",
    "decrease ",
    "decrese ",
    "set volume",
    "volume ",
    "turn on ",
    "turn off ",
    "enable ",
    "disable ",
    "mute",
    "unmute",
    "brightness ",
    "set brightness",
    "dark mode",
    "light mode",
    "lock ",
    "sleep ",
    "play ",
    "pause",
    "skip",
    "next song",
    "previous song",
    "snap ",
    "minimize",
    "maximize",
    "show desktop",
    "task view",
    "close window",
    "new desktop",
    "next desktop",
    "previous desktop",
    "check ",
    "list ",
    "show ",
    "take a screenshot",
    "take screenshot",
    "screenshot",
    "notify ",
    "empty recycle",
    "run ",
    "build a tool",
    "create a tool",
    "wifi ",
    "bluetooth ",
    "battery",
];

/// Status of one decomposed subtask inside a sequential execution plan.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SubTaskOutcome {
    Done(String),
    Failed(String),
    Cancelled,
    PendingApproval { command: String, reason: String },
}

#[derive(Debug, Clone)]
pub struct SubTaskReceipt {
    pub index: usize,
    pub total: usize,
    pub instruction: String,
    pub outcome: SubTaskOutcome,
}

fn starts_with_independent_verb(s: &str) -> bool {
    let low = s.trim().to_ascii_lowercase();
    INDEPENDENT_TASK_VERBS.iter().any(|v| low.starts_with(v))
}

fn is_single_app_open(s: &str) -> bool {
    let stripped = crate::agent::host_router::strip_conversational_prefix(s);
    let low = stripped.trim().to_ascii_lowercase();
    if !["open ", "launch ", "start "].iter().any(|p| low.starts_with(p)) {
        return false;
    }
    let words = low.split_whitespace().count();
    words <= 4
}

fn is_in_app_followup(s: &str) -> bool {
    let low = s.trim().to_ascii_lowercase();
    ["draw ", "paint ", "sketch ", "send ", "search ", "type ", "write ", "play "]
        .iter()
        .any(|p| low.starts_with(p))
}

fn split_on_separators(input: &str) -> Vec<String> {
    let mut parts = vec![input.trim().to_string()];
    // Explicit sequential separators always split.
    for sep in [";", "\n", ", then ", " and then ", " then ", " after that ", " afterwards ", " also ", " next "] {
        let mut next = Vec::new();
        for p in parts {
            let low = p.to_ascii_lowercase();
            let mut cursor = 0usize;
            let mut local = Vec::new();
            while let Some(rel) = low[cursor..].find(sep) {
                let abs = cursor + rel;
                let left = p[cursor..abs].trim().trim_matches(',');
                if !left.is_empty() {
                    local.push(left.to_string());
                }
                cursor = abs + sep.len();
            }
            let tail = p[cursor..].trim().trim_matches(',');
            if !tail.is_empty() {
                local.push(tail.to_string());
            }
            next.extend(local);
        }
        parts = next;
    }
    parts
}

fn split_verb_gated_and(segment: &str) -> Vec<String> {
    let low = segment.to_ascii_lowercase();
    let Some(idx) = low.find(" and ") else {
        return vec![segment.trim().to_string()];
    };
    let left = segment[..idx].trim().trim_matches(',');
    let right = segment[idx + " and ".len()..].trim().trim_matches(',');
    if left.is_empty() || right.is_empty() {
        return vec![segment.trim().to_string()];
    }
    // Preserve compound single-app goals like "open ms paint and draw a smiley emoji"
    // so Skydive's pre-launch + in-app workflow stays cohesive in 1 subtask.
    if is_single_app_open(left) && is_in_app_followup(right) {
        return vec![segment.trim().to_string()];
    }
    if starts_with_independent_verb(right) {
        let mut out = vec![left.to_string()];
        out.extend(split_verb_gated_and(right));
        return out;
    }
    vec![segment.trim().to_string()]
}

/// Deterministically split a multi-task user prompt into ordered, self-contained subtasks.
/// Always returns at least 1 subtask for non-empty input, capped at `MAX_SUBTASKS` (6).
pub fn decompose_prompt(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }
    let stage1 = split_on_separators(trimmed);
    let mut out = Vec::new();
    for seg in stage1 {
        for piece in split_verb_gated_and(&seg) {
            let clean = piece.trim().trim_matches(|c: char| matches!(c, ',' | ';' | ' '));
            if clean.len() >= 2 {
                out.push(clean.to_string());
                if out.len() >= MAX_SUBTASKS {
                    return out;
                }
            }
        }
    }
    if out.is_empty() {
        vec![trimmed.to_string()]
    } else {
        out
    }
}

/// True if a prompt looks like it might contain multiple tasks even when rules returned 1 item.
pub fn looks_multi_task(raw: &str) -> bool {
    let low = raw.to_ascii_lowercase();
    let comma_count = low.matches(',').count();
    let and_count = low.matches(" and ").count();
    (comma_count >= 2 || and_count >= 2 || low.contains(" then ")) && raw.split_whitespace().count() >= 8
}

/// Format sequential receipts into one concise, honest multi-task summary.
pub fn format_multitask_summary(receipts: &[SubTaskReceipt]) -> String {
    let mut lines = Vec::with_capacity(receipts.len());
    for r in receipts {
        let (icon, body) = match &r.outcome {
            SubTaskOutcome::Done(msg) => ("✓", msg.as_str()),
            SubTaskOutcome::Failed(msg) => ("✗", msg.as_str()),
            SubTaskOutcome::Cancelled => ("⏹", "Stopped by user."),
            SubTaskOutcome::PendingApproval { reason, .. } => ("⏸", reason.as_str()),
        };
        lines.push(format!("[{}/{}] {} {} — {}", r.index, r.total, icon, r.instruction, body));
    }
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_single_app_compound_goal() {
        let tasks = decompose_prompt("open ms paint and draw a smiley emoji");
        assert_eq!(tasks.len(), 1);
        assert_eq!(tasks[0], "open ms paint and draw a smiley emoji");

        // Conversational prefix ("hey ") must NOT split "hey open apple music and play a song"!
        let tasks2 = decompose_prompt("hey open apple music and play a song");
        assert_eq!(tasks2.len(), 1);
    }

    #[test]
    fn splits_multitask_prompts_with_then_semicolons_and_independent_verbs() {
        let t1 = decompose_prompt(
            "open ms paint and draw a smiley emoji, then set volume to 80% and turn on dark mode",
        );
        assert_eq!(
            t1,
            vec![
                "open ms paint and draw a smiley emoji",
                "set volume to 80%",
                "turn on dark mode",
            ]
        );

        let t2 = decompose_prompt("check battery; turn on dark mode; take a screenshot");
        assert_eq!(
            t2,
            vec!["check battery", "turn on dark mode", "take a screenshot"]
        );

        let t3 = decompose_prompt("open chrome and increase volume to full");
        assert_eq!(t3, vec!["open chrome", "increase volume to full"]);
    }

    #[test]
    fn format_multitask_summary_shows_all_icons() {
        let s = format_multitask_summary(&[
            SubTaskReceipt {
                index: 1,
                total: 2,
                instruction: "volume max".into(),
                outcome: SubTaskOutcome::Done("Volume set to 100%.".into()),
            },
            SubTaskReceipt {
                index: 2,
                total: 2,
                instruction: "check battery".into(),
                outcome: SubTaskOutcome::Cancelled,
            },
        ]);
        assert!(s.contains("[1/2] ✓ volume max"));
        assert!(s.contains("[2/2] ⏹ check battery"));
    }
}
