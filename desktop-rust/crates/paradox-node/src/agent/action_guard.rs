//! Deterministic action-outcome verification & side-effect idempotency guard.
//!
//! Prevents blind multi-clicking and duplicate outbound commits (e.g. sending WhatsApp "hi" 2-3x).

use std::collections::BTreeSet;

use paradox_platform::{ActionDiffReport, UiElementInfo};
use serde_json::Value;

const LOCAL_ROI_MIN_RATIO: f64 = 0.008; // 0.8% of the clicked neighborhood must visibly change.
const GLOBAL_NON_CLICK_MIN_RATIO: f64 = 0.006; // 0.6% for typing/keys/scrolling.

/// Objective evidence verdict computed after every executed action.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ActionVerdict {
    VerifiedWindow { from: String, to: String },
    VerifiedLocal { roi_pct: u32 },
    VerifiedUiDiff { added: Vec<String>, removed: Vec<String> },
    VerifiedGlobal { pct: u32 },
    NoEffect { reason: String },
}

impl ActionVerdict {
    pub fn succeeded(&self) -> bool {
        !matches!(self, ActionVerdict::NoEffect { .. })
    }

    pub fn summary(&self) -> String {
        match self {
            ActionVerdict::VerifiedWindow { from, to } => {
                if from.is_empty() {
                    format!("VERIFIED_WINDOW (→ {to})")
                } else {
                    format!("VERIFIED_WINDOW ({from} → {to})")
                }
            }
            ActionVerdict::VerifiedLocal { roi_pct } => {
                format!("VERIFIED_LOCAL ({roi_pct}% roi Δ)")
            }
            ActionVerdict::VerifiedUiDiff { added, removed } => {
                let mut parts = Vec::new();
                if !added.is_empty() {
                    parts.push(format!("+{}", added.iter().take(3).cloned().collect::<Vec<_>>().join(",")));
                }
                if !removed.is_empty() {
                    parts.push(format!("-{}", removed.iter().take(2).cloned().collect::<Vec<_>>().join(",")));
                }
                format!("VERIFIED_UI ({})", parts.join(" "))
            }
            ActionVerdict::VerifiedGlobal { pct } => format!("VERIFIED_GLOBAL ({pct}% Δ)"),
            ActionVerdict::NoEffect { reason } => format!("NO_EFFECT ({reason})"),
        }
    }
}

/// Normalize outbound text so `"hi"`, `"Hi!"`, and `"hi  ."` collide in the idempotency ledger.
pub fn normalize_commit_text(text: &str) -> String {
    text.trim()
        .trim_end_matches(|c: char| matches!(c, '.' | '!' | '?' | ',' | ';' | ' '))
        .to_ascii_lowercase()
}

/// Return true if executing this action likely commits/sends an irreversible effect.
pub fn is_committing_action(tool: &str, args: &Value, click_label: Option<&str>) -> bool {
    match tool {
        "TYPE_TEXT" => args["press_enter"].as_bool().unwrap_or(false),
        "PRESS_KEY" => {
            let k = args["key"].as_str().unwrap_or("").trim().to_ascii_lowercase();
            matches!(k.as_str(), "enter" | "return" | "ctrl+enter" | "shift+enter")
        }
        "CLICK_ID" | "CLICK_UI" | "CLICK_SCREEN" => click_label
            .map(|lbl| {
                let low = lbl.to_ascii_lowercase();
                ["send", "submit", "post message", "confirm send"]
                    .iter()
                    .any(|kw| low.contains(kw))
            })
            .unwrap_or(false),
        _ => false,
    }
}

/// Diff foreground UI element names between before/after inspections.
pub fn diff_ui_elements(
    before: &[UiElementInfo],
    after: &[UiElementInfo],
) -> (Vec<String>, Vec<String>) {
    let bset: BTreeSet<String> = before
        .iter()
        .map(|e| e.name.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    let aset: BTreeSet<String> = after
        .iter()
        .map(|e| e.name.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    let added = aset.difference(&bset).take(4).cloned().collect();
    let removed = bset.difference(&aset).take(3).cloned().collect();
    (added, removed)
}

/// Combine window title change, UIA control diff, and local/global pixel diff into one objective verdict.
pub fn verify_action_outcome(
    before_win: &str,
    after_win: &str,
    before_elems: &[UiElementInfo],
    after_elems: &[UiElementInfo],
    diff: &ActionDiffReport,
    was_click: bool,
) -> ActionVerdict {
    if !after_win.is_empty() && before_win.trim() != after_win.trim() {
        return ActionVerdict::VerifiedWindow {
            from: before_win.chars().take(28).collect(),
            to: after_win.chars().take(28).collect(),
        };
    }

    if was_click {
        if let Some(roi) = diff.local_roi_ratio {
            if roi >= LOCAL_ROI_MIN_RATIO {
                return ActionVerdict::VerifiedLocal {
                    roi_pct: (roi * 100.0).round() as u32,
                };
            }
        }
    }

    let (added, removed) = diff_ui_elements(before_elems, after_elems);
    if !added.is_empty() || !removed.is_empty() {
        return ActionVerdict::VerifiedUiDiff { added, removed };
    }

    if !was_click && diff.global_changed_ratio >= GLOBAL_NON_CLICK_MIN_RATIO {
        return ActionVerdict::VerifiedGlobal {
            pct: (diff.global_changed_ratio * 100.0).round().max(1.0) as u32,
        };
    }

    let roi_s = diff
        .local_roi_ratio
        .map(|r| format!("local ROI {:.1}%", r * 100.0))
        .unwrap_or_else(|| format!("global {:.1}%", diff.global_changed_ratio * 100.0));
    ActionVerdict::NoEffect {
        reason: format!("{roi_s} changed, same window, no new UI controls"),
    }
}

/// Tracks every irreversible send/commit within one Skydive goal so the model never sends
/// `"hi"` 2–3× even if the 6-step rolling history scrolls past it.
#[derive(Debug, Clone, Default)]
pub struct IdempotencyLedger {
    committed_texts: Vec<(usize, String, String)>, // (step_idx, normalized, raw_preview)
    last_commit_step: Option<usize>,
    last_step_seen: usize,
    send_clicks: usize,
}

impl IdempotencyLedger {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn has_committed_text(&self, text: &str) -> bool {
        let norm = normalize_commit_text(text);
        !norm.is_empty() && self.committed_texts.iter().any(|(_, n, _)| n == &norm)
    }

    pub fn check_before_exec(
        &self,
        tool: &str,
        args: &Value,
        click_label: Option<&str>,
        expert_override: bool,
    ) -> Result<(), String> {
        if expert_override {
            return Ok(());
        }
        match tool {
            "TYPE_TEXT" => {
                let text = args["text"].as_str().unwrap_or("");
                let presses_enter = args["press_enter"].as_bool().unwrap_or(false);
                if presses_enter && self.has_committed_text(text) {
                    return Err(format!(
                        "duplicate commit blocked: '{}' was already typed+submitted earlier in this goal",
                        text.chars().take(40).collect::<String>()
                    ));
                }
            }
            "PRESS_KEY" => {
                let k = args["key"].as_str().unwrap_or("").trim().to_ascii_lowercase();
                if matches!(k.as_str(), "enter" | "return" | "ctrl+enter") {
                    if let Some(last_c) = self.last_commit_step {
                        if self.last_step_seen <= last_c + 1 {
                            return Err(
                                "duplicate Enter blocked: previous step already submitted text via type!/Enter"
                                    .into(),
                            );
                        }
                    }
                }
            }
            "CLICK_ID" | "CLICK_UI" | "CLICK_SCREEN" => {
                if is_committing_action(tool, args, click_label) {
                    if let Some(last_c) = self.last_commit_step {
                        if self.last_step_seen <= last_c + 1 || self.send_clicks >= 1 {
                            return Err(
                                "duplicate Send click blocked: outbound message was already submitted"
                                    .into(),
                            );
                        }
                    }
                }
            }
            _ => {}
        }
        Ok(())
    }

    pub fn record_executed(
        &mut self,
        step_idx: usize,
        tool: &str,
        args: &Value,
        click_label: Option<&str>,
    ) {
        self.last_step_seen = step_idx;
        if tool == "TYPE_TEXT" && args["press_enter"].as_bool().unwrap_or(false) {
            let raw = args["text"].as_str().unwrap_or("").trim();
            let norm = normalize_commit_text(raw);
            if !norm.is_empty() && !self.committed_texts.iter().any(|(_, n, _)| n == &norm) {
                self.committed_texts.push((
                    step_idx,
                    norm,
                    raw.chars().take(40).collect(),
                ));
            }
            self.last_commit_step = Some(step_idx);
        } else if is_committing_action(tool, args, click_label) {
            self.last_commit_step = Some(step_idx);
            if tool.starts_with("CLICK") {
                self.send_clicks += 1;
            }
        }
    }

    pub fn advance_step(&mut self, step_idx: usize) {
        self.last_step_seen = step_idx;
    }

    /// Pinned header shown on every turn so earlier sends are never evicted by the 6-step window.
    pub fn render_pinned_summary(&self) -> String {
        if self.committed_texts.is_empty() && self.send_clicks == 0 {
            return String::new();
        }
        let mut items: Vec<String> = self
            .committed_texts
            .iter()
            .map(|(st, _, preview)| format!("step {st}: sent \"{preview}\""))
            .collect();
        if self.send_clicks > 0 {
            items.push(format!("send_clicks={}", self.send_clicks));
        }
        items.join("; ")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn blocks_duplicate_whatsapp_hi_even_after_ten_steps() {
        let mut ledger = IdempotencyLedger::new();
        ledger.record_executed(1, "TYPE_TEXT", &json!({"text": "hi", "press_enter": true}), None);

        // Immediately pressing Enter or clicking Send right after type! "hi" MUST block.
        assert!(ledger
            .check_before_exec("PRESS_KEY", &json!({"key": "enter"}), None, false)
            .is_err());
        assert!(ledger
            .check_before_exec("CLICK_ID", &json!({"id": 5}), Some("Send"), false)
            .is_err());

        // Even 10 steps later, re-typing "Hi!" MUST still be blocked!
        ledger.advance_step(11);
        assert!(ledger
            .check_before_exec("TYPE_TEXT", &json!({"text": "Hi!", "press_enter": true}), None, false)
            .is_err());

        // Different text IS allowed after the immediate submit turn passed.
        assert!(ledger
            .check_before_exec(
                "TYPE_TEXT",
                &json!({"text": "how are you", "press_enter": true}),
                None,
                false
            )
            .is_ok());

        // Explicit Expert override is honored when visual check confirms message was NOT sent.
        assert!(ledger
            .check_before_exec("TYPE_TEXT", &json!({"text": "hi", "press_enter": true}), None, true)
            .is_ok());
        assert!(ledger.render_pinned_summary().contains("step 1: sent \"hi\""));
    }

    #[test]
    fn verdict_rejects_distant_blink_and_accepts_window_or_ui_diff() {
        let blink_diff = ActionDiffReport {
            global_changed_ratio: 0.002,
            local_roi_ratio: Some(0.0),
            changed_bbox_norm: Some([950, 50, 960, 60]),
        };
        let v_blink = verify_action_outcome("WhatsApp", "WhatsApp", &[], &[], &blink_diff, true);
        assert!(!v_blink.succeeded());
        assert!(v_blink.summary().starts_with("NO_EFFECT"));

        let v_win = verify_action_outcome("Paint", "WhatsApp", &[], &[], &blink_diff, true);
        assert!(v_win.succeeded());
        assert!(v_win.summary().contains("VERIFIED_WINDOW"));

        let after_el = vec![UiElementInfo {
            name: "Message input".into(),
            control_type: "Edit".into(),
            norm_rect: [200, 900, 800, 960],
        }];
        let v_ui = verify_action_outcome("WhatsApp", "WhatsApp", &[], &after_el, &blink_diff, true);
        assert!(v_ui.succeeded());
        assert!(v_ui.summary().contains("+Message input"));
    }
}
