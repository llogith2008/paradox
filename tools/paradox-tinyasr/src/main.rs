//! Minimal standalone zero-dependency CLI wrapper around `dkaraush/tinyasr`.
//!
//! Usage:
//!   paradox-tinyasr models
//!   paradox-tinyasr transcribe <wav_path> --model-file <model.tzf> --vad <silero_vad.onnx> --lang <en|ta> [--threads 2] [--json]

use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::ExitCode;

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out
}

fn read_u16_le(b: &[u8], off: usize) -> Result<u16, String> {
    let slice: [u8; 2] = b
        .get(off..off + 2)
        .ok_or("truncated WAV header")?
        .try_into()
        .map_err(|_| "truncated WAV header")?;
    Ok(u16::from_le_bytes(slice))
}

fn read_u32_le(b: &[u8], off: usize) -> Result<u32, String> {
    let slice: [u8; 4] = b
        .get(off..off + 4)
        .ok_or("truncated WAV header")?
        .try_into()
        .map_err(|_| "truncated WAV header")?;
    Ok(u32::from_le_bytes(slice))
}

fn decode_wav_mono_16k(bytes: &[u8]) -> Result<Vec<f32>, String> {
    if bytes.len() < 12 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("invalid WAV: missing RIFF/WAVE header".into());
    }

    let mut fmt_audio: Option<(u16, u16, u32, u16)> = None;
    let mut data_slice: Option<&[u8]> = None;

    let mut off = 12usize;
    while off + 8 <= bytes.len() {
        let id = &bytes[off..off + 4];
        let size = read_u32_le(bytes, off + 4)? as usize;
        let start = off + 8;
        let end = start.saturating_add(size).min(bytes.len());
        if id == b"fmt " && end - start >= 16 {
            let format = read_u16_le(bytes, start)?;
            let channels = read_u16_le(bytes, start + 2)?;
            let sample_rate = read_u32_le(bytes, start + 4)?;
            let bits = read_u16_le(bytes, start + 14)?;
            fmt_audio = Some((format, channels, sample_rate, bits));
        } else if id == b"data" {
            data_slice = Some(&bytes[start..end]);
            break;
        }
        // WAV chunks are padded to even byte boundaries.
        off = start.saturating_add(size).saturating_add(size & 1);
    }

    let (format, channels, sample_rate, bits) =
        fmt_audio.ok_or("invalid WAV: missing fmt chunk")?;
    let data = data_slice.ok_or("invalid WAV: missing data chunk")?;
    if channels == 0 || sample_rate == 0 {
        return Err("invalid WAV: zero channels or sample rate".into());
    }

    let ch = channels as usize;
    let mono: Vec<f32> = match (format, bits) {
        (1, 16) => {
            let frame_bytes = ch * 2;
            let frames = data.len() / frame_bytes;
            let mut out = Vec::with_capacity(frames);
            for f in 0..frames {
                let mut sum = 0.0f32;
                for c in 0..ch {
                    let i = f * frame_bytes + c * 2;
                    let s = i16::from_le_bytes([data[i], data[i + 1]]) as f32 / 32768.0;
                    sum += s;
                }
                out.push((sum / ch as f32).clamp(-1.0, 1.0));
            }
            out
        }
        (3, 32) => {
            let frame_bytes = ch * 4;
            let frames = data.len() / frame_bytes;
            let mut out = Vec::with_capacity(frames);
            for f in 0..frames {
                let mut sum = 0.0f32;
                for c in 0..ch {
                    let i = f * frame_bytes + c * 4;
                    let s = f32::from_le_bytes([data[i], data[i + 1], data[i + 2], data[i + 3]]);
                    sum += if s.is_finite() { s } else { 0.0 };
                }
                out.push((sum / ch as f32).clamp(-1.0, 1.0));
            }
            out
        }
        _ => {
            return Err(format!(
                "unsupported WAV format={format} bits={bits} (expected PCM16 or float32)"
            ));
        }
    };

    if mono.is_empty() || sample_rate == tinyasr::SAMPLE_RATE {
        return Ok(mono);
    }

    let ratio = sample_rate as f64 / tinyasr::SAMPLE_RATE as f64;
    let out_len = ((mono.len() as f64) / ratio).round().max(1.0) as usize;
    let mut resampled = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let src_pos = (i as f64) * ratio;
        let idx = src_pos.floor() as usize;
        let frac = (src_pos - idx as f64) as f32;
        let a = mono[idx.min(mono.len() - 1)];
        let b = mono[(idx + 1).min(mono.len() - 1)];
        resampled.push(a + (b - a) * frac);
    }
    Ok(resampled)
}

fn run() -> Result<(), String> {
    let args: Vec<String> = env::args().collect();
    if args.len() < 2 {
        return Err("usage: paradox-tinyasr <models|transcribe> ...".into());
    }
    match args[1].as_str() {
        "models" => {
            println!("{{\"ok\":true,\"version\":{}}}", tinyasr::version());
            Ok(())
        }
        "transcribe" => {
            if args.len() < 3 {
                return Err("missing WAV path".into());
            }
            let wav_path = PathBuf::from(&args[2]);
            let mut model_file: Option<PathBuf> = None;
            let mut vad_file: Option<PathBuf> = None;
            let mut lang = String::from("en");
            let mut threads = 2usize;
            let mut json_mode = false;

            let mut i = 3usize;
            while i < args.len() {
                match args[i].as_str() {
                    "--model-file" | "--model" => {
                        i += 1;
                        let val = args.get(i).ok_or("missing value for --model-file")?;
                        model_file = Some(PathBuf::from(val));
                    }
                    "--vad" => {
                        i += 1;
                        let val = args.get(i).ok_or("missing value for --vad")?;
                        vad_file = Some(PathBuf::from(val));
                    }
                    "--lang" => {
                        i += 1;
                        let val = args.get(i).ok_or("missing value for --lang")?;
                        lang = val.clone();
                    }
                    "--threads" => {
                        i += 1;
                        let val = args.get(i).ok_or("missing value for --threads")?;
                        threads = val.parse::<usize>().unwrap_or(2).clamp(1, 8);
                    }
                    "--json" => json_mode = true,
                    other => return Err(format!("unknown flag: {other}")),
                }
                i += 1;
            }

            let asr_path = model_file.ok_or("missing --model-file <model.tzf>")?;
            let vad_path = vad_file.ok_or("missing --vad <silero_vad.onnx>")?;
            let wav_bytes =
                fs::read(&wav_path).map_err(|e| format!("failed reading WAV {}: {e}", wav_path.display()))?;
            let samples = decode_wav_mono_16k(&wav_bytes)?;

            let mut models = tinyasr::Models::load_file(&asr_path, &vad_path)
                .map_err(|e| format!("failed loading tinyasr models: {e}"))?;
            models.set_threads(threads);

            let mut tr = tinyasr::Transcription::new(&models, &lang, tinyasr::DEFAULT_BEAM)?;
            if !samples.is_empty() {
                tr.push(&samples);
            }
            tr.finish();

            let mut text = String::new();
            for words in tr {
                for w in words {
                    if !text.is_empty() && !w.join {
                        text.push(' ');
                    }
                    text.push_str(&w.text);
                }
            }
            let text = text.trim().to_string();
            if json_mode {
                println!(
                    "{{\"text\":\"{}\",\"language\":\"{}\"}}",
                    json_escape(&text),
                    json_escape(&lang)
                );
            } else {
                println!("{text}");
            }
            Ok(())
        }
        other => Err(format!("unknown subcommand: {other}")),
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("{msg}");
            ExitCode::FAILURE
        }
    }
}
