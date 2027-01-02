//! Smart hands-free conversational voice gate for always-on listening.
//!
//! Filters ambient room chatter and filler sounds without requiring a manual "Listening" click:
//! - Stop phrases (EN + TA) always trigger immediately.
//! - Wake name ("Paradox" / "பாரடாக்ஸ்") strips the prefix and accepts immediately.
//! - Direct actionable desktop commands pass without needing the wake word.
//! - Follow-ups inside the 20-second active conversation window pass automatically.
//! - Ambient side-talk and filler ("um", "uh", "hmm") are silently ignored.

use std::time::{Duration, Instant};

use crate::agent::host_router::{looks_actionable, route_host_intent, HostAction};
use crate::agent::voice::is_voice_stop_phrase;

pub const DEFAULT_ACTIVE_WINDOW: Duration = Duration::from_secs(20);

/// Reason a hands-free utterance was accepted.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GateReason {
    Wake,
    DirectCommand,
    ActiveWindow,
}

/// Result of evaluating one transcribed hands-free utterance.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GateDecision {
    Stop,
    Accept { stripped: String, reason: GateReason },
    Ignore(&'static str),
}

/// Tracks the rolling active conversation window for natural multi-turn voice control.
pub struct VoiceGate {
    window: Duration,
    last_engaged_at: Option<Instant>,
}

impl Default for VoiceGate {
    fn default() -> Self {
        Self::new(DEFAULT_ACTIVE_WINDOW)
    }
}

impl VoiceGate {
    pub fn new(window: Duration) -> Self {
        Self {
            window,
            last_engaged_at: None,
        }
    }

    pub fn mark_engaged(&mut self, now: Instant) {
        self.last_engaged_at = Some(now);
    }

    pub fn is_window_active(&self, now: Instant) -> bool {
        self.last_engaged_at
            .map(|t| now.saturating_duration_since(t) <= self.window)
            .unwrap_or(false)
    }

    pub fn evaluate(&mut self, text: &str, now: Instant) -> GateDecision {
        let trimmed = text.trim();
        if trimmed.chars().count() < 2 {
            return GateDecision::Ignore("too_short");
        }
        if is_voice_stop_phrase(trimmed) {
            self.last_engaged_at = None;
            return GateDecision::Stop;
        }
        if is_filler_noise(trimmed) {
            return GateDecision::Ignore("filler");
        }

        if let Some(stripped) = strip_wake_prefix(trimmed) {
            let clean = if stripped.is_empty() {
                "yes"
            } else {
                stripped
            };
            self.last_engaged_at = Some(now);
            return GateDecision::Accept {
                stripped: clean.to_string(),
                reason: GateReason::Wake,
            };
        }

        let route = route_host_intent(trimmed, &[]);
        if !matches!(route, HostAction::Chat) || looks_actionable(trimmed) {
            self.last_engaged_at = Some(now);
            return GateDecision::Accept {
                stripped: trimmed.to_string(),
                reason: GateReason::DirectCommand,
            };
        }

        if self.is_window_active(now) {
            self.last_engaged_at = Some(now);
            return GateDecision::Accept {
                stripped: trimmed.to_string(),
                reason: GateReason::ActiveWindow,
            };
        }

        GateDecision::Ignore("ambient_side_talk")
    }
}

fn is_filler_noise(text: &str) -> bool {
    let low = text
        .trim()
        .trim_matches(|c: char| matches!(c, '.' | ',' | '!' | '?' | ';'))
        .to_ascii_lowercase();
    matches!(
        low.as_str(),
        "um" | "uh" | "hmm" | "hm" | "er" | "ah" | "oh" | "mm" | "mmm" | "eh"
    )
}

fn strip_wake_prefix(raw: &str) -> Option<&str> {
    let trimmed = raw.trim();
    const TA_WAKES: &[&str] = &["ஹே பாரடாக்ஸ்", "பாரடாக்ஸ்"];
    for w in TA_WAKES {
        if let Some(rest) = trimmed.strip_prefix(w) {
            return Some(rest.trim_start_matches(|c: char| matches!(c, ' ' | ',' | ':' | '-')));
        }
    }
    let low = trimmed.to_ascii_lowercase();
    const EN_WAKES: &[&str] = &["hey paradox", "hi paradox", "ok paradox", "okay paradox", "paradox"];
    for w in EN_WAKES {
        if low == *w {
            return Some("");
        }
        if low.starts_with(w) {
            let after = &trimmed[w.len()..];
            if after
                .chars()
                .next()
                .map(|c| c.is_whitespace() || matches!(c, ',' | ':' | '-' | '!'))
                .unwrap_or(false)
            {
                return Some(
                    after.trim_start_matches(|c: char| matches!(c, ' ' | ',' | ':' | '-' | '!')),
                );
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wake_word_strips_en_and_ta_prefix() {
        let mut g = VoiceGate::default();
        let t0 = Instant::now();
        assert_eq!(
            g.evaluate("Hey Paradox open calculator", t0),
            GateDecision::Accept {
                stripped: "open calculator".into(),
                reason: GateReason::Wake,
            }
        );
        assert_eq!(
            g.evaluate("பாரடாக்ஸ் ஒலி குறை", t0),
            GateDecision::Accept {
                stripped: "ஒலி குறை".into(),
                reason: GateReason::Wake,
            }
        );
    }

    #[test]
    fn direct_command_passes_without_wake_or_window() {
        let mut g = VoiceGate::default();
        let t0 = Instant::now();
        match g.evaluate("open notepad", t0) {
            GateDecision::Accept {
                reason: GateReason::DirectCommand,
                ..
            } => {}
            other => panic!("expected DirectCommand, got {other:?}"),
        }
    }

    #[test]
    fn side_talk_ignored_outside_window() {
        let mut g = VoiceGate::default();
        let t0 = Instant::now();
        assert_eq!(
            g.evaluate("pass the salt bro", t0),
            GateDecision::Ignore("ambient_side_talk")
        );
    }

    #[test]
    fn followup_accepted_within_20s_window_and_rejected_after() {
        let mut g = VoiceGate::new(Duration::from_secs(20));
        let t0 = Instant::now();
        g.mark_engaged(t0);
        match g.evaluate("make it warmer", t0 + Duration::from_secs(19)) {
            GateDecision::Accept {
                reason: GateReason::ActiveWindow,
                ..
            } => {}
            other => panic!("expected ActiveWindow, got {other:?}"),
        }
        assert_eq!(
            g.evaluate("make it warmer", t0 + Duration::from_secs(45)),
            GateDecision::Ignore("ambient_side_talk")
        );
    }

    #[test]
    fn filler_ignored_in_window_and_stop_always_wins() {
        let mut g = VoiceGate::default();
        let t0 = Instant::now();
        g.mark_engaged(t0);
        assert_eq!(g.evaluate("um", t0 + Duration::from_secs(2)), GateDecision::Ignore("filler"));
        assert_eq!(g.evaluate("hmm...", t0 + Duration::from_secs(2)), GateDecision::Ignore("filler"));
        assert_eq!(g.evaluate("a", t0 + Duration::from_secs(2)), GateDecision::Ignore("too_short"));

        // Stop always wins even after window expired.
        let later = t0 + Duration::from_secs(60);
        assert_eq!(g.evaluate("stop", later), GateDecision::Stop);
        assert_eq!(g.evaluate("நிறுத்து", later), GateDecision::Stop);
    }
}
