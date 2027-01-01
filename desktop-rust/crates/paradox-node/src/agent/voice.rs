//! Local-first Voice STT (Gemini `inline_data` WAV / OpenAI multipart Whisper) & native OS TTS.

use std::io::Write;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use reqwest::header::{AUTHORIZATION, CONTENT_TYPE, USER_AGENT};
use serde_json::{json, Value};

use crate::agent::model_vault::{validate_model_url, ModelEndpointConfig, ModelVaultConfig, ProviderKind};
use crate::error::NodeError;

const MAX_TTS_CHARS: usize = 420;
const STT_TIMEOUT: Duration = Duration::from_secs(20);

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

/// Pure-Rust `multipart/form-data` payload builder for `/audio/transcriptions` (no extra reqwest feature).
pub fn build_openai_audio_multipart(
    boundary: &str,
    wav_bytes: &[u8],
    model: &str,
    lang: &str,
) -> Vec<u8> {
    let mut body = Vec::with_capacity(wav_bytes.len() + 512);
    let _ = write!(
        body,
        "--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n"
    );
    let short_lang = lang.split('-').next().unwrap_or("").trim();
    if !short_lang.is_empty() && short_lang.len() <= 3 {
        let _ = write!(
            body,
            "--{boundary}\r\nContent-Disposition: form-data; name=\"language\"\r\n\r\n{short_lang}\r\n"
        );
    }
    let _ = write!(
        body,
        "--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\nContent-Type: audio/wav\r\n\r\n"
    );
    body.extend_from_slice(wav_bytes);
    let _ = write!(body, "\r\n--{boundary}--\r\n");
    body
}

async fn transcribe_gemini(
    cfg: &ModelEndpointConfig,
    wav_bytes: &[u8],
    lang: &str,
) -> Result<String, NodeError> {
    let base = if cfg.base_url.trim().is_empty() {
        ProviderKind::Gemini.default_base_url()
    } else {
        cfg.base_url.trim()
    };
    let clean = validate_model_url(base)?;
    let model = cfg.model.trim().trim_start_matches("models/");
    let key = cfg.api_key.trim();
    if key.is_empty() {
        return Err(NodeError::Config("Gemini API key missing for STT".into()));
    }
    let url = format!("{clean}/v1beta/models/{model}:generateContent?key={key}");
    let b64 = STANDARD.encode(wav_bytes);
    let prompt = format!(
        "Transcribe the spoken audio verbatim (language hint: {lang}). \
         Reply ONLY with the exact spoken words. If there is no intelligible speech, reply exactly EMPTY."
    );
    let payload = json!({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "audio/wav", "data": b64}}
            ]
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256}
    });
    let client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(6))
        .build()
        .map_err(|e| NodeError::Config(format!("STT HTTP init failed: {e}")))?;
    let resp = client
        .post(&url)
        .header(CONTENT_TYPE, "application/json")
        .json(&payload)
        .timeout(STT_TIMEOUT)
        .send()
        .await
        .map_err(|e| NodeError::Config(format!("Gemini STT failed: {e}")))?;
    let status = resp.status();
    let body = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        let snippet: String = body.chars().take(180).collect();
        return Err(NodeError::Config(format!(
            "Gemini STT HTTP {}: {}",
            status.as_u16(),
            snippet
        )));
    }
    let parsed: Value = serde_json::from_str(&body)
        .map_err(|e| NodeError::Config(format!("Gemini STT invalid JSON: {e}")))?;
    let text = parsed["candidates"][0]["content"]["parts"][0]["text"]
        .as_str()
        .unwrap_or("")
        .trim()
        .to_string();
    if text.eq_ignore_ascii_case("EMPTY") || text.eq_ignore_ascii_case("[empty]") {
        Ok(String::new())
    } else {
        Ok(text)
    }
}

async fn transcribe_openai_whisper(
    cfg: &ModelEndpointConfig,
    wav_bytes: &[u8],
    lang: &str,
) -> Result<String, NodeError> {
    let base = validate_model_url(&cfg.base_url)?;
    let url = if base.ends_with("/audio/transcriptions") {
        base
    } else if let Some(prefix) = base.strip_suffix("/chat/completions") {
        format!("{prefix}/audio/transcriptions")
    } else if base.ends_with("/v1") {
        format!("{base}/audio/transcriptions")
    } else {
        format!("{base}/v1/audio/transcriptions")
    };
    let boundary = format!("paradox-stt-{}", uuid::Uuid::new_v4().simple());
    let body = build_openai_audio_multipart(&boundary, wav_bytes, "whisper-1", lang);
    let client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(6))
        .build()
        .map_err(|e| NodeError::Config(format!("STT HTTP init failed: {e}")))?;
    let mut req = client
        .post(&url)
        .header(
            CONTENT_TYPE,
            format!("multipart/form-data; boundary={boundary}"),
        )
        .header(USER_AGENT, "paradox-desktop/0.2")
        .header("Bypass-Tunnel-Reminder", "true")
        .header("ngrok-skip-browser-warning", "true")
        .timeout(STT_TIMEOUT)
        .body(body);
    if !cfg.api_key.trim().is_empty() {
        req = req.header(AUTHORIZATION, format!("Bearer {}", cfg.api_key.trim()));
    }
    let resp = req
        .send()
        .await
        .map_err(|e| NodeError::Config(format!("Whisper STT failed: {e}")))?;
    let status = resp.status();
    let text_body = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        let snippet: String = text_body.chars().take(180).collect();
        return Err(NodeError::Config(format!(
            "Whisper STT HTTP {}: {}",
            status.as_u16(),
            snippet
        )));
    }
    let parsed: Value = serde_json::from_str(&text_body)
        .map_err(|e| NodeError::Config(format!("Whisper STT invalid JSON: {e}")))?;
    Ok(parsed["text"].as_str().unwrap_or("").trim().to_string())
}

/// Transcribe PCM16 WAV bytes locally using the user's encrypted `ModelVaultConfig`.
/// Prefers Gemini endpoints first (native `audio/wav`, great `en-IN`/Tamil/Tanglish accuracy),
/// then falls back to any configured OpenAI-compatible `/audio/transcriptions` endpoint.
pub async fn transcribe_wav_from_vault(
    vault: &ModelVaultConfig,
    wav_bytes: &[u8],
    lang: &str,
) -> Result<String, NodeError> {
    if wav_bytes.is_empty() {
        return Ok(String::new());
    }
    let mut all: Vec<&ModelEndpointConfig> = Vec::new();
    if let Some(exp) = vault.expert.as_ref() {
        if exp.is_configured() {
            all.push(exp);
        }
    }
    if let Some(fb) = vault.fallback.as_ref() {
        if fb.is_configured() {
            all.push(fb);
        }
    }
    if vault.fast.is_configured() {
        all.push(&vault.fast);
    }

    let mut errors = Vec::new();
    // Pass 1: Gemini endpoints (best direct WAV support with zero extra API keys).
    for cfg in all.iter().copied().filter(|c| c.kind == ProviderKind::Gemini) {
        match transcribe_gemini(cfg, wav_bytes, lang).await {
            Ok(txt) => return Ok(txt),
            Err(e) => errors.push(format!("{}: {e}", cfg.id)),
        }
    }
    // Pass 2: OpenAI-compatible Whisper endpoints.
    for cfg in all
        .iter()
        .copied()
        .filter(|c| c.kind == ProviderKind::OpenAiCompat)
    {
        match transcribe_openai_whisper(cfg, wav_bytes, lang).await {
            Ok(txt) => return Ok(txt),
            Err(e) => errors.push(format!("{}: {e}", cfg.id)),
        }
    }

    if errors.is_empty() {
        Err(NodeError::Config(
            "Local STT needs a Gemini or OpenAI-compatible key in the Models tab.".into(),
        ))
    } else {
        Err(NodeError::Config(format!(
            "Local STT failed: {}",
            errors.join(" | ")
        )))
    }
}

/// Native cancellable OS TTS player (Windows `System.Speech`, Linux `spd-say`/`espeak-ng`).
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

    #[test]
    fn openai_audio_multipart_contains_fields_and_wav_payload() {
        let wav = b"RIFF1234WAVE";
        let body = build_openai_audio_multipart("b123", wav, "whisper-1", "en-IN");
        let text = String::from_utf8_lossy(&body);
        assert!(text.contains("--b123\r\n"));
        assert!(text.contains("name=\"model\"\r\n\r\nwhisper-1"));
        assert!(text.contains("name=\"language\"\r\n\r\nen"));
        assert!(text.contains("filename=\"speech.wav\""));
        assert!(body.windows(wav.len()).any(|w| w == wav));
        assert!(text.ends_with("--b123--\r\n"));
    }
}
