"""Offline Speech-to-Text engine powered by faster-whisper (int8 CPU)."""

from __future__ import annotations

import io
import os
import re
import tempfile
import wave
from pathlib import Path
from typing import Any

import numpy as np

_DOT_LOOP_RE = re.compile(r"([A-Za-z]\.)(?:\s*\1){3,}")
_WORD_LOOP_RE = re.compile(r"\b(\w+)(?:\s+\1){4,}\b", re.IGNORECASE)


def _clean_whisper_hallucinations(text: str) -> str:
    cleaned = _DOT_LOOP_RE.sub(r"\1", text or "")
    cleaned = _WORD_LOOP_RE.sub(r"\1", cleaned)
    return " ".join(cleaned.split()).strip()


def _normalize_quiet_pcm(audio_np: np.ndarray) -> np.ndarray:
    """Boost very quiet laptop microphones slightly without amplifying pure silence."""
    if audio_np.size == 0:
        return audio_np
    peak = float(np.max(np.abs(audio_np)))
    rms = float(np.sqrt(np.mean(audio_np * audio_np)))
    if 0.002 < rms and 0.005 < peak < 0.30:
        gain = min(12.0, 0.70 / peak)
        return np.clip(audio_np * gain, -1.0, 1.0).astype(np.float32)
    return audio_np


def _decode_audio_to_f32_16k(audio_bytes: bytes, suffix: str) -> np.ndarray | None:
    """Decode audio bytes to 16 kHz mono float32 PCM without faster-whisper's av metadata_errors bug."""
    if suffix == ".wav":
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
                if wf.getsampwidth() == 2 and wf.getnchannels() == 1 and wf.getframerate() == 16000:
                    raw = wf.readframes(wf.getnframes())
                    if not raw:
                        return np.zeros(0, dtype=np.float32)
                    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception:
            pass

    try:
        import av

        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        chunks: list[np.ndarray] = []
        with av.open(io.BytesIO(audio_bytes)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                return np.zeros(0, dtype=np.float32)
            for frame in container.decode(audio_streams[0]):
                for resampled in resampler.resample(frame):
                    arr = resampled.to_ndarray()
                    chunks.append(arr.reshape(-1))
        for resampled in resampler.resample(None):
            chunks.append(resampled.to_ndarray().reshape(-1))
        if not chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(chunks).astype(np.float32) / 32768.0
    except Exception:
        return None


def _map_whisper_lang(stt_lang: str) -> str | None:
    low = (stt_lang or "").strip().lower()
    if low.startswith("ta"):
        return "ta"
    if low.startswith("en"):
        return "en"
    return None


class OfflineSTTEngine:
    """Lazy-loading local Whisper STT engine for offline voice recognition."""

    def __init__(self, model_size: str | None = None) -> None:
        self.model_size = model_size or os.environ.get("PARADOX_WHISPER_MODEL", "base")
        self._model: Any = None

    def is_loaded(self) -> bool:
        return self._model is not None

    def _get_model(self) -> Any:
        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
        return self._model

    def transcribe_bytes(self, audio_bytes: bytes, *, stt_lang: str = "en-IN", suffix: str = ".webm") -> dict[str, Any]:
        """Transcribe uploaded audio bytes locally using faster-whisper."""
        if not audio_bytes:
            return {"ok": False, "text": "", "error": "Empty audio payload."}

        safe_suffix = (suffix if suffix.startswith(".") else f".{suffix}").lower()
        audio_np = _decode_audio_to_f32_16k(audio_bytes, safe_suffix)
        tmp_path: Path | None = None
        if audio_np is None:
            with tempfile.NamedTemporaryFile(suffix=safe_suffix, delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = Path(tmp.name)

        try:
            model = self._get_model()
            lang_hint = _map_whisper_lang(stt_lang)
            if audio_np is not None:
                if audio_np.size == 0:
                    return {"ok": True, "text": "", "language": lang_hint or "en", "model": self.model_size}
                source: Any = _normalize_quiet_pcm(audio_np)
            else:
                source = str(tmp_path)
            segments, info = model.transcribe(
                source,
                language=lang_hint,
                vad_filter=False,
                beam_size=3,
                temperature=0.0,
                condition_on_previous_text=False,
                no_speech_threshold=0.5,
                compression_ratio_threshold=2.2,
            )
            raw_text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
            text = _clean_whisper_hallucinations(raw_text)
            return {
                "ok": True,
                "text": text,
                "language": getattr(info, "language", lang_hint or "en"),
                "model": self.model_size,
            }
        except Exception as exc:
            return {"ok": False, "text": "", "error": str(exc)}
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
