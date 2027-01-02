//! Zero-API Local Voice: stop-phrase detection, TTS sanitizer, bundled **Piper** neural TTS & OS fallback.
//!
//! Telegram **TinyASR** is strictly **STT-only** (speech-to-text, see [`crate::agent::tinyasr`]).
//! For clear, natural, offline voice responses, PARADOX bundles **Piper TTS** (`rhasspy/piper`, MIT)
//! with `en_US-lessac-medium.onnx` (and `ta_IN-google-medium.onnx` for Tamil) directly inside the
//! desktop release package, falling back seamlessly to OS speech (`System.Speech` / `spd-say` / `espeak-ng`)
//! when running a bare dev build without bundled models.

use std::fs;
use std::io::Write;
#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::agent::conversational::{strip_emojis_and_symbols, strip_step_counters};
use crate::agent::trace_log::{default_log_dir, TraceLogger};
use crate::error::NodeError;
use serde_json::json;

const MAX_TTS_CHARS: usize = 160;
const EN_VOICE_FILE: &str = "en_US-lessac-medium.onnx";
const TA_VOICE_FILE: &str = "ta_IN-rasa_female-medium.onnx";
const TA_VOICE_FALLBACK_FILE: &str = "ta_IN-google-medium.onnx";
#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Detected bundled/local TTS engine status shown in the `Models` tab.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalTtsStatus {
    pub bundled: bool,
    pub runtime: String, // "piper:<path>" | "windows_sapi" | "os_speech"
    pub en_voice_ready: bool,
    pub ta_voice_ready: bool,
    #[serde(default)]
    pub ta_sidecar_ready: bool,
    #[serde(default)]
    pub ta_runtime: String,
}

struct TempWavGuard(PathBuf);
impl Drop for TempWavGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn exe_dir() -> Option<PathBuf> {
    std::env::current_exe().ok().and_then(|p| p.parent().map(Path::to_path_buf))
}

fn find_bundled_piper() -> Option<(PathBuf, PathBuf)> {
    let dir = exe_dir()?.join("piper");
    let bin = if cfg!(windows) {
        dir.join("piper.exe")
    } else {
        dir.join("piper")
    };
    if bin.is_file() {
        Some((bin, dir))
    } else {
        None
    }
}

fn find_bundled_piper_ta() -> Option<(PathBuf, PathBuf)> {
    let dir = exe_dir()?.join("piper-ta");
    let bin = if cfg!(windows) {
        dir.join("piper-ta.exe")
    } else {
        dir.join("piper-ta")
    };
    if bin.is_file() {
        Some((bin, dir))
    } else {
        None
    }
}

fn find_tts_voice(want_tamil: bool) -> Option<PathBuf> {
    let tts_dir = exe_dir()?.join("models").join("tts");
    if want_tamil {
        let rasa = tts_dir.join(TA_VOICE_FILE);
        if rasa.is_file() {
            return Some(rasa);
        }
        let legacy = tts_dir.join(TA_VOICE_FALLBACK_FILE);
        return if legacy.is_file() { Some(legacy) } else { None };
    }
    let en = tts_dir.join(EN_VOICE_FILE);
    if en.is_file() {
        Some(en)
    } else {
        None
    }
}

/// True if text contains Tamil Unicode script characters (`U+0B80..=U+0BFF`).
pub fn contains_tamil_script(text: &str) -> bool {
    text.chars().any(|c| ('\u{0B80}'..='\u{0BFF}').contains(&c))
}

/// Inspect bundled Piper EN (`2023.11.14-2`, MIT) and `piper-ta` sidecar (`piper1-gpl`, GPL-3.0).
pub fn detect_local_tts() -> LocalTtsStatus {
    let en_ok = exe_dir()
        .map(|d| d.join("models").join("tts").join(EN_VOICE_FILE).is_file())
        .unwrap_or(false);
    let ta_ok = exe_dir()
        .map(|d| {
            let dir = d.join("models").join("tts");
            dir.join(TA_VOICE_FILE).is_file() || dir.join(TA_VOICE_FALLBACK_FILE).is_file()
        })
        .unwrap_or(false);
    let ta_sidecar = find_bundled_piper_ta();
    let ta_sidecar_ready = ta_sidecar.is_some() && ta_ok;
    let ta_runtime = ta_sidecar
        .as_ref()
        .map(|(bin, _)| format!("piper-ta:{}", bin.display()))
        .unwrap_or_default();

    if let Some((bin, _dir)) = find_bundled_piper() {
        if en_ok || ta_sidecar_ready {
            return LocalTtsStatus {
                bundled: true,
                runtime: format!("piper:{}", bin.display()),
                en_voice_ready: en_ok,
                ta_voice_ready: ta_ok,
                ta_sidecar_ready,
                ta_runtime,
            };
        }
    }
    LocalTtsStatus {
        bundled: ta_sidecar_ready,
        runtime: if cfg!(windows) {
            "windows_sapi".into()
        } else {
            "os_speech".into()
        },
        en_voice_ready: false,
        ta_voice_ready: ta_ok,
        ta_sidecar_ready,
        ta_runtime,
    }
}

/// Return true if a transcribed voice utterance is an immediate barge-in stop command (EN + TA).
pub fn is_voice_stop_phrase(text: &str) -> bool {
    let trimmed = text
        .trim()
        .trim_matches(|c: char| matches!(c, '.' | '!' | '?' | ',' | ';' | ':' | '"' | '\'' | '।'));
    let low = trimmed.to_ascii_lowercase();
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
    ) || matches!(
        trimmed,
        "நிறுத்து" | "போதும்" | "வேண்டாம்" | "பாரடாக்ஸ் நிறுத்து"
    )
}

/// Strip markdown formatting, emojis, URLs, receipts, and verbose telemetry before feeding text to TTS.
pub fn clean_text_for_tts(raw: &str) -> String {
    let base = strip_emojis_and_symbols(&strip_step_counters(raw));
    let mut out = String::with_capacity(base.len().min(MAX_TTS_CHARS));
    for word in base.split_whitespace() {
        if word.starts_with("http://")
            || word.starts_with("https://")
            || word.starts_with("file://")
            || word.starts_with("ms-settings:")
        {
            continue;
        }
        if word.starts_with("(fast=") || word.starts_with("expert=") {
            continue;
        }
        if out.chars().count() + word.chars().count() + 1 > MAX_TTS_CHARS {
            break;
        }
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(word);
    }
    out.trim().trim_end_matches('(').trim().to_string()
}

fn spawn_os_fallback_tts(cleaned: &str) -> Result<Child, NodeError> {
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
            .creation_flags(CREATE_NO_WINDOW)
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
            .args(["-w", cleaned])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .or_else(|_| {
                Command::new("espeak-ng")
                    .arg(cleaned)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
            })
            .or_else(|_| {
                Command::new("espeak")
                    .arg(cleaned)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
            })
    };

    child_res.map_err(|e| NodeError::Config(format!("Local TTS unavailable: {e}")))
}

fn spawn_wav_playback(wav_path: &Path) -> Result<Child, NodeError> {
    let p_str = wav_path.to_string_lossy().into_owned();
    #[cfg(target_os = "windows")]
    {
        // Pass WAV path over UTF-8 stdin -> immune to quotes/spaces in user profiles.
        let script = concat!(
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; ",
            "$p = [Console]::In.ReadToEnd().Trim(); ",
            "if ($p.Length -gt 0) { ",
            "$sp = New-Object System.Media.SoundPlayer($p); ",
            "$sp.PlaySync() }"
        );
        let mut cmd = Command::new("powershell.exe");
        cmd.args(["-NoProfile", "-NonInteractive", "-Command", script])
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        cmd.spawn()
            .map(|mut c| {
                if let Some(mut stdin) = c.stdin.take() {
                    let _ = stdin.write_all(p_str.as_bytes());
                    let _ = stdin.flush();
                }
                c
            })
            .map_err(|e| NodeError::Config(format!("WAV playback failed: {e}")))
    }

    #[cfg(not(target_os = "windows"))]
    {
        Command::new("pw-play")
            .arg(&p_str)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .or_else(|_| {
                Command::new("paplay")
                    .arg(&p_str)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
            })
            .or_else(|_| {
                Command::new("aplay")
                    .args(["-q", &p_str])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
            })
            .map_err(|e| NodeError::Config(format!("Linux audio playback failed: {e}")))
    }
}

/// Native cancellable offline TTS player preferring bundled **Piper** neural ONNX voices
/// (`en_US-lessac-medium` / `ta_IN-google-medium`), falling back to OS speech when absent.
#[derive(Default)]
pub struct LocalTts {
    active_child: Arc<Mutex<Option<Child>>>,
    speaking: Arc<AtomicBool>,
    gen: Arc<AtomicU64>,
}

impl LocalTts {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn is_speaking(&self) -> bool {
        self.speaking.load(Ordering::Acquire)
    }

    pub fn stop(&self) {
        self.gen.fetch_add(1, Ordering::AcqRel);
        self.speaking.store(false, Ordering::Release);
        if let Ok(mut slot) = self.active_child.lock() {
            if let Some(mut child) = slot.take() {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }

    pub fn speak_async(&self, text: &str) -> Result<(), NodeError> {
        let want_ta = contains_tamil_script(text);
        self.speak_async_with_lang(text, if want_ta { "ta" } else { "en" })
    }

    pub fn speak_async_with_lang(&self, text: &str, lang_hint: &str) -> Result<(), NodeError> {
        self.speak_async_with_fallback(text, text, lang_hint)
    }

    /// Speak offline using `piper-ta` sidecar for Tamil, legacy `piper` for English, and falling
    /// back to `en_fallback` on Piper EN if Tamil sidecar is absent (so users never hear silence).
    pub fn speak_async_with_fallback(
        &self,
        text: &str,
        en_fallback: &str,
        lang_hint: &str,
    ) -> Result<(), NodeError> {
        let cleaned = clean_text_for_tts(text);
        if cleaned.is_empty() {
            return Ok(());
        }
        self.stop();
        let my_gen = self.gen.fetch_add(1, Ordering::AcqRel) + 1;
        let want_tamil =
            contains_tamil_script(&cleaned) || lang_hint.to_ascii_lowercase().starts_with("ta");
        let lang_hint_owned = lang_hint.to_string();

        let selected_engine = if want_tamil {
            if let (Some(ta_bin), Some(ta_onnx)) = (find_bundled_piper_ta(), find_tts_voice(true)) {
                Some(("piper-ta", ta_bin, ta_onnx, "--output-file", cleaned.clone()))
            } else if !contains_tamil_script(en_fallback) && !en_fallback.trim().is_empty() {
                // Dev build without piper-ta sidecar: speak clean English fallback on Piper EN.
                find_bundled_piper()
                    .zip(find_tts_voice(false))
                    .map(|(en_bin, en_onnx)| ("piper-en-fallback", en_bin, en_onnx, "--output_file", clean_text_for_tts(en_fallback)))
            } else {
                None
            }
        } else {
            find_bundled_piper()
                .zip(find_tts_voice(false))
                .map(|(en_bin, en_onnx)| ("piper-en", en_bin, en_onnx, "--output_file", cleaned.clone()))
        };

        // Priority 1: Bundled offline neural TTS (`piper-ta` for TA/Tanglish, `piper` 1.2 for EN).
        if let Some((engine_label, (piper_bin, piper_dir), voice_onnx, out_flag, text_owned)) =
            selected_engine
        {
            self.speaking.store(true, Ordering::Release);
            let slot_ref = Arc::clone(&self.active_child);
            let flag_ref = Arc::clone(&self.speaking);
            let gen_ref = Arc::clone(&self.gen);

            thread::spawn(move || {
                let tmp_wav =
                    std::env::temp_dir().join(format!("paradox-tts-{}.wav", uuid::Uuid::new_v4()));
                let _guard = TempWavGuard(tmp_wav.clone());

                let mut cmd = Command::new(&piper_bin);
                cmd.args([
                    "--model",
                    &voice_onnx.to_string_lossy(),
                    out_flag,
                    &tmp_wav.to_string_lossy(),
                ])
                .current_dir(&piper_dir)
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .stderr(Stdio::null());

                #[cfg(target_os = "windows")]
                cmd.creation_flags(CREATE_NO_WINDOW);

                #[cfg(not(target_os = "windows"))]
                {
                    let existing = std::env::var("LD_LIBRARY_PATH").unwrap_or_default();
                    let next = if existing.is_empty() {
                        piper_dir.to_string_lossy().into_owned()
                    } else {
                        format!("{}:{existing}", piper_dir.display())
                    };
                    cmd.env("LD_LIBRARY_PATH", next);
                }

                let mut piper_ok = false;
                let mut exit_code: Option<i32> = None;
                if let Ok(mut child) = cmd.spawn() {
                    if let Some(mut stdin) = child.stdin.take() {
                        let _ = stdin.write_all(text_owned.as_bytes());
                        let _ = stdin.flush();
                    }
                    let pid = child.id();
                    if let Ok(mut slot) = slot_ref.lock() {
                        *slot = Some(child);
                    }
                    loop {
                        if gen_ref.load(Ordering::Acquire) != my_gen {
                            return;
                        }
                        thread::sleep(Duration::from_millis(40));
                        let state = match slot_ref.lock() {
                            Ok(mut slot) => match slot.as_mut() {
                                Some(c) if c.id() == pid => match c.try_wait() {
                                    Ok(Some(st)) => {
                                        let _ = slot.take();
                                        Some((st.success(), st.code()))
                                    }
                                    Ok(None) => None,
                                    Err(_) => {
                                        let _ = slot.take();
                                        Some((false, None))
                                    }
                                },
                                _ => return,
                            },
                            Err(_) => return,
                        };
                        if let Some((ok, code)) = state {
                            exit_code = code;
                            let wav_len = fs::metadata(&tmp_wav).map(|m| m.len()).unwrap_or(0);
                            piper_ok = ok && wav_len > 44;
                            TraceLogger::new(default_log_dir()).record(
                                "voice_tts",
                                json!({
                                    "engine": engine_label,
                                    "lang_hint": lang_hint_owned,
                                    "want_tamil": want_tamil,
                                    "ok": piper_ok,
                                    "exit_code": exit_code,
                                    "wav_bytes": wav_len,
                                    "spoken_chars": text_owned.chars().count(),
                                    "fallback": !piper_ok,
                                }),
                            );
                            break;
                        }
                    }
                } else {
                    TraceLogger::new(default_log_dir()).record(
                        "voice_tts",
                        json!({
                            "engine": engine_label,
                            "lang_hint": lang_hint_owned,
                            "want_tamil": want_tamil,
                            "ok": false,
                            "exit_code": exit_code,
                            "wav_bytes": 0,
                            "spoken_chars": text_owned.chars().count(),
                            "fallback": true,
                        }),
                    );
                }

                if gen_ref.load(Ordering::Acquire) != my_gen {
                    return;
                }

                let play_child = if piper_ok {
                    spawn_wav_playback(&tmp_wav).ok()
                } else {
                    None
                };
                let active = play_child.or_else(|| spawn_os_fallback_tts(&text_owned).ok());
                let Some(child) = active else {
                    if gen_ref.load(Ordering::Acquire) == my_gen {
                        flag_ref.store(false, Ordering::Release);
                    }
                    return;
                };

                let pid = child.id();
                if let Ok(mut slot) = slot_ref.lock() {
                    *slot = Some(child);
                }
                loop {
                    thread::sleep(Duration::from_millis(60));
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
                        if gen_ref.load(Ordering::Acquire) == my_gen {
                            flag_ref.store(false, Ordering::Release);
                        }
                        return;
                    }
                }
            });
            return Ok(());
        }

        // Priority 2: Built-in zero-API OS TTS fallback (dev builds without bundled Piper).
        let child = spawn_os_fallback_tts(&cleaned)?;
        let pid = child.id();
        self.speaking.store(true, Ordering::Release);
        if let Ok(mut slot) = self.active_child.lock() {
            *slot = Some(child);
        }
        let slot_ref = Arc::clone(&self.active_child);
        let flag_ref = Arc::clone(&self.speaking);
        let gen_ref = Arc::clone(&self.gen);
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
                if gen_ref.load(Ordering::Acquire) == my_gen {
                    flag_ref.store(false, Ordering::Release);
                }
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
    fn voice_stop_phrase_tamil_detection_and_tts_sanitizer() {
        assert!(is_voice_stop_phrase("Stop!"));
        assert!(is_voice_stop_phrase("paradox stop."));
        assert!(is_voice_stop_phrase("cancel"));
        assert!(is_voice_stop_phrase("நிறுத்து"));
        assert!(is_voice_stop_phrase("போதும்!"));
        assert!(!is_voice_stop_phrase("stop playing and open chrome"));

        assert!(contains_tamil_script("வணக்கம் நண்பா"));
        assert!(!contains_tamil_script("Hello buddy"));

        let cleaned = clean_text_for_tts(
            "**Opened** `Apple Music` ✓ 😊🔥 https://example.com (fast=2 · expert=0)",
        );
        assert_eq!(cleaned, "Opened Apple Music");

        let st = detect_local_tts();
        assert!(!st.runtime.is_empty());
    }
}
