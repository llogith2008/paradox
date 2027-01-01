//! Zero-API Local Voice: stop-phrase detection, TTS text sanitizer & native OS TTS.
//!
//! STT runs 100% locally via Telegram **TinyASR** (see [`crate::agent::tinyasr`]) — NO separate cloud API key required.

#[cfg(target_os = "windows")]
use std::io::Write;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use crate::error::NodeError;

const MAX_TTS_CHARS: usize = 420;

/// Return true if a transcribed voice utterance is an immediate barge-in stop command.
pub fn is_voice_stop_phrase(text: &str) -> bool {
    let low = text
        .trim()
        .trim_matches(|c: char| matches!(c, '.' | '!' | '?' | ',' | ';' | ':' | '"' | '\''))
        .to_ascii_lowercase();
    matches!(
        low.as_str(),
        "stop"
            | "paradox stop"
            | "stop paradox"
            | "stop it"
            | "stop now"
            | "cancel"
            | "quiet"
            | "be quiet"
            | "shut up"
            | "wait stop"
            | "pause stop"
    )
}

/// Strip markdown formatting, URLs, and verbose telemetry before feeding text to OS TTS.
pub fn clean_text_for_tts(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len().min(MAX_TTS_CHARS));
    for word in raw.split_whitespace() {
        if word.starts_with("http://") || word.starts_with("https://") {
            continue;
        }
        if word.starts_with("(fast=") || word == "·" || word.starts_with("expert=") {
            continue;
        }
        let cleaned: String = word
            .chars()
            .filter(|c| !matches!(c, '*' | '`' | '#' | '~' | '«' | '»'))
            .collect();
        if cleaned.is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push(' ');
        }
        if out.len() + cleaned.len() > MAX_TTS_CHARS {
            break;
        }
        out.push_str(&cleaned);
    }
    out.trim().trim_end_matches('(').trim().to_string()
}

/// Native cancellable zero-API OS TTS player (Windows `System.Speech`, Linux `spd-say`/`espeak-ng`).
#[derive(Default)]
pub struct LocalTts {
    active_child: Arc<Mutex<Option<Child>>>,
    speaking: Arc<AtomicBool>,
}

impl LocalTts {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn is_speaking(&self) -> bool {
        self.speaking.load(Ordering::Acquire)
    }

    pub fn stop(&self) {
        self.speaking.store(false, Ordering::Release);
        if let Ok(mut slot) = self.active_child.lock() {
            if let Some(mut child) = slot.take() {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }

    pub fn speak_async(&self, text: &str) -> Result<(), NodeError> {
        let cleaned = clean_text_for_tts(text);
        if cleaned.is_empty() {
            return Ok(());
        }
        self.stop();

        #[cfg(target_os = "windows")]
        let child_res = {
            let script = concat!(
                "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; ",
                "Add-Type -AssemblyName System.Speech; ",
                "$t = [Console]::In.ReadToEnd(); ",
                "if ($t.Trim().Length -gt 0) { ",
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; ",
                "$s.Rate = 1; ",
                "$s.Speak($t) }"
            );
            let mut cmd = Command::new("powershell.exe");
            cmd.args(["-NoProfile", "-NonInteractive", "-Command", script])
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .stderr(Stdio::null());
            cmd.spawn().map(|mut c| {
                if let Some(mut stdin) = c.stdin.take() {
                    let _ = stdin.write_all(cleaned.as_bytes());
                    let _ = stdin.flush();
                }
                c
            })
        };

        #[cfg(not(target_os = "windows"))]
        let child_res = {
            Command::new("spd-say")
                .args(["-w", &cleaned])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .or_else(|_| {
                    Command::new("espeak-ng")
                        .arg(&cleaned)
                        .stdin(Stdio::null())
                        .stdout(Stdio::null())
                        .stderr(Stdio::null())
                        .spawn()
                })
                .or_else(|_| {
                    Command::new("espeak")
                        .arg(&cleaned)
                        .stdin(Stdio::null())
                        .stdout(Stdio::null())
                        .stderr(Stdio::null())
                        .spawn()
                })
        };

        let child = child_res.map_err(|e| NodeError::Config(format!("Local TTS unavailable: {e}")))?;
        let pid = child.id();
        self.speaking.store(true, Ordering::Release);
        if let Ok(mut slot) = self.active_child.lock() {
            *slot = Some(child);
        }

        let slot_ref = Arc::clone(&self.active_child);
        let flag_ref = Arc::clone(&self.speaking);
        thread::spawn(move || loop {
            thread::sleep(Duration::from_millis(80));
            let done = match slot_ref.lock() {
                Ok(mut slot) => match slot.as_mut() {
                    Some(c) if c.id() == pid => match c.try_wait() {
                        Ok(Some(_)) | Err(_) => {
                            let _ = slot.take();
                            true
                        }
                        Ok(None) => false,
                    },
                    _ => return,
                },
                Err(_) => true,
            };
            if done {
                flag_ref.store(false, Ordering::Release);
                return;
            }
        });
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn voice_stop_phrase_and_tts_sanitizer() {
        assert!(is_voice_stop_phrase("Stop!"));
        assert!(is_voice_stop_phrase("paradox stop."));
        assert!(is_voice_stop_phrase("cancel"));
        assert!(!is_voice_stop_phrase("stop playing and open chrome"));

        let cleaned = clean_text_for_tts(
            "**Opened** `Apple Music` https://example.com (fast=2 · expert=0)",
        );
        assert_eq!(cleaned, "Opened Apple Music");
    }
}
