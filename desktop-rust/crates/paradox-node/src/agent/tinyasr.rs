//! On-device Telegram **TinyASR** manager (`dkaraush/tinyasr`, `TelegramMessenger/TinyASR`, Apache 2.0).
//!
//! Runs 100% locally with **zero cloud API keys** (~33-39 MiB INT4 Zipformer packs, 60-150x realtime CPU).
//! Falls back to built-in Windows `System.Speech.Recognition` when TinyASR is not yet installed.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use paradox_platform::command::run_command_with_timeout;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::config::default_vault_path;
use crate::error::NodeError;

const HF_BASE_URL: &str = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main/models";
const MIN_PACK_BYTES: u64 = 1_000_000;

/// Selectable Telegram TinyASR INT4 language pack.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TinyAsrPack {
    #[default]
    Auto,
    En,
    Ta,
}

impl TinyAsrPack {
    pub fn label(self) -> &'static str {
        match self {
            TinyAsrPack::Auto => "Auto (en / ta)",
            TinyAsrPack::En => "English (en-ru-uk · 33 MB)",
            TinyAsrPack::Ta => "Tamil + South Indian (ta-te-kn-ml · 39 MB)",
        }
    }

    pub fn resolve_model_id(self, lang_hint: &str) -> &'static str {
        match self {
            TinyAsrPack::En => "en",
            TinyAsrPack::Ta => "ta",
            TinyAsrPack::Auto => {
                let low = lang_hint.to_ascii_lowercase();
                if low.starts_with("ta")
                    || low.starts_with("te")
                    || low.starts_with("kn")
                    || low.starts_with("ml")
                {
                    "ta"
                } else {
                    "en"
                }
            }
        }
    }

    pub fn filename(self) -> &'static str {
        match self {
            TinyAsrPack::Ta => "ta-te-kn-ml.tzf.gz",
            TinyAsrPack::En | TinyAsrPack::Auto => "en-ru-uk.tzf.gz",
        }
    }

    pub fn raw_filename(self) -> &'static str {
        match self {
            TinyAsrPack::Ta => "ta-te-kn-ml.tzf",
            TinyAsrPack::En | TinyAsrPack::Auto => "en-ru-uk.tzf",
        }
    }

    pub fn download_url(self) -> String {
        format!("{HF_BASE_URL}/{}", self.filename())
    }
}

/// Detected local TinyASR installation & cached/bundled pack status.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TinyAsrStatus {
    pub installed: bool,
    pub bundled: bool,
    pub runtime: String, // "bundled:<path>" | "cli:<path>" | "python:<bin>" | "windows_sapi" | "none"
    pub en_pack_cached: bool,
    pub ta_pack_cached: bool,
    pub cache_dir: String,
}

fn exe_dir() -> Option<PathBuf> {
    std::env::current_exe().ok().and_then(|p| p.parent().map(Path::to_path_buf))
}

fn find_bundled_tinyasr() -> Option<PathBuf> {
    let dir = exe_dir()?;
    let bin = if cfg!(windows) {
        dir.join("paradox-tinyasr.exe")
    } else {
        dir.join("paradox-tinyasr")
    };
    if bin.is_file() {
        Some(bin)
    } else {
        None
    }
}

fn find_bundled_model_files(model_id: &str) -> Option<(PathBuf, PathBuf)> {
    let pack = if model_id == "ta" {
        TinyAsrPack::Ta
    } else {
        TinyAsrPack::En
    };
    let search_dirs = [
        exe_dir().map(|d| d.join("models").join("tinyasr")),
        Some(default_tinyasr_dir().join("models")),
    ];
    for maybe_dir in search_dirs.into_iter().flatten() {
        let model = maybe_dir.join(pack.raw_filename());
        let vad = maybe_dir.join("silero_vad.onnx");
        if model.is_file() && vad.is_file() {
            return Some((model, vad));
        }
    }
    None
}

pub fn default_tinyasr_dir() -> PathBuf {
    match default_vault_path().parent() {
        Some(dir) => dir.join("tinyasr"),
        None => PathBuf::from("tinyasr"),
    }
}

struct TempWavGuard(PathBuf);
impl Drop for TempWavGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn find_tinyasr_cli() -> Option<PathBuf> {
    if let Ok(out) = Command::new("tinyasr").arg("models").output() {
        if out.status.success() {
            return Some(PathBuf::from("tinyasr"));
        }
    }
    let home = std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)?;
    let candidates = [
        home.join(".local").join("bin").join("tinyasr.exe"),
        home.join(".local").join("bin").join("tinyasr"),
        home.join(".cargo").join("bin").join("tinyasr.exe"),
        home.join(".cargo").join("bin").join("tinyasr"),
    ];
    for c in candidates {
        if c.is_file() {
            return Some(c);
        }
    }
    None
}

fn find_python_with_tinyasr() -> Option<String> {
    let bins = if cfg!(windows) {
        ["python", "py", "python3"]
    } else {
        ["python3", "python", "python3.12"]
    };
    for bin in bins {
        if let Ok(out) = Command::new(bin)
            .args(["-c", "import tinyasr; print('ok')"])
            .output()
        {
            if out.status.success() && String::from_utf8_lossy(&out.stdout).contains("ok") {
                return Some(bin.to_string());
            }
        }
    }
    None
}

/// Parse JSON output (`{"text": "..."}`) or plain text stdout returned by `tinyasr transcribe`.
pub fn parse_tinyasr_output(stdout: &str) -> String {
    let trimmed = stdout.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    if let (Some(s), Some(e)) = (trimmed.find('{'), trimmed.rfind('}')) {
        if e > s {
            if let Ok(v) = serde_json::from_str::<Value>(&trimmed[s..=e]) {
                if let Some(t) = v.get("text").and_then(Value::as_str) {
                    return t.trim().to_string();
                }
            }
        }
    }
    trimmed.to_string()
}

/// Inspect local bundled/CLI/Python TinyASR runtime and downloaded INT4 model packs.
pub fn detect_tinyasr() -> TinyAsrStatus {
    let cache = default_tinyasr_dir();
    let models_dir = cache.join("models");
    let bundled_dir = exe_dir().map(|d| d.join("models").join("tinyasr"));

    let en_bundled = bundled_dir
        .as_ref()
        .map(|d| d.join(TinyAsrPack::En.raw_filename()).is_file() && d.join("silero_vad.onnx").is_file())
        .unwrap_or(false);
    let ta_bundled = bundled_dir
        .as_ref()
        .map(|d| d.join(TinyAsrPack::Ta.raw_filename()).is_file() && d.join("silero_vad.onnx").is_file())
        .unwrap_or(false);
    let en_cached = en_bundled
        || models_dir.join(TinyAsrPack::En.filename()).is_file()
        || models_dir.join(TinyAsrPack::En.raw_filename()).is_file();
    let ta_cached = ta_bundled
        || models_dir.join(TinyAsrPack::Ta.filename()).is_file()
        || models_dir.join(TinyAsrPack::Ta.raw_filename()).is_file();

    if let Some(bundled_bin) = find_bundled_tinyasr() {
        if en_bundled || ta_bundled || en_cached || ta_cached {
            return TinyAsrStatus {
                installed: true,
                bundled: true,
                runtime: format!("bundled:{}", bundled_bin.display()),
                en_pack_cached: en_cached,
                ta_pack_cached: ta_cached,
                cache_dir: bundled_dir
                    .unwrap_or_else(|| cache.clone())
                    .to_string_lossy()
                    .into_owned(),
            };
        }
    }
    if let Some(cli) = find_tinyasr_cli() {
        return TinyAsrStatus {
            installed: true,
            bundled: false,
            runtime: format!("cli:{}", cli.display()),
            en_pack_cached: en_cached,
            ta_pack_cached: ta_cached,
            cache_dir: cache.to_string_lossy().into_owned(),
        };
    }
    if let Some(py) = find_python_with_tinyasr() {
        return TinyAsrStatus {
            installed: true,
            bundled: false,
            runtime: format!("python:{py}"),
            en_pack_cached: en_cached,
            ta_pack_cached: ta_cached,
            cache_dir: cache.to_string_lossy().into_owned(),
        };
    }
    TinyAsrStatus {
        installed: false,
        bundled: false,
        runtime: if cfg!(windows) {
            "windows_sapi".into()
        } else {
            "none".into()
        },
        en_pack_cached: en_cached,
        ta_pack_cached: ta_cached,
        cache_dir: cache.to_string_lossy().into_owned(),
    }
}

/// Download a quantized INT4 TinyASR pack from Hugging Face directly into `<cache_dir>/models/`.
pub async fn download_tinyasr_pack(pack: TinyAsrPack) -> Result<PathBuf, NodeError> {
    let effective = if pack == TinyAsrPack::Auto {
        TinyAsrPack::En
    } else {
        pack
    };
    let models_dir = default_tinyasr_dir().join("models");
    fs::create_dir_all(&models_dir)
        .map_err(|e| NodeError::Config(format!("cannot create tinyasr cache dir: {e}")))?;
    let dest = models_dir.join(effective.filename());
    if dest.is_file() {
        if let Ok(m) = fs::metadata(&dest) {
            if m.len() >= MIN_PACK_BYTES {
                return Ok(dest);
            }
        }
    }

    let url = effective.download_url();
    let client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(10))
        .build()
        .map_err(|e| NodeError::Config(format!("HTTP init failed: {e}")))?;
    let resp = client
        .get(&url)
        .timeout(Duration::from_secs(120))
        .send()
        .await
        .map_err(|e| NodeError::Config(format!("TinyASR pack download failed: {e}")))?;
    if !resp.status().is_success() {
        return Err(NodeError::Config(format!(
            "TinyASR download HTTP {} from {url}",
            resp.status().as_u16()
        )));
    }
    let bytes = resp
        .bytes()
        .await
        .map_err(|e| NodeError::Config(format!("TinyASR download body error: {e}")))?;
    if (bytes.len() as u64) < MIN_PACK_BYTES {
        return Err(NodeError::Config(format!(
            "Downloaded TinyASR pack looks truncated ({} B)",
            bytes.len()
        )));
    }
    let tmp = models_dir.join(format!("{}.part", effective.filename()));
    let mut f = fs::File::create(&tmp)
        .map_err(|e| NodeError::Config(format!("cannot write temp pack: {e}")))?;
    f.write_all(&bytes)
        .map_err(|e| NodeError::Config(format!("cannot flush temp pack: {e}")))?;
    let _ = fs::rename(&tmp, &dest);
    Ok(dest)
}

/// One-click install of the `tinyasr` wheel (via `uv` or `pip --only-binary=:all:`)
/// plus download of the selected Hugging Face INT4 `.tzf.gz` pack.
pub async fn install_tinyasr_offline(pack: TinyAsrPack) -> Result<TinyAsrStatus, NodeError> {
    let pack_res = download_tinyasr_pack(pack).await?;
    let _ = pack_res;

    if find_tinyasr_cli().is_none() && find_python_with_tinyasr().is_none() {
        let installed_ok = tokio::task::spawn_blocking(|| {
            if let Ok(out) = run_command_with_timeout(
                "uv",
                &["tool", "install", "--python", "3.12", "--no-build", "tinyasr"],
                60_000,
            ) {
                if out.exit_code == 0 {
                    return Ok(());
                }
            }
            let py = if cfg!(windows) { "python" } else { "python3" };
            match run_command_with_timeout(
                py,
                &["-m", "pip", "install", "--only-binary=:all:", "tinyasr"],
                60_000,
            ) {
                Ok(out) if out.exit_code == 0 => Ok(()),
                Ok(out) => Err(format!(
                    "pip/uv install failed (exit {}): {}",
                    out.exit_code,
                    out.stderr.chars().take(240).collect::<String>()
                )),
                Err(e) => Err(format!("could not invoke uv or pip: {e}")),
            }
        })
        .await
        .map_err(|e| NodeError::Config(format!("TinyASR install task failed: {e}")))?;

        if let Err(err) = installed_ok {
            return Err(NodeError::Config(err));
        }
    }

    Ok(detect_tinyasr())
}

fn transcribe_windows_sapi_offline(wav_path: &Path) -> Result<String, NodeError> {
    #[cfg(target_os = "windows")]
    {
        let p = wav_path.to_string_lossy().replace('\'', "''");
        let script = format!(
            "Add-Type -AssemblyName System.Speech; \
             $r = New-Object System.Speech.Recognition.SpeechRecognitionEngine; \
             $r.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); \
             $r.SetInputToWaveFile('{p}'); \
             $res = $r.Recognize(); \
             if ($res) {{ Write-Output $res.Text }}"
        );
        let out = run_command_with_timeout(
            "powershell.exe",
            &["-NoProfile", "-NonInteractive", "-Command", &script],
            12_000,
        )
        .map_err(|e| NodeError::Config(format!("Windows Speech fallback failed: {e}")))?;
        if out.timed_out {
            return Err(NodeError::Config("Windows offline speech timed out".into()));
        }
        if out.exit_code != 0 {
            return Err(NodeError::Config(format!(
                "Windows offline speech unavailable: {}",
                out.stderr.chars().take(160).collect::<String>()
            )));
        }
        Ok(out.stdout.trim().to_string())
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = wav_path;
        Err(NodeError::Config(
            "Telegram TinyASR is not installed yet — click 'Install TinyASR' in Models (no API key needed).".into(),
        ))
    }
}

/// Transcribe PCM16 WAV bytes **100% locally** using Telegram TinyASR (zero cloud API key!).
/// Falls back to built-in Windows `System.Speech.Recognition` if TinyASR isn't installed yet.
pub async fn transcribe_wav_local(
    wav_bytes: &[u8],
    lang_hint: &str,
    pack: TinyAsrPack,
) -> Result<String, NodeError> {
    if wav_bytes.is_empty() {
        return Ok(String::new());
    }
    let wav_vec = wav_bytes.to_vec();
    let lang = lang_hint.to_string();
    let model_id = pack.resolve_model_id(&lang);

    tokio::task::spawn_blocking(move || {
        let tmp_path = std::env::temp_dir().join(format!("paradox-stt-{}.wav", uuid::Uuid::new_v4()));
        fs::write(&tmp_path, &wav_vec)
            .map_err(|e| NodeError::Config(format!("cannot stage temp wav: {e}")))?;
        let _cleanup = TempWavGuard(tmp_path.clone());
        let tmp_str = tmp_path.to_string_lossy().into_owned();

        // 0. Bundled standalone zero-dependency Rust `paradox-tinyasr(.exe)` shipped inside the desktop package.
        if let Some(bundled_bin) = find_bundled_tinyasr() {
            if let Some((model_path, vad_path)) = find_bundled_model_files(model_id)
                .or_else(|| find_bundled_model_files("en"))
            {
                let bin_s = bundled_bin.to_string_lossy().into_owned();
                let model_s = model_path.to_string_lossy().into_owned();
                let vad_s = vad_path.to_string_lossy().into_owned();
                let eff_lang = if model_s.contains("ta-te-kn-ml") { "ta" } else { "en" };
                let out = run_command_with_timeout(
                    &bin_s,
                    &[
                        "transcribe",
                        &tmp_str,
                        "--model-file",
                        &model_s,
                        "--vad",
                        &vad_s,
                        "--lang",
                        eff_lang,
                        "--json",
                    ],
                    25_000,
                )
                .map_err(|e| NodeError::Config(format!("Bundled TinyASR error: {e}")))?;
                if out.exit_code == 0 && !out.timed_out {
                    return Ok(parse_tinyasr_output(&out.stdout));
                }
                return Err(NodeError::Config(format!(
                    "Bundled TinyASR failed (exit {}): {}",
                    out.exit_code,
                    out.stderr.chars().take(180).collect::<String>()
                )));
            }
        }

        // 1. Primary fallback: external `tinyasr` CLI on PATH (`tinyasr transcribe <wav> --model en|ta --json`)
        if let Some(cli) = find_tinyasr_cli() {
            let cli_s = cli.to_string_lossy().into_owned();
            let out = run_command_with_timeout(
                &cli_s,
                &["transcribe", &tmp_str, "--model", model_id, "--json"],
                25_000,
            )
            .map_err(|e| NodeError::Config(format!("TinyASR CLI error: {e}")))?;
            if out.exit_code == 0 && !out.timed_out {
                return Ok(parse_tinyasr_output(&out.stdout));
            }
            return Err(NodeError::Config(format!(
                "TinyASR transcribe failed (exit {}): {}",
                out.exit_code,
                out.stderr.chars().take(180).collect::<String>()
            )));
        }

        // 2. Secondary: Telegram TinyASR Python API (`from tinyasr import Model`)
        if let Some(py) = find_python_with_tinyasr() {
            let snippet = "import json, sys; from tinyasr import Model; m = Model(sys.argv[2], threads=2); r = m.transcribe(sys.argv[1], language=sys.argv[2]); print(json.dumps({'text': r.text}))";
            let out = run_command_with_timeout(&py, &["-c", snippet, &tmp_str, model_id], 25_000)
                .map_err(|e| NodeError::Config(format!("TinyASR python error: {e}")))?;
            if out.exit_code == 0 && !out.timed_out {
                return Ok(parse_tinyasr_output(&out.stdout));
            }
            return Err(NodeError::Config(format!(
                "TinyASR python transcribe failed: {}",
                out.stderr.chars().take(180).collect::<String>()
            )));
        }

        // 3. Zero-API Offline Fallback: built-in Windows SAPI DictationGrammar (no download / no key)
        transcribe_windows_sapi_offline(&tmp_path)
    })
    .await
    .map_err(|e| NodeError::Config(format!("local STT worker failed: {e}")))?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tinyasr_pack_resolves_english_and_tamil_urls() {
        assert_eq!(TinyAsrPack::Auto.resolve_model_id("en-IN"), "en");
        assert_eq!(TinyAsrPack::Auto.resolve_model_id("ta-IN"), "ta");
        assert_eq!(TinyAsrPack::Ta.resolve_model_id("en-US"), "ta");
        assert!(TinyAsrPack::En.download_url().ends_with("models/en-ru-uk.tzf.gz"));
        assert!(TinyAsrPack::Ta.download_url().ends_with("models/ta-te-kn-ml.tzf.gz"));
    }

    #[test]
    fn parse_tinyasr_output_handles_json_and_plain_text() {
        assert_eq!(
            parse_tinyasr_output("{\"text\": \"open apple music\", \"language\": \"en\"}"),
            "open apple music"
        );
        assert_eq!(parse_tinyasr_output("  increase volume  \n"), "increase volume");
        assert_eq!(parse_tinyasr_output("   "), "");
    }
}
