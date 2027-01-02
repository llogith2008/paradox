//! Hands-free voice runtime, smart [`VoiceGate`], echo guard, and offline `piper`/`piper-ta` TTS.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::Sender;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use paradox_node::agent::{
    default_log_dir, detect_local_tts, format_turn_reply, is_voice_stop_phrase,
    transcribe_wav_local, GateDecision, LocalAgent, LocalTts, LocalTurnRichOutcome, OverlayEvent,
    ReplyLang, TinyAsrPack, ToneMode, TraceLogger, VoiceGate,
};
use paradox_platform::{
    compute_rms_dbfs, decode_wav_pcm16, encode_wav_pcm16, trim_silence_pcm16, AudioPlayer,
    AudioRecorder, DEFAULT_VAD_TRIM_DBFS,
};
use serde_json::json;

use crate::overlay::CursorOverlayHandle;
use crate::worker::{emit, run_offline_logged, SessionState, UiEvent};

pub const VAD_POLL_INTERVAL: Duration = Duration::from_millis(120);
pub const VAD_ECHO_COOLDOWN: Duration = Duration::from_millis(500);
pub const VAD_BARGE_IN_COOLDOWN: Duration = Duration::from_millis(500);
const VAD_MAX_UTTERANCE_DURATION: Duration = Duration::from_secs(15);
const VAD_IDLE_RECYCLE_DURATION: Duration = Duration::from_secs(25);
const VAD_TRANSCRIBING_TIMEOUT: Duration = Duration::from_secs(25);
const VAD_TRIM_PAD_MS: u32 = 350;

/// Live voice pipeline state rendered in the V1 sidebar LEDs and Floating Companion.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VoiceUiState {
    Idle,
    Recording,
    Transcribing,
    Speaking,
    Error,
}

type SharedRecorder = Arc<Mutex<Option<AudioRecorder>>>;

#[derive(Clone)]
pub struct VoiceRuntime {
    pub player: Arc<AudioPlayer>,
    pub local_tts: Arc<LocalTts>,
    pub auto_speak: Arc<AtomicBool>,
    pub always_on_mic: Arc<AtomicBool>,
    pub typing_active: Arc<AtomicBool>,
    pub manual_recording: Arc<AtomicBool>,
    pub vad_recording: Arc<AtomicBool>,
    pub vad_starting: Arc<AtomicBool>,
    pub node_connected: Arc<AtomicBool>,
    pub local_voice_ready: Arc<AtomicBool>,
    pub transcribing_since: Arc<Mutex<Option<Instant>>>,
    pub audio_gen: Arc<AtomicU64>,
    pub vis_gen: Arc<AtomicU64>,
    pub recorder: SharedRecorder,
    pub overlay: CursorOverlayHandle,
    pub gate: Arc<Mutex<VoiceGate>>,
    pub tone: Arc<Mutex<ToneMode>>,
    pub lang_pref: Arc<Mutex<Option<ReplyLang>>>,
}

impl VoiceRuntime {
    pub fn new(overlay: CursorOverlayHandle, always_on_mic: bool, auto_speak: bool) -> Self {
        Self {
            player: Arc::new(AudioPlayer::new()),
            local_tts: Arc::new(LocalTts::new()),
            auto_speak: Arc::new(AtomicBool::new(auto_speak)),
            always_on_mic: Arc::new(AtomicBool::new(always_on_mic)),
            typing_active: Arc::new(AtomicBool::new(false)),
            manual_recording: Arc::new(AtomicBool::new(false)),
            vad_recording: Arc::new(AtomicBool::new(false)),
            vad_starting: Arc::new(AtomicBool::new(false)),
            node_connected: Arc::new(AtomicBool::new(false)),
            local_voice_ready: Arc::new(AtomicBool::new(false)),
            transcribing_since: Arc::new(Mutex::new(None)),
            audio_gen: Arc::new(AtomicU64::new(0)),
            vis_gen: Arc::new(AtomicU64::new(0)),
            recorder: Arc::new(Mutex::new(None)),
            overlay,
            gate: Arc::new(Mutex::new(VoiceGate::default())),
            tone: Arc::new(Mutex::new(ToneMode::Friend)),
            lang_pref: Arc::new(Mutex::new(None)),
        }
    }

    pub fn set_transcribing(&self, active: bool) {
        if let Ok(mut slot) = self.transcribing_since.lock() {
            *slot = if active { Some(Instant::now()) } else { None };
        }
    }

    pub fn is_transcribing(&self) -> bool {
        self.transcribing_since
            .lock()
            .ok()
            .and_then(|slot| *slot)
            .is_some()
    }

    pub fn transcribing_timed_out(&self) -> bool {
        self.transcribing_since
            .lock()
            .ok()
            .and_then(|slot| *slot)
            .map(|since| since.elapsed() >= VAD_TRANSCRIBING_TIMEOUT)
            .unwrap_or(false)
    }

    pub fn mark_engaged(&self) {
        if let Ok(mut g) = self.gate.lock() {
            g.mark_engaged(Instant::now());
        }
    }

    pub fn cancel_recorder_async(&self) {
        self.manual_recording.store(false, Ordering::Release);
        self.vad_recording.store(false, Ordering::Release);
        let taken = self.recorder.lock().ok().and_then(|mut slot| slot.take());
        if let Some(rec) = taken {
            tokio::task::spawn_blocking(move || rec.cancel());
        }
    }

    pub fn cancel_vad_recorder_async(&self) {
        if !self.vad_recording.load(Ordering::Acquire) {
            return;
        }
        self.vad_recording.store(false, Ordering::Release);
        let taken = self.recorder.lock().ok().and_then(|mut slot| slot.take());
        if let Some(rec) = taken {
            tokio::task::spawn_blocking(move || rec.cancel());
        }
    }

    pub fn stop_all_audio(&self) -> u64 {
        let next_gen = self.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
        self.set_transcribing(false);
        self.player.stop();
        self.local_tts.stop();
        self.cancel_recorder_async();
        next_gen
    }
}

/// Speak sanitized reply asynchronously via bundled `piper-ta` (TA) / `piper` (EN) offline TTS.
pub fn speak_reply_async(
    voice: &VoiceRuntime,
    spoken_text: &str,
    en_fallback: &str,
    lang_hint: &str,
    my_gen: u64,
    tx: &Sender<UiEvent>,
    ctx: &egui::Context,
) {
    if !voice.auto_speak.load(Ordering::Acquire) || spoken_text.trim().is_empty() {
        emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
        emit(tx, ctx, UiEvent::AudioStatus("Ready".into()));
        return;
    }
    voice.cancel_vad_recorder_async();
    match voice
        .local_tts
        .speak_async_with_fallback(spoken_text, en_fallback, lang_hint)
    {
        Ok(()) => {
            let status = detect_local_tts();
            let msg = if lang_hint.to_ascii_lowercase().starts_with("ta") && status.ta_sidecar_ready {
                "Speaking (Tamil)...".into()
            } else if status.bundled {
                "Speaking (offline)...".into()
            } else {
                "Speaking...".into()
            };
            emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Speaking));
            emit(tx, ctx, UiEvent::AudioStatus(msg));
            let tts = Arc::clone(&voice.local_tts);
            let audio_gen = Arc::clone(&voice.audio_gen);
            let gate = Arc::clone(&voice.gate);
            let tx_s = tx.clone();
            let ctx_s = ctx.clone();
            tokio::spawn(async move {
                while audio_gen.load(Ordering::Acquire) == my_gen {
                    tokio::time::sleep(Duration::from_millis(120)).await;
                    if audio_gen.load(Ordering::Acquire) != my_gen {
                        break;
                    }
                    if !tts.is_speaking() {
                        if let Ok(mut g) = gate.lock() {
                            g.mark_engaged(Instant::now());
                        }
                        emit(&tx_s, &ctx_s, UiEvent::VoiceState(VoiceUiState::Idle));
                        emit(&tx_s, &ctx_s, UiEvent::AudioStatus("Ready".into()));
                        break;
                    }
                }
            });
        }
        Err(e) => {
            emit(tx, ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(tx, ctx, UiEvent::DiagError("TTS", format!("TTS unavailable: {e}")));
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub fn dispatch_local_voice_clip(
    wav_bytes: Vec<u8>,
    lang: String,
    my_gen: u64,
    from_vad: bool,
    agent: Option<Arc<LocalAgent>>,
    platform: Arc<dyn paradox_platform::PlatformBackend>,
    tinyasr_pack: TinyAsrPack,
    voice: VoiceRuntime,
    tx: Sender<UiEvent>,
    ctx: egui::Context,
) {
    tokio::spawn(async move {
        let stt_started = Instant::now();
        let stt_res = transcribe_wav_local(&wav_bytes, &lang, tinyasr_pack).await;
        let stt_ms = stt_started.elapsed().as_millis() as u64;
        if voice.audio_gen.load(Ordering::Acquire) != my_gen {
            return;
        }
        let text = match stt_res {
            Ok(t) => t,
            Err(e) => {
                TraceLogger::new(default_log_dir()).record(
                    "voice_stt",
                    json!({
                        "ok": false,
                        "from_vad": from_vad,
                        "lang": lang,
                        "pack": format!("{tinyasr_pack:?}"),
                        "latency_ms": stt_ms,
                        "wav_bytes": wav_bytes.len(),
                        "error": e.to_string().chars().take(180).collect::<String>(),
                    }),
                );
                voice.set_transcribing(false);
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Error));
                emit(&tx, &ctx, UiEvent::DiagError("STT", format!("STT error: {e}")));
                return;
            }
        };
        TraceLogger::new(default_log_dir()).record(
            "voice_stt",
            json!({
                "ok": true,
                "from_vad": from_vad,
                "lang": lang,
                "pack": format!("{tinyasr_pack:?}"),
                "latency_ms": stt_ms,
                "wav_bytes": wav_bytes.len(),
                "chars": text.chars().count(),
            }),
        );
        if text.trim().is_empty() {
            voice.set_transcribing(false);
            emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(&tx, &ctx, UiEvent::AudioStatus("Ready".into()));
            return;
        }

        // Smart hands-free VoiceGate filters side-talk & filler without manual clicks.
        let effective_text = if from_vad {
            let decision = voice
                .gate
                .lock()
                .map(|mut g| g.evaluate(&text, Instant::now()))
                .unwrap_or(GateDecision::Ignore("gate_lock"));
            match decision {
                GateDecision::Stop => {
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::VoiceTranscript {
                            text,
                            language: lang,
                            stopped: true,
                        },
                    );
                    if let Some(a) = agent.as_ref() {
                        a.cancel_active();
                    }
                    voice.stop_all_audio();
                    emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    emit(&tx, &ctx, UiEvent::AudioStatus("Stopped".into()));
                    return;
                }
                GateDecision::Ignore(reason) => {
                    TraceLogger::new(default_log_dir()).record(
                        "voice_gate",
                        json!({"decision": "ignore", "reason": reason, "chars": text.chars().count()}),
                    );
                    voice.set_transcribing(false);
                    emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    emit(&tx, &ctx, UiEvent::AudioStatus("Listening hands-free...".into()));
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::DiagInfo("GATE", format!("Ignored ({reason}): {text}")),
                    );
                    return;
                }
                GateDecision::Accept { stripped, reason } => {
                    TraceLogger::new(default_log_dir()).record(
                        "voice_gate",
                        json!({"decision": "accept", "reason": format!("{reason:?}"), "chars": stripped.chars().count()}),
                    );
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::DiagInfo("GATE", format!("Accepted ({reason:?}): {stripped}")),
                    );
                    stripped
                }
            }
        } else {
            if is_voice_stop_phrase(&text) {
                emit(
                    &tx,
                    &ctx,
                    UiEvent::VoiceTranscript {
                        text,
                        language: lang,
                        stopped: true,
                    },
                );
                if let Some(a) = agent.as_ref() {
                    a.cancel_active();
                }
                voice.stop_all_audio();
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&tx, &ctx, UiEvent::AudioStatus("Stopped".into()));
                return;
            }
            voice.mark_engaged();
            text
        };

        emit(
            &tx,
            &ctx,
            UiEvent::VoiceTranscript {
                text: effective_text.clone(),
                language: lang.clone(),
                stopped: false,
            },
        );
        voice.set_transcribing(false);

        let (spoken_text, en_fallback, tts_lang_hint) = if let Some(agent) = agent {
            let tx_p = tx.clone();
            let ctx_p = ctx.clone();
            let overlay_h = voice.overlay.clone();
            let outcome = agent
                .handle_chat_rich_with_hooks(
                    &effective_text,
                    move |p_text, step, max_steps| {
                        emit(
                            &tx_p,
                            &ctx_p,
                            UiEvent::AgentProgress {
                                text: p_text,
                                step: step as u32,
                                max_steps: max_steps as u32,
                            },
                        );
                    },
                    move |ov_ev| match ov_ev {
                        OverlayEvent::Move { x, y, label } => {
                            overlay_h.move_to(x, y, label, 900);
                        }
                        OverlayEvent::Click { x, y, label } => {
                            overlay_h.pulse_click(x, y, label);
                        }
                        OverlayEvent::Trail { points, label } => {
                            overlay_h.show_trail(points, label);
                        }
                    },
                )
                .await;

            if let Some(new_lang) = agent.take_lang_pref_update() {
                emit(&tx, &ctx, UiEvent::LangPrefChanged(new_lang));
            }
            if agent.take_forge_updated() {
                let blood = agent.forge().blood_status().cloned();
                let tools = agent.forge().list_tools();
                emit(&tx, &ctx, UiEvent::ForgeToolsLoaded { blood, tools });
            }
            emit(
                &tx,
                &ctx,
                UiEvent::MemoryUpdated {
                    facts: agent.memory_facts_snapshot(),
                    profile: agent.self_improver_snapshot(),
                },
            );

            match outcome {
                LocalTurnRichOutcome::Reply(rich) => {
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::ChatRichReply {
                            chat_text: rich.chat_text,
                            tech_detail: rich.tech_detail,
                            language: rich.language,
                        },
                    );
                    let fb = if rich.language == ReplyLang::Ta {
                        "Done. Please check your screen for the details.".to_string()
                    } else {
                        rich.spoken_text.clone()
                    };
                    (rich.spoken_text, fb, rich.language.as_tts_hint().to_string())
                }
                LocalTurnRichOutcome::NeedsCommandApproval { command, reason } => {
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::LocalCommandApproval { command, reason },
                    );
                    let msg = "Please confirm that command before I run it.".to_string();
                    emit(
                        &tx,
                        &ctx,
                        UiEvent::ChatRichReply {
                            chat_text: msg.clone(),
                            tech_detail: String::new(),
                            language: ReplyLang::En,
                        },
                    );
                    (msg.clone(), msg, "en".to_string())
                }
            }
        } else {
            let tone = voice.tone.lock().map(|t| *t).unwrap_or_default();
            let pref = voice.lang_pref.lock().ok().and_then(|l| *l);
            let raw = run_offline_logged(&platform, &effective_text, "offline_voice")
                .unwrap_or_else(|| {
                    "Add your model endpoint in Models so I can handle full conversations and screen tasks.".into()
                });
            let rich = format_turn_reply(&effective_text, &raw, pref, tone, false);
            emit(
                &tx,
                &ctx,
                UiEvent::ChatRichReply {
                    chat_text: rich.chat_text,
                    tech_detail: rich.tech_detail,
                    language: rich.language,
                },
            );
            let fb = if rich.language == ReplyLang::Ta {
                "Done.".to_string()
            } else {
                rich.spoken_text.clone()
            };
            (rich.spoken_text, fb, rich.language.as_tts_hint().to_string())
        };

        if voice.audio_gen.load(Ordering::Acquire) == my_gen {
            speak_reply_async(
                &voice,
                &spoken_text,
                &en_fallback,
                &tts_lang_hint,
                my_gen,
                &tx,
                &ctx,
            );
        }
    });
}

#[allow(clippy::too_many_arguments)]
pub async fn poll_always_on_vad(
    voice: &VoiceRuntime,
    echo_cooldown_until: &mut Option<Instant>,
    session: &Option<SessionState>,
    local_agent: &Option<Arc<LocalAgent>>,
    local_platform: &Arc<dyn paradox_platform::PlatformBackend>,
    tinyasr_pack: TinyAsrPack,
    voice_lang: &str,
    ev_tx: &Sender<UiEvent>,
    egui_ctx: &egui::Context,
) {
    let voice_ready = voice.node_connected.load(Ordering::Acquire)
        || voice.local_voice_ready.load(Ordering::Acquire);
    if !voice.always_on_mic.load(Ordering::Acquire)
        || !voice_ready
        || voice.typing_active.load(Ordering::Acquire)
    {
        voice.cancel_vad_recorder_async();
        return;
    }

    if !AudioRecorder::supports_live_vad() {
        voice.always_on_mic.store(false, Ordering::Release);
        emit(ev_tx, egui_ctx, UiEvent::AlwaysOnMicChanged(false));
        emit(
            ev_tx,
            egui_ctx,
            UiEvent::AudioStatus("No live mic — text ready".into()),
        );
        return;
    }

    if voice.player.is_playing() || voice.local_tts.is_speaking() {
        *echo_cooldown_until = Some(Instant::now() + VAD_ECHO_COOLDOWN);
        voice.cancel_vad_recorder_async();
        return;
    }
    if let Some(until) = *echo_cooldown_until {
        if Instant::now() < until {
            return;
        }
        *echo_cooldown_until = None;
    }

    if voice.is_transcribing() {
        if voice.transcribing_timed_out() {
            voice.set_transcribing(false);
            emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
            emit(ev_tx, egui_ctx, UiEvent::AudioStatus("Ready".into()));
        } else {
            return;
        }
    }

    if voice.manual_recording.load(Ordering::Acquire) || voice.vad_starting.load(Ordering::Acquire) {
        return;
    }

    if voice.vad_recording.load(Ordering::Acquire) {
        enum VadAction {
            KeepListening,
            SendClip(AudioRecorder),
            RecycleIdle(AudioRecorder),
        }

        let action = voice
            .recorder
            .lock()
            .ok()
            .map(|mut slot| match slot.as_ref() {
                None => {
                    voice.vad_recording.store(false, Ordering::Release);
                    VadAction::KeepListening
                }
                Some(rec) => {
                    let ready = rec.is_utterance_ready();
                    let heard = rec.heard_speech();
                    let elapsed = rec.elapsed();
                    if ready || (heard && elapsed >= VAD_MAX_UTTERANCE_DURATION) {
                        voice.vad_recording.store(false, Ordering::Release);
                        match slot.take() {
                            Some(taken) => VadAction::SendClip(taken),
                            None => VadAction::KeepListening,
                        }
                    } else if !heard && elapsed >= VAD_IDLE_RECYCLE_DURATION {
                        voice.vad_recording.store(false, Ordering::Release);
                        match slot.take() {
                            Some(taken) => VadAction::RecycleIdle(taken),
                            None => VadAction::KeepListening,
                        }
                    } else {
                        VadAction::KeepListening
                    }
                }
            })
            .unwrap_or(VadAction::KeepListening);

        match action {
            VadAction::KeepListening => {}
            VadAction::RecycleIdle(rec) => {
                tokio::task::spawn_blocking(move || rec.cancel());
            }
            VadAction::SendClip(rec) => {
                let my_gen = voice.audio_gen.fetch_add(1, Ordering::AcqRel) + 1;
                let encoded = tokio::task::spawn_blocking(move || rec.stop_and_encode_wav()).await;
                let voice_ready_now = voice.node_connected.load(Ordering::Acquire)
                    || voice.local_voice_ready.load(Ordering::Acquire);
                if voice.audio_gen.load(Ordering::Acquire) != my_gen
                    || voice.player.is_playing()
                    || voice.local_tts.is_speaking()
                    || voice.typing_active.load(Ordering::Acquire)
                    || !voice.always_on_mic.load(Ordering::Acquire)
                    || !voice_ready_now
                {
                    return;
                }
                let Ok(Ok(wav_bytes)) = encoded else {
                    emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    return;
                };
                let Ok((rate, samples)) = decode_wav_pcm16(&wav_bytes) else {
                    emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                    return;
                };
                let trimmed =
                    trim_silence_pcm16(&samples, rate, DEFAULT_VAD_TRIM_DBFS, VAD_TRIM_PAD_MS);
                let rms_db = compute_rms_dbfs(&samples);
                TraceLogger::new(default_log_dir()).record(
                    "voice_vad_clip",
                    json!({
                        "raw_samples": samples.len(),
                        "trimmed_samples": trimmed.len(),
                        "sample_rate": rate,
                        "rms_dbfs": (rms_db * 10.0).round() / 10.0,
                        "kept": !trimmed.is_empty(),
                    }),
                );
                if trimmed.is_empty() {
                    return;
                }
                let wav_bytes = encode_wav_pcm16(trimmed, rate);
                voice.set_transcribing(true);
                emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Transcribing));
                emit(ev_tx, egui_ctx, UiEvent::AudioStatus("Thinking...".into()));

                if local_agent.is_some() || voice.local_voice_ready.load(Ordering::Acquire) {
                    dispatch_local_voice_clip(
                        wav_bytes,
                        voice_lang.to_string(),
                        my_gen,
                        true,
                        local_agent.clone(),
                        Arc::clone(local_platform),
                        tinyasr_pack,
                        voice.clone(),
                        ev_tx.clone(),
                        egui_ctx.clone(),
                    );
                } else if let Some(h) = session.as_ref().and_then(|s| s.node_handle.as_ref()) {
                    if let Err(e) = h.send_audio(wav_bytes, voice_lang.to_string(), "vad".into()) {
                        voice.set_transcribing(false);
                        emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Error));
                        emit(
                            ev_tx,
                            egui_ctx,
                            UiEvent::DiagError("VOICE", format!("Voice send failed: {e}")),
                        );
                    }
                } else {
                    voice.set_transcribing(false);
                    emit(ev_tx, egui_ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                }
            }
        }
        return;
    }

    if voice
        .vad_starting
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    let my_gen = voice.audio_gen.load(Ordering::Acquire);
    let voice_clone = voice.clone();
    let tx = ev_tx.clone();
    let ctx = egui_ctx.clone();
    tokio::spawn(async move {
        let start_res = tokio::task::spawn_blocking(AudioRecorder::start).await;
        match start_res {
            Ok(Ok(rec)) => {
                let still_valid = voice_clone.audio_gen.load(Ordering::Acquire) == my_gen
                    && voice_clone.always_on_mic.load(Ordering::Acquire)
                    && (voice_clone.node_connected.load(Ordering::Acquire)
                        || voice_clone.local_voice_ready.load(Ordering::Acquire))
                    && !voice_clone.manual_recording.load(Ordering::Acquire)
                    && !voice_clone.player.is_playing()
                    && !voice_clone.local_tts.is_speaking()
                    && !voice_clone.is_transcribing();
                if !still_valid {
                    tokio::task::spawn_blocking(move || rec.cancel());
                } else if let Ok(mut slot) = voice_clone.recorder.lock() {
                    if slot.is_some() {
                        tokio::task::spawn_blocking(move || rec.cancel());
                    } else {
                        *slot = Some(rec);
                        voice_clone.vad_recording.store(true, Ordering::Release);
                        emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Recording));
                        emit(
                            &tx,
                            &ctx,
                            UiEvent::AudioStatus("Listening hands-free...".into()),
                        );
                    }
                } else {
                    tokio::task::spawn_blocking(move || rec.cancel());
                }
            }
            Ok(Err(e)) => {
                voice_clone.always_on_mic.store(false, Ordering::Release);
                emit(&tx, &ctx, UiEvent::AlwaysOnMicChanged(false));
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&tx, &ctx, UiEvent::AudioStatus("No mic — text ready".into()));
                emit(&tx, &ctx, UiEvent::DiagInfo("VOICE", format!("Auto-mic paused: {e}")));
            }
            Err(e) => {
                voice_clone.always_on_mic.store(false, Ordering::Release);
                emit(&tx, &ctx, UiEvent::AlwaysOnMicChanged(false));
                emit(&tx, &ctx, UiEvent::VoiceState(VoiceUiState::Idle));
                emit(&tx, &ctx, UiEvent::DiagError("VOICE", format!("Auto-mic task failed: {e}")));
            }
        }
        voice_clone.vad_starting.store(false, Ordering::Release);
    });
}
