//! Pure-Rust, zero-C-header voice audio capture, WAV PCM16 codec, energy VAD, and playback.
//!
//! - Windows: Win32 `winmm` (`waveInOpen` / `PlaySoundW`) via `windows-sys`.
//! - Linux: subprocesses (`pw-record`/`parecord`/`arecord` and `pw-play`/`paplay`/`aplay`).

use crate::PlatformError;

/// Default mono recording sample rate (16 kHz, matching Whisper/STT pipelines).
pub const SAMPLE_RATE: u32 = 16_000;

/// Maximum recording duration enforced on both platforms (30 seconds).
const MAX_RECORD_SECONDS: usize = 30;
/// Maximum mono PCM16 sample count retained in memory (30s * 16kHz = 480,000 samples).
const MAX_RECORD_SAMPLES: usize = SAMPLE_RATE as usize * MAX_RECORD_SECONDS;
/// Maximum accepted WAV payload size when decoding (64 MiB).
const MAX_WAV_BYTES: usize = 64 * 1024 * 1024;
/// Noise floor returned for empty or silent buffers (dBFS).
const SILENCE_FLOOR_DBFS: f32 = -96.0;
/// Default RMS energy threshold for hands-free utterance detection (dBFS).
/// `-38.0` matches typical built-in laptop array mics without requiring raised voice.
pub const DEFAULT_VAD_SPEECH_DBFS: f32 = -38.0;
/// Softer RMS threshold used when trimming captured clip edges so word starts/ends stay intact.
pub const DEFAULT_VAD_TRIM_DBFS: f32 = -42.0;
/// Minimum sustained speech required before trailing silence can end an utterance (ms).
pub const DEFAULT_VAD_MIN_SPEECH_MS: u32 = 200;
/// Trailing silence duration that marks a hands-free utterance complete (ms).
pub const DEFAULT_VAD_TRAILING_SILENCE_MS: u32 = 1300;
/// Brief dip tolerance before an under-threshold impulse resets (ms).
const VAD_SHORT_GAP_RESET_MS: u32 = 200;

/// Stateful energy-based utterance endpoint detector fed chunk RMS values.
#[derive(Debug, Clone)]
pub struct VadTracker {
    threshold_dbfs: f32,
    min_speech_ms: u32,
    trailing_silence_limit_ms: u32,
    last_rms_dbfs: f32,
    speech_ms: u32,
    trailing_silence_ms: u32,
    utterance_ready: bool,
}

impl VadTracker {
    pub fn new(threshold_dbfs: f32, min_speech_ms: u32, trailing_silence_limit_ms: u32) -> Self {
        Self {
            threshold_dbfs,
            min_speech_ms,
            trailing_silence_limit_ms,
            last_rms_dbfs: SILENCE_FLOOR_DBFS,
            speech_ms: 0,
            trailing_silence_ms: 0,
            utterance_ready: false,
        }
    }

    /// Feed one chunk's RMS energy and duration in milliseconds; returns `true` when ready.
    pub fn push_chunk_rms(&mut self, rms_dbfs: f32, chunk_ms: u32) -> bool {
        self.last_rms_dbfs = if rms_dbfs.is_finite() {
            rms_dbfs.clamp(SILENCE_FLOOR_DBFS, 0.0)
        } else {
            SILENCE_FLOOR_DBFS
        };
        if self.utterance_ready {
            return true;
        }
        if !self.threshold_dbfs.is_nan()
            && rms_dbfs.is_finite()
            && rms_dbfs >= self.threshold_dbfs
        {
            self.speech_ms = self.speech_ms.saturating_add(chunk_ms);
            self.trailing_silence_ms = 0;
        } else if self.speech_ms >= self.min_speech_ms {
            self.trailing_silence_ms = self.trailing_silence_ms.saturating_add(chunk_ms);
            if self.trailing_silence_ms >= self.trailing_silence_limit_ms {
                self.utterance_ready = true;
            }
        } else if self.speech_ms > 0 {
            self.trailing_silence_ms = self.trailing_silence_ms.saturating_add(chunk_ms);
            if self.trailing_silence_ms >= VAD_SHORT_GAP_RESET_MS {
                self.speech_ms = 0;
                self.trailing_silence_ms = 0;
            }
        }
        self.utterance_ready
    }

    pub fn is_utterance_ready(&self) -> bool {
        self.utterance_ready
    }

    pub fn heard_speech(&self) -> bool {
        self.speech_ms >= self.min_speech_ms
    }

    pub fn last_rms_dbfs(&self) -> f32 {
        self.last_rms_dbfs
    }
}

impl Default for VadTracker {
    fn default() -> Self {
        Self::new(
            DEFAULT_VAD_SPEECH_DBFS,
            DEFAULT_VAD_MIN_SPEECH_MS,
            DEFAULT_VAD_TRAILING_SILENCE_MS,
        )
    }
}

/// Encode mono 16-bit signed linear PCM samples into a canonical 44-byte-header RIFF/WAVE payload.
pub fn encode_wav_pcm16(samples: &[i16], sample_rate: u32) -> Vec<u8> {
    let data_len = samples.len().saturating_mul(2);
    let data_len_u32 = data_len.min((u32::MAX - 36) as usize) as u32;
    let max_samples = (data_len_u32 / 2) as usize;
    let riff_size = 36u32.saturating_add(data_len_u32);
    let byte_rate = sample_rate.saturating_mul(2);

    let mut out = Vec::with_capacity(44 + data_len_u32 as usize);
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&riff_size.to_le_bytes());
    out.extend_from_slice(b"WAVE");

    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes()); // PCM
    out.extend_from_slice(&1u16.to_le_bytes()); // Mono
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&2u16.to_le_bytes()); // block_align = channels * 2
    out.extend_from_slice(&16u16.to_le_bytes()); // bits_per_sample

    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_len_u32.to_le_bytes());
    for &sample in &samples[..max_samples] {
        out.extend_from_slice(&sample.to_le_bytes());
    }
    out
}

/// Strictly decode a mono 16-bit signed PCM RIFF/WAVE payload into `(sample_rate, samples)`.
pub fn decode_wav_pcm16(wav: &[u8]) -> Result<(u32, Vec<i16>), PlatformError> {
    if wav.len() > MAX_WAV_BYTES {
        return Err(PlatformError::Audio(format!(
            "WAV payload exceeds max size ({MAX_WAV_BYTES} bytes)"
        )));
    }
    if wav.len() < 12 || &wav[0..4] != b"RIFF" || &wav[8..12] != b"WAVE" {
        return Err(PlatformError::Audio("invalid RIFF/WAVE header".into()));
    }

    let mut offset = 12usize;
    let mut sample_rate: Option<u32> = None;
    let mut data_slice: Option<&[u8]> = None;

    while offset < wav.len() {
        let header_end = offset
            .checked_add(8)
            .ok_or_else(|| PlatformError::Audio("WAV chunk offset overflow".into()))?;
        if header_end > wav.len() {
            return Err(PlatformError::Audio("truncated WAV chunk header".into()));
        }
        let chunk_id = &wav[offset..offset + 4];
        let chunk_size = u32::from_le_bytes([
            wav[offset + 4],
            wav[offset + 5],
            wav[offset + 6],
            wav[offset + 7],
        ]) as usize;
        let payload_end = header_end
            .checked_add(chunk_size)
            .ok_or_else(|| PlatformError::Audio("WAV chunk size overflow".into()))?;
        if payload_end > wav.len() {
            return Err(PlatformError::Audio("truncated WAV chunk payload".into()));
        }
        let payload = &wav[header_end..payload_end];

        if chunk_id == b"fmt " {
            if chunk_size < 16 {
                return Err(PlatformError::Audio("WAV fmt chunk too short".into()));
            }
            let audio_format = u16::from_le_bytes([payload[0], payload[1]]);
            let channels = u16::from_le_bytes([payload[2], payload[3]]);
            let rate = u32::from_le_bytes([payload[4], payload[5], payload[6], payload[7]]);
            let block_align = u16::from_le_bytes([payload[12], payload[13]]);
            let bits_per_sample = u16::from_le_bytes([payload[14], payload[15]]);

            if audio_format != 1 {
                return Err(PlatformError::Audio(format!(
                    "unsupported WAV audio format {audio_format} (expected PCM=1)"
                )));
            }
            if channels != 1 {
                return Err(PlatformError::Audio(format!(
                    "unsupported WAV channel count {channels} (expected mono=1)"
                )));
            }
            if bits_per_sample != 16 || block_align != 2 {
                return Err(PlatformError::Audio(format!(
                    "unsupported WAV sample width ({bits_per_sample}-bit, block_align={block_align})"
                )));
            }
            if rate == 0 {
                return Err(PlatformError::Audio("WAV sample rate must be > 0".into()));
            }
            sample_rate = Some(rate);
        } else if chunk_id == b"data" {
            if chunk_size % 2 != 0 {
                return Err(PlatformError::Audio(
                    "WAV data chunk has odd byte length for PCM16".into(),
                ));
            }
            data_slice = Some(payload);
        }

        // RIFF chunks are padded to even byte boundaries.
        let padded_size = chunk_size
            .checked_add(chunk_size & 1)
            .ok_or_else(|| PlatformError::Audio("WAV chunk padding overflow".into()))?;
        offset = header_end
            .checked_add(padded_size)
            .ok_or_else(|| PlatformError::Audio("WAV offset overflow".into()))?;
    }

    let rate = sample_rate.ok_or_else(|| PlatformError::Audio("WAV missing fmt chunk".into()))?;
    let data = data_slice.ok_or_else(|| PlatformError::Audio("WAV missing data chunk".into()))?;

    let mut samples = Vec::with_capacity(data.len() / 2);
    for pair in data.chunks_exact(2) {
        samples.push(i16::from_le_bytes([pair[0], pair[1]]));
    }
    Ok((rate, samples))
}

/// Compute root-mean-square loudness in dBFS (`[-96.0, 0.0]`).
pub fn compute_rms_dbfs(samples: &[i16]) -> f32 {
    if samples.is_empty() {
        return SILENCE_FLOOR_DBFS;
    }
    let sum_sq: f64 = samples
        .iter()
        .map(|&s| {
            let norm = (s as f64) / 32_768.0;
            norm * norm
        })
        .sum();
    let rms = (sum_sq / samples.len() as f64).sqrt();
    if rms <= 1e-12 {
        return SILENCE_FLOOR_DBFS;
    }
    (20.0 * rms.log10()).clamp(SILENCE_FLOOR_DBFS as f64, 0.0) as f32
}

/// Return `true` when `samples` is non-empty and its RMS energy meets or exceeds `threshold_dbfs`.
pub fn has_speech(samples: &[i16], threshold_dbfs: f32) -> bool {
    if samples.is_empty() || threshold_dbfs.is_nan() {
        return false;
    }
    compute_rms_dbfs(samples) >= threshold_dbfs
}

/// Trim leading/trailing silence using 100ms RMS windows while retaining `pad_ms` context.
/// Returns an empty slice when no 100ms window meets `threshold_dbfs`.
pub fn trim_silence_pcm16(
    samples: &[i16],
    sample_rate: u32,
    threshold_dbfs: f32,
    pad_ms: u32,
) -> &[i16] {
    if samples.is_empty() || sample_rate == 0 || threshold_dbfs.is_nan() {
        return &[];
    }
    let window = ((sample_rate as usize) / 10).max(1);
    let mut first_active: Option<usize> = None;
    let mut last_active_end: usize = 0;

    let mut offset = 0usize;
    while offset < samples.len() {
        let end = (offset + window).min(samples.len());
        if compute_rms_dbfs(&samples[offset..end]) >= threshold_dbfs {
            if first_active.is_none() {
                first_active = Some(offset);
            }
            last_active_end = end;
        }
        offset = end;
    }

    let Some(first) = first_active else {
        return &[];
    };
    let pad_samples = ((sample_rate as u64) * (pad_ms as u64) / 1000) as usize;
    let start = first.saturating_sub(pad_samples);
    let end = last_active_end.saturating_add(pad_samples).min(samples.len());
    &samples[start..end]
}

#[cfg(target_os = "windows")]
mod imp {
    use std::mem::size_of;
    use std::ptr;
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
    use std::sync::{Arc, Mutex};
    use std::thread::{self, JoinHandle};
    use std::time::{Duration, Instant};

    use windows_sys::Win32::Media::Audio::{
        waveInAddBuffer, waveInClose, waveInOpen, waveInPrepareHeader, waveInReset, waveInStart,
        waveInStop, waveInUnprepareHeader, PlaySoundW, CALLBACK_NULL, HWAVEIN, SND_ASYNC,
        SND_MEMORY, SND_NODEFAULT, SND_PURGE, WAVEFORMATEX, WAVEHDR, WAVE_FORMAT_PCM, WAVE_MAPPER,
        WHDR_DONE,
    };

    use super::{
        compute_rms_dbfs, decode_wav_pcm16, encode_wav_pcm16, VadTracker, MAX_RECORD_SAMPLES,
        SAMPLE_RATE, SILENCE_FLOOR_DBFS,
    };
    use crate::PlatformError;

    const MMSYSERR_NOERROR: u32 = 0;
    const NUM_BUFFERS: usize = 4;
    const CHUNK_SAMPLES: usize = (SAMPLE_RATE as usize) / 10; // 100ms
    const CHUNK_BYTES: usize = CHUNK_SAMPLES * 2;

    struct SendHwi(HWAVEIN);
    unsafe impl Send for SendHwi {}

    struct VadAtomics {
        last_rms_dbfs_bits: Arc<AtomicU32>,
        heard_speech: Arc<AtomicBool>,
        utterance_ready: Arc<AtomicBool>,
    }

    impl VadAtomics {
        fn new() -> Self {
            Self {
                last_rms_dbfs_bits: Arc::new(AtomicU32::new(SILENCE_FLOOR_DBFS.to_bits())),
                heard_speech: Arc::new(AtomicBool::new(false)),
                utterance_ready: Arc::new(AtomicBool::new(false)),
            }
        }

        fn clone_shared(&self) -> Self {
            Self {
                last_rms_dbfs_bits: Arc::clone(&self.last_rms_dbfs_bits),
                heard_speech: Arc::clone(&self.heard_speech),
                utterance_ready: Arc::clone(&self.utterance_ready),
            }
        }
    }

    struct RecorderInner {
        stop_flag: Arc<AtomicBool>,
        cancel_flag: Arc<AtomicBool>,
        vad: VadAtomics,
        started_at: Instant,
        worker: Option<JoinHandle<Result<Vec<i16>, PlatformError>>>,
    }

    /// Microphone recorder backed by Win32 `winmm` (`waveInOpen`), capped at 30 seconds.
    pub struct AudioRecorder {
        inner: Option<RecorderInner>,
    }

    impl AudioRecorder {
        pub fn supports_live_vad() -> bool {
            true
        }

        pub fn start() -> Result<Self, PlatformError> {
            let wfx = WAVEFORMATEX {
                wFormatTag: WAVE_FORMAT_PCM as u16,
                nChannels: 1,
                nSamplesPerSec: SAMPLE_RATE,
                nAvgBytesPerSec: SAMPLE_RATE * 2,
                nBlockAlign: 2,
                wBitsPerSample: 16,
                cbSize: 0,
            };

            let mut raw_hwi: HWAVEIN = ptr::null_mut();
            let open_rc =
                unsafe { waveInOpen(&mut raw_hwi, WAVE_MAPPER, &wfx, 0, 0, CALLBACK_NULL) };
            if open_rc != MMSYSERR_NOERROR || raw_hwi.is_null() {
                return Err(PlatformError::Audio(format!(
                    "waveInOpen failed (code={open_rc})"
                )));
            }

            let hwi = SendHwi(raw_hwi);
            let stop_flag = Arc::new(AtomicBool::new(false));
            let cancel_flag = Arc::new(AtomicBool::new(false));
            let vad = VadAtomics::new();
            let stop_worker = stop_flag.clone();
            let cancel_worker = cancel_flag.clone();
            let vad_worker = vad.clone_shared();
            let started_at = Instant::now();

            let (ready_tx, ready_rx) = std::sync::mpsc::channel::<Result<(), PlatformError>>();

            let worker = thread::spawn(move || {
                run_winmm_capture(hwi, stop_worker, cancel_worker, vad_worker, ready_tx)
            });

            match ready_rx.recv() {
                Ok(Ok(())) => Ok(Self {
                    inner: Some(RecorderInner {
                        stop_flag,
                        cancel_flag,
                        vad,
                        started_at,
                        worker: Some(worker),
                    }),
                }),
                Ok(Err(err)) => {
                    let _ = worker.join();
                    Err(err)
                }
                Err(_) => {
                    let _ = worker.join();
                    Err(PlatformError::Audio(
                        "waveIn worker terminated before starting".into(),
                    ))
                }
            }
        }

        pub fn is_utterance_ready(&self) -> bool {
            self.inner
                .as_ref()
                .map(|inner| inner.vad.utterance_ready.load(Ordering::Acquire))
                .unwrap_or(false)
        }

        pub fn heard_speech(&self) -> bool {
            self.inner
                .as_ref()
                .map(|inner| inner.vad.heard_speech.load(Ordering::Acquire))
                .unwrap_or(false)
        }

        #[allow(dead_code)]
        pub fn current_rms_dbfs(&self) -> f32 {
            self.inner
                .as_ref()
                .map(|inner| f32::from_bits(inner.vad.last_rms_dbfs_bits.load(Ordering::Acquire)))
                .unwrap_or(SILENCE_FLOOR_DBFS)
        }

        pub fn elapsed(&self) -> Duration {
            self.inner
                .as_ref()
                .map(|inner| inner.started_at.elapsed())
                .unwrap_or_default()
        }

        pub fn stop_and_encode_wav(mut self) -> Result<Vec<u8>, PlatformError> {
            let Some(mut inner) = self.inner.take() else {
                return Err(PlatformError::Audio("recorder already closed".into()));
            };
            inner.stop_flag.store(true, Ordering::Release);
            let samples = match inner.worker.take() {
                Some(handle) => handle
                    .join()
                    .map_err(|_| PlatformError::Audio("audio capture thread panicked".into()))??,
                None => Vec::new(),
            };
            Ok(encode_wav_pcm16(&samples, SAMPLE_RATE))
        }

        pub fn cancel(mut self) {
            if let Some(mut inner) = self.inner.take() {
                inner.cancel_flag.store(true, Ordering::Release);
                inner.stop_flag.store(true, Ordering::Release);
                if let Some(handle) = inner.worker.take() {
                    let _ = handle.join();
                }
            }
        }
    }

    impl Drop for AudioRecorder {
        fn drop(&mut self) {
            if let Some(mut inner) = self.inner.take() {
                inner.cancel_flag.store(true, Ordering::Release);
                inner.stop_flag.store(true, Ordering::Release);
                if let Some(handle) = inner.worker.take() {
                    let _ = handle.join();
                }
            }
        }
    }

    fn drain_done_buffer(hdr: &WAVEHDR, data: &[u8], out: &mut Vec<i16>) {
        // WAVEHDR is packed(1): copy scalar fields by value instead of taking references.
        let recorded = (hdr.dwBytesRecorded as usize).min(data.len());
        let usable = recorded - (recorded % 2);
        let remaining = MAX_RECORD_SAMPLES.saturating_sub(out.len());
        let to_take = (usable / 2).min(remaining);
        for pair in data[..to_take * 2].chunks_exact(2) {
            out.push(i16::from_le_bytes([pair[0], pair[1]]));
        }
    }

    fn run_winmm_capture(
        hwi: SendHwi,
        stop_flag: Arc<AtomicBool>,
        cancel_flag: Arc<AtomicBool>,
        vad: VadAtomics,
        ready_tx: std::sync::mpsc::Sender<Result<(), PlatformError>>,
    ) -> Result<Vec<i16>, PlatformError> {
        let hwi_handle = hwi.0;
        let mut buffers: Vec<Box<[u8]>> = (0..NUM_BUFFERS)
            .map(|_| vec![0u8; CHUNK_BYTES].into_boxed_slice())
            .collect();
        let mut headers: Vec<Box<WAVEHDR>> = buffers
            .iter_mut()
            .map(|buf| {
                Box::new(WAVEHDR {
                    lpData: buf.as_mut_ptr(),
                    dwBufferLength: buf.len() as u32,
                    dwBytesRecorded: 0,
                    dwUser: 0,
                    dwFlags: 0,
                    dwLoops: 0,
                    lpNext: ptr::null_mut(),
                    reserved: 0,
                })
            })
            .collect();

        let mut prepared_count = 0usize;
        for hdr in &mut headers {
            let rc = unsafe {
                waveInPrepareHeader(hwi_handle, hdr.as_mut(), size_of::<WAVEHDR>() as u32)
            };
            if rc != MMSYSERR_NOERROR {
                unsafe {
                    for h in headers.iter_mut().take(prepared_count) {
                        waveInUnprepareHeader(hwi_handle, h.as_mut(), size_of::<WAVEHDR>() as u32);
                    }
                    waveInClose(hwi_handle);
                }
                let err = PlatformError::Audio(format!("waveInPrepareHeader failed (code={rc})"));
                let _ = ready_tx.send(Err(PlatformError::Audio(err.to_string())));
                return Err(err);
            }
            prepared_count += 1;
        }

        for hdr in &mut headers {
            let rc =
                unsafe { waveInAddBuffer(hwi_handle, hdr.as_mut(), size_of::<WAVEHDR>() as u32) };
            if rc != MMSYSERR_NOERROR {
                unsafe {
                    waveInReset(hwi_handle);
                    for h in &mut headers {
                        waveInUnprepareHeader(hwi_handle, h.as_mut(), size_of::<WAVEHDR>() as u32);
                    }
                    waveInClose(hwi_handle);
                }
                let err = PlatformError::Audio(format!("waveInAddBuffer failed (code={rc})"));
                let _ = ready_tx.send(Err(PlatformError::Audio(err.to_string())));
                return Err(err);
            }
        }

        let start_rc = unsafe { waveInStart(hwi_handle) };
        if start_rc != MMSYSERR_NOERROR {
            unsafe {
                waveInReset(hwi_handle);
                for h in &mut headers {
                    waveInUnprepareHeader(hwi_handle, h.as_mut(), size_of::<WAVEHDR>() as u32);
                }
                waveInClose(hwi_handle);
            }
            let err = PlatformError::Audio(format!("waveInStart failed (code={start_rc})"));
            let _ = ready_tx.send(Err(PlatformError::Audio(err.to_string())));
            return Err(err);
        }

        let _ = ready_tx.send(Ok(()));

        let mut samples = Vec::new();
        let mut tracker = VadTracker::default();
        let mut next_idx = 0usize;

        while !stop_flag.load(Ordering::Acquire) && samples.len() < MAX_RECORD_SAMPLES {
            let mut made_progress = false;
            for _ in 0..NUM_BUFFERS {
                let flags = headers[next_idx].dwFlags;
                if (flags & WHDR_DONE) == 0 {
                    break;
                }
                made_progress = true;
                if !cancel_flag.load(Ordering::Acquire) {
                    let prev_len = samples.len();
                    drain_done_buffer(&headers[next_idx], &buffers[next_idx], &mut samples);
                    let chunk = &samples[prev_len..];
                    if !chunk.is_empty() {
                        let rms = compute_rms_dbfs(chunk);
                        let chunk_ms =
                            ((chunk.len() as u64 * 1000) / SAMPLE_RATE as u64).max(1) as u32;
                        let ready = tracker.push_chunk_rms(rms, chunk_ms);
                        vad.last_rms_dbfs_bits
                            .store(tracker.last_rms_dbfs().to_bits(), Ordering::Release);
                        vad.heard_speech
                            .store(tracker.heard_speech(), Ordering::Release);
                        if ready {
                            vad.utterance_ready.store(true, Ordering::Release);
                        }
                    }
                }
                if samples.len() >= MAX_RECORD_SAMPLES || stop_flag.load(Ordering::Acquire) {
                    next_idx = (next_idx + 1) % NUM_BUFFERS;
                    break;
                }
                headers[next_idx].dwBytesRecorded = 0;
                headers[next_idx].dwFlags = flags & !WHDR_DONE;
                let rc = unsafe {
                    waveInAddBuffer(
                        hwi_handle,
                        headers[next_idx].as_mut(),
                        size_of::<WAVEHDR>() as u32,
                    )
                };
                if rc != MMSYSERR_NOERROR {
                    stop_flag.store(true, Ordering::Release);
                    break;
                }
                next_idx = (next_idx + 1) % NUM_BUFFERS;
            }
            if !made_progress {
                thread::sleep(Duration::from_millis(10));
            }
        }

        unsafe {
            waveInStop(hwi_handle);
            waveInReset(hwi_handle);
        }

        if !cancel_flag.load(Ordering::Acquire) && samples.len() < MAX_RECORD_SAMPLES {
            for offset in 0..NUM_BUFFERS {
                let idx = (next_idx + offset) % NUM_BUFFERS;
                let flags = headers[idx].dwFlags;
                let rec = headers[idx].dwBytesRecorded;
                if (flags & WHDR_DONE) != 0 && rec > 0 {
                    drain_done_buffer(&headers[idx], &buffers[idx], &mut samples);
                    if samples.len() >= MAX_RECORD_SAMPLES {
                        break;
                    }
                }
            }
        }

        // Unprepare and close BEFORE dropping `headers` or `buffers`.
        unsafe {
            for hdr in &mut headers {
                waveInUnprepareHeader(hwi_handle, hdr.as_mut(), size_of::<WAVEHDR>() as u32);
            }
            waveInClose(hwi_handle);
        }

        Ok(samples)
    }

    struct PlaybackState {
        buffer: Option<Vec<u8>>,
        playing_until: Option<Instant>,
    }

    /// Async WAV player backed by Win32 `PlaySoundW` (`SND_MEMORY | SND_ASYNC | SND_NODEFAULT`).
    pub struct AudioPlayer {
        state: Arc<Mutex<PlaybackState>>,
    }

    impl AudioPlayer {
        pub fn new() -> Self {
            Self {
                state: Arc::new(Mutex::new(PlaybackState {
                    buffer: None,
                    playing_until: None,
                })),
            }
        }

        pub fn play_wav_async(&self, wav_bytes: Vec<u8>) -> Result<(), PlatformError> {
            let (sample_rate, samples) = decode_wav_pcm16(&wav_bytes)?;
            let duration = Duration::from_secs_f64(samples.len() as f64 / sample_rate as f64);

            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            // Stop any prior playback BEFORE freeing the previous memory buffer.
            unsafe {
                PlaySoundW(ptr::null(), ptr::null_mut(), SND_PURGE);
            }
            guard.buffer = Some(wav_bytes);
            guard.playing_until = None;

            let buf_ptr = guard
                .buffer
                .as_ref()
                .map(|b| b.as_ptr() as *const u16)
                .unwrap_or(ptr::null());
            let ok = unsafe {
                PlaySoundW(
                    buf_ptr,
                    ptr::null_mut(),
                    SND_MEMORY | SND_ASYNC | SND_NODEFAULT,
                )
            };
            if ok == 0 {
                guard.buffer = None;
                return Err(PlatformError::Audio("PlaySoundW failed".into()));
            }
            guard.playing_until = Some(Instant::now() + duration);
            Ok(())
        }

        pub fn stop(&self) {
            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            unsafe {
                PlaySoundW(ptr::null(), ptr::null_mut(), SND_PURGE);
            }
            guard.buffer = None;
            guard.playing_until = None;
        }

        pub fn is_playing(&self) -> bool {
            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            match guard.playing_until {
                Some(until) if Instant::now() < until => true,
                Some(_) => {
                    unsafe {
                        PlaySoundW(ptr::null(), ptr::null_mut(), SND_PURGE);
                    }
                    guard.playing_until = None;
                    guard.buffer = None;
                    false
                }
                None => false,
            }
        }
    }

    impl Default for AudioPlayer {
        fn default() -> Self {
            Self::new()
        }
    }

    impl Drop for AudioPlayer {
        fn drop(&mut self) {
            self.stop();
        }
    }
}

#[cfg(target_os = "linux")]
mod imp {
    use std::fs::{self, OpenOptions};
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    use std::path::PathBuf;
    use std::process::{Child, Command, Stdio};
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{Arc, Condvar, Mutex};
    use std::thread::{self, JoinHandle};
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

    use super::{
        decode_wav_pcm16, encode_wav_pcm16, MAX_RECORD_SAMPLES, MAX_RECORD_SECONDS, SAMPLE_RATE,
        SILENCE_FLOOR_DBFS,
    };
    use crate::PlatformError;

    static AUDIO_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

    struct TempAudioFile(PathBuf);

    impl TempAudioFile {
        fn create_empty(prefix: &str) -> Result<Self, PlatformError> {
            let seq = AUDIO_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
            let nanos = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let path = std::env::temp_dir().join(format!(
                "{prefix}_{}_{}_{}.wav",
                std::process::id(),
                nanos,
                seq
            ));
            OpenOptions::new()
                .create_new(true)
                .write(true)
                .mode(0o600)
                .open(&path)
                .map_err(|e| PlatformError::Audio(format!("failed creating temp audio file: {e}")))?;
            Ok(Self(path))
        }

        fn write_bytes(prefix: &str, bytes: &[u8]) -> Result<Self, PlatformError> {
            let tmp = Self::create_empty(prefix)?;
            let mut file = OpenOptions::new()
                .write(true)
                .truncate(true)
                .open(&tmp.0)
                .map_err(|e| PlatformError::Audio(format!("failed opening temp audio file: {e}")))?;
            file.write_all(bytes)
                .map_err(|e| PlatformError::Audio(format!("failed writing temp audio file: {e}")))?;
            file.flush()
                .map_err(|e| PlatformError::Audio(format!("failed flushing temp audio file: {e}")))?;
            Ok(tmp)
        }

        fn path_str(&self) -> Result<&str, PlatformError> {
            self.0
                .to_str()
                .ok_or_else(|| PlatformError::Audio("temp audio path is not UTF-8".into()))
        }
    }

    impl Drop for TempAudioFile {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
        }
    }

    fn send_sigterm(pid: u32) {
        let _ = Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }

    fn spawn_recorder(path_str: &str) -> Result<Child, PlatformError> {
        let rate_str = SAMPLE_RATE.to_string();
        let parecord_rate = format!("--rate={SAMPLE_RATE}");
        let max_secs_str = MAX_RECORD_SECONDS.to_string();
        let candidates: Vec<(&str, Vec<&str>)> = vec![
            (
                "pw-record",
                vec!["--rate", &rate_str, "--channels", "1", "--format", "s16", path_str],
            ),
            (
                "parecord",
                vec![
                    &parecord_rate,
                    "--channels=1",
                    "--format=s16le",
                    "--file-format=wav",
                    path_str,
                ],
            ),
            (
                "arecord",
                vec![
                    "-q",
                    "-f",
                    "S16_LE",
                    "-r",
                    &rate_str,
                    "-c",
                    "1",
                    "-d",
                    &max_secs_str,
                    "-t",
                    "wav",
                    path_str,
                ],
            ),
        ];

        for (bin, args) in candidates {
            match Command::new(bin)
                .args(&args)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
            {
                Ok(child) => return Ok(child),
                Err(err) if err.kind() == std::io::ErrorKind::NotFound => continue,
                Err(err) => {
                    return Err(PlatformError::Audio(format!(
                        "failed to start '{bin}': {err}"
                    )))
                }
            }
        }
        Err(PlatformError::Audio(
            "no audio recorder found (install pw-record, parecord, or arecord)".into(),
        ))
    }

    struct RecorderInner {
        child: Child,
        temp: TempAudioFile,
        started_at: Instant,
        cancel_watchdog: Arc<(Mutex<bool>, Condvar)>,
        watchdog: Option<JoinHandle<()>>,
    }

    /// Microphone recorder backed by `pw-record`, `parecord`, or `arecord` (max 30 seconds).
    pub struct AudioRecorder {
        inner: Option<RecorderInner>,
    }

    impl AudioRecorder {
        pub fn supports_live_vad() -> bool {
            false
        }

        pub fn start() -> Result<Self, PlatformError> {
            let temp = TempAudioFile::create_empty("paradox_rec")?;
            let path_str = temp.path_str()?;
            let child = spawn_recorder(path_str)?;
            let pid = child.id();
            let started_at = Instant::now();

            let cancel_watchdog = Arc::new((Mutex::new(false), Condvar::new()));
            let wd_signal = cancel_watchdog.clone();
            let watchdog = thread::spawn(move || {
                let (lock, cv) = &*wd_signal;
                let guard = lock.lock().unwrap_or_else(|e| e.into_inner());
                let (stopped, _) = cv
                    .wait_timeout_while(
                        guard,
                        Duration::from_secs(MAX_RECORD_SECONDS as u64),
                        |done| !*done,
                    )
                    .unwrap_or_else(|e| e.into_inner());
                if !*stopped {
                    send_sigterm(pid);
                }
            });

            Ok(Self {
                inner: Some(RecorderInner {
                    child,
                    temp,
                    started_at,
                    cancel_watchdog,
                    watchdog: Some(watchdog),
                }),
            })
        }

        pub fn is_utterance_ready(&self) -> bool {
            false
        }

        pub fn heard_speech(&self) -> bool {
            false
        }

        #[allow(dead_code)]
        pub fn current_rms_dbfs(&self) -> f32 {
            SILENCE_FLOOR_DBFS
        }

        pub fn elapsed(&self) -> Duration {
            self.inner
                .as_ref()
                .map(|inner| inner.started_at.elapsed())
                .unwrap_or_default()
        }

        pub fn stop_and_encode_wav(mut self) -> Result<Vec<u8>, PlatformError> {
            let Some(mut inner) = self.inner.take() else {
                return Err(PlatformError::Audio("recorder already closed".into()));
            };
            stop_watchdog(&inner.cancel_watchdog, inner.watchdog.take());

            send_sigterm(inner.child.id());
            let deadline = Instant::now() + Duration::from_millis(500);
            loop {
                match inner.child.try_wait() {
                    Ok(Some(_)) => break,
                    Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(15)),
                    _ => {
                        let _ = inner.child.kill();
                        let _ = inner.child.wait();
                        break;
                    }
                }
            }

            let raw = fs::read(&inner.temp.0)
                .map_err(|e| PlatformError::Audio(format!("failed reading recorded WAV: {e}")))?;
            let (rate, mut samples) = decode_wav_pcm16(&raw)?;
            if samples.len() > MAX_RECORD_SAMPLES {
                samples.truncate(MAX_RECORD_SAMPLES);
            }
            Ok(encode_wav_pcm16(&samples, rate))
        }

        pub fn cancel(mut self) {
            if let Some(mut inner) = self.inner.take() {
                stop_watchdog(&inner.cancel_watchdog, inner.watchdog.take());
                let _ = inner.child.kill();
                let _ = inner.child.wait();
            }
        }
    }

    impl Drop for AudioRecorder {
        fn drop(&mut self) {
            if let Some(mut inner) = self.inner.take() {
                stop_watchdog(&inner.cancel_watchdog, inner.watchdog.take());
                let _ = inner.child.kill();
                let _ = inner.child.wait();
            }
        }
    }

    fn stop_watchdog(signal: &Arc<(Mutex<bool>, Condvar)>, handle: Option<JoinHandle<()>>) {
        let (lock, cv) = &**signal;
        if let Ok(mut done) = lock.lock() {
            *done = true;
            cv.notify_all();
        }
        if let Some(h) = handle {
            let _ = h.join();
        }
    }

    struct ActivePlayback {
        child: Child,
        _temp: TempAudioFile,
    }

    /// Async WAV player backed by `pw-play`, `paplay`, or `aplay`.
    pub struct AudioPlayer {
        active: Arc<Mutex<Option<ActivePlayback>>>,
    }

    impl AudioPlayer {
        pub fn new() -> Self {
            Self {
                active: Arc::new(Mutex::new(None)),
            }
        }

        pub fn play_wav_async(&self, wav_bytes: Vec<u8>) -> Result<(), PlatformError> {
            let _ = decode_wav_pcm16(&wav_bytes)?;
            self.stop();

            let temp = TempAudioFile::write_bytes("paradox_play", &wav_bytes)?;
            let path_str = temp.path_str()?;
            let candidates: &[(&str, &[&str])] = &[
                ("pw-play", &[path_str]),
                ("paplay", &[path_str]),
                ("aplay", &["-q", path_str]),
            ];

            for (bin, args) in candidates {
                match Command::new(bin)
                    .args(*args)
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .spawn()
                {
                    Ok(child) => {
                        let mut guard = self.active.lock().unwrap_or_else(|e| e.into_inner());
                        *guard = Some(ActivePlayback { child, _temp: temp });
                        return Ok(());
                    }
                    Err(err) if err.kind() == std::io::ErrorKind::NotFound => continue,
                    Err(err) => {
                        return Err(PlatformError::Audio(format!(
                            "failed to start '{bin}': {err}"
                        )))
                    }
                }
            }
            Err(PlatformError::Audio(
                "no audio player found (install pw-play, paplay, or aplay)".into(),
            ))
        }

        pub fn stop(&self) {
            let taken = self.active.lock().unwrap_or_else(|e| e.into_inner()).take();
            if let Some(mut active) = taken {
                let _ = active.child.kill();
                let _ = active.child.wait();
            }
        }

        pub fn is_playing(&self) -> bool {
            let mut guard = self.active.lock().unwrap_or_else(|e| e.into_inner());
            let finished = match guard.as_mut() {
                None => return false,
                Some(active) => match active.child.try_wait() {
                    Ok(None) => false,
                    Ok(Some(_)) | Err(_) => true,
                },
            };
            if finished {
                *guard = None;
                false
            } else {
                true
            }
        }
    }

    impl Default for AudioPlayer {
        fn default() -> Self {
            Self::new()
        }
    }

    impl Drop for AudioPlayer {
        fn drop(&mut self) {
            self.stop();
        }
    }
}

#[cfg(not(any(target_os = "windows", target_os = "linux")))]
mod imp {
    use crate::PlatformError;

    pub struct AudioRecorder;

    impl AudioRecorder {
        pub fn supports_live_vad() -> bool {
            false
        }

        pub fn start() -> Result<Self, PlatformError> {
            Err(PlatformError::Unsupported(
                "audio recording is not supported on this OS".into(),
            ))
        }

        pub fn is_utterance_ready(&self) -> bool {
            false
        }

        pub fn heard_speech(&self) -> bool {
            false
        }

        #[allow(dead_code)]
        pub fn current_rms_dbfs(&self) -> f32 {
            super::SILENCE_FLOOR_DBFS
        }

        pub fn elapsed(&self) -> std::time::Duration {
            std::time::Duration::ZERO
        }

        pub fn stop_and_encode_wav(self) -> Result<Vec<u8>, PlatformError> {
            Err(PlatformError::Unsupported(
                "audio recording is not supported on this OS".into(),
            ))
        }

        pub fn cancel(self) {}
    }

    pub struct AudioPlayer;

    impl AudioPlayer {
        pub fn new() -> Self {
            Self
        }

        pub fn play_wav_async(&self, _wav_bytes: Vec<u8>) -> Result<(), PlatformError> {
            Err(PlatformError::Unsupported(
                "audio playback is not supported on this OS".into(),
            ))
        }

        pub fn stop(&self) {}

        pub fn is_playing(&self) -> bool {
            false
        }
    }

    impl Default for AudioPlayer {
        fn default() -> Self {
            Self::new()
        }
    }
}

pub use imp::{AudioPlayer, AudioRecorder};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wav_pcm16_roundtrip_preserves_samples_and_rate() {
        let samples: Vec<i16> = vec![0, 1000, -1000, 16_384, -16_384, i16::MAX, i16::MIN];
        let wav = encode_wav_pcm16(&samples, SAMPLE_RATE);
        assert_eq!(&wav[0..4], b"RIFF");
        assert_eq!(&wav[8..12], b"WAVE");
        assert_eq!(wav.len(), 44 + samples.len() * 2);

        let (rate, decoded) = decode_wav_pcm16(&wav).unwrap();
        assert_eq!(rate, SAMPLE_RATE);
        assert_eq!(decoded, samples);
    }

    #[test]
    fn wav_pcm16_decode_accepts_extra_metadata_chunks() {
        let wav = encode_wav_pcm16(&[42, -42], 8_000);
        // Splice an odd-sized LIST chunk (requires 1 padding byte) before data.
        let list_chunk = [
            b'L', b'I', b'S', b'T', 3, 0, 0, 0, b'a', b'b', b'c', 0,
        ];
        let mut with_list = Vec::new();
        with_list.extend_from_slice(&wav[..36]);
        with_list.extend_from_slice(&list_chunk);
        with_list.extend_from_slice(&wav[36..]);
        let new_riff_size = (with_list.len() - 8) as u32;
        with_list[4..8].copy_from_slice(&new_riff_size.to_le_bytes());

        let (rate, decoded) = decode_wav_pcm16(&with_list).unwrap();
        assert_eq!(rate, 8_000);
        assert_eq!(decoded, vec![42, -42]);
    }

    #[test]
    fn wav_pcm16_decode_rejects_invalid_inputs() {
        assert!(decode_wav_pcm16(b"").is_err());
        assert!(decode_wav_pcm16(b"not a wav file at all").is_err());

        // Valid header but truncated data payload.
        let mut truncated = encode_wav_pcm16(&[1, 2, 3, 4], SAMPLE_RATE);
        truncated.truncate(46);
        assert!(decode_wav_pcm16(&truncated).is_err());

        // Non-PCM format (IEEE float = 3).
        let mut ieee = encode_wav_pcm16(&[0, 1], SAMPLE_RATE);
        ieee[20..22].copy_from_slice(&3u16.to_le_bytes());
        assert!(decode_wav_pcm16(&ieee).is_err());

        // Stereo (channels = 2).
        let mut stereo = encode_wav_pcm16(&[0, 1], SAMPLE_RATE);
        stereo[22..24].copy_from_slice(&2u16.to_le_bytes());
        stereo[32..34].copy_from_slice(&4u16.to_le_bytes());
        assert!(decode_wav_pcm16(&stereo).is_err());

        // Zero sample rate.
        let mut zero_rate = encode_wav_pcm16(&[0, 1], SAMPLE_RATE);
        zero_rate[24..28].copy_from_slice(&0u32.to_le_bytes());
        assert!(decode_wav_pcm16(&zero_rate).is_err());

        // Odd data chunk size.
        let mut odd = encode_wav_pcm16(&[0, 1], SAMPLE_RATE);
        odd[40..44].copy_from_slice(&3u32.to_le_bytes());
        odd.pop();
        assert!(decode_wav_pcm16(&odd).is_err());

        // Overflowing chunk size.
        let mut overflow = encode_wav_pcm16(&[0], SAMPLE_RATE);
        overflow[40..44].copy_from_slice(&u32::MAX.to_le_bytes());
        assert!(decode_wav_pcm16(&overflow).is_err());
    }

    #[test]
    fn rms_dbfs_and_has_speech_vad() {
        assert!((compute_rms_dbfs(&[]) - (-96.0)).abs() < 1e-4);
        assert!(!has_speech(&[], -40.0));
        assert!(!has_speech(&[0; 160], -40.0));
        assert!(!has_speech(&[1000; 160], f32::NAN));

        let loud = vec![16_384i16; 320]; // half full-scale ≈ -6.02 dBFS
        let loud_db = compute_rms_dbfs(&loud);
        assert!(loud_db > -6.5 && loud_db < -5.5, "got {loud_db}");
        assert!(has_speech(&loud, -20.0));

        let quiet = vec![30i16; 320]; // ≈ -60.8 dBFS
        let quiet_db = compute_rms_dbfs(&quiet);
        assert!(quiet_db < -50.0, "got {quiet_db}");
        assert!(!has_speech(&quiet, -35.0));
    }

    #[test]
    fn player_rejects_invalid_wav_without_spawning() {
        let player = AudioPlayer::new();
        assert!(!player.is_playing());
        assert!(matches!(
            player.play_wav_async(b"bad-wav".to_vec()),
            Err(PlatformError::Audio(_))
        ));
        assert!(!player.is_playing());
        player.stop();
    }

    #[test]
    fn vad_tracker_ignores_clicks_and_completes_utterance_after_trailing_silence() {
        let mut vad = VadTracker::default();
        assert!(!vad.heard_speech());
        assert!(!vad.is_utterance_ready());

        // Short 100ms click followed by silence must NOT trigger speech or utterance_ready.
        assert!(!vad.push_chunk_rms(-20.0, 100));
        assert!(!vad.heard_speech());
        assert!(!vad.push_chunk_rms(-60.0, 100));
        assert!(!vad.push_chunk_rms(-60.0, 100));
        assert!(!vad.heard_speech());
        for _ in 0..10 {
            assert!(!vad.push_chunk_rms(-60.0, 100));
        }
        assert!(!vad.is_utterance_ready());

        // Sustained speech (>= 200ms).
        assert!(!vad.push_chunk_rms(-32.0, 100));
        assert!(!vad.push_chunk_rms(-35.0, 100));
        assert!(vad.heard_speech());
        assert!(!vad.is_utterance_ready());

        // Mid-utterance pause (< 1300ms) followed by resumed speech resets trailing silence.
        for _ in 0..9 {
            assert!(!vad.push_chunk_rms(-55.0, 100));
        }
        assert!(!vad.is_utterance_ready());
        assert!(!vad.push_chunk_rms(-34.0, 100));

        // Now 1300ms of trailing silence marks the utterance ready.
        for _ in 0..12 {
            assert!(!vad.push_chunk_rms(-58.0, 100));
        }
        assert!(vad.push_chunk_rms(-58.0, 100));
        assert!(vad.is_utterance_ready());
        assert!((vad.last_rms_dbfs() - (-58.0)).abs() < 1e-4);
    }

    #[test]
    fn trim_silence_preserves_short_speech_with_padding() {
        // 10s silence + 0.3s speech (-20 dBFS approx) + 0.9s trailing silence.
        let mut samples = vec![0i16; SAMPLE_RATE as usize * 10];
        samples.extend(std::iter::repeat_n(3277i16, (SAMPLE_RATE as usize * 3) / 10));
        samples.extend(std::iter::repeat_n(0i16, (SAMPLE_RATE as usize * 9) / 10));

        // Full-clip RMS is very low due to 10s leading silence, yet trimming recovers the utterance.
        let trimmed = trim_silence_pcm16(&samples, SAMPLE_RATE, DEFAULT_VAD_SPEECH_DBFS, 300);
        assert_eq!(trimmed.len(), (SAMPLE_RATE as usize * 9) / 10); // 0.3s pad + 0.3s speech + 0.3s pad
        assert!(has_speech(trimmed, DEFAULT_VAD_SPEECH_DBFS));

        // Pure silence returns empty slice.
        assert!(trim_silence_pcm16(&vec![0i16; 3200], SAMPLE_RATE, -38.0, 300).is_empty());
    }
}
