"""Offline Speech-to-Text engine powered by faster-whisper (int8 CPU)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any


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

        safe_suffix = suffix if suffix.startswith(".") else f".{suffix}"
        with tempfile.NamedTemporaryFile(suffix=safe_suffix, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = Path(tmp.name)

        try:
            model = self._get_model()
            lang_hint = _map_whisper_lang(stt_lang)
            segments, info = model.transcribe(
                str(tmp_path),
                language=lang_hint,
                vad_filter=False,
                beam_size=1,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
            return {
                "ok": True,
                "text": text,
                "language": getattr(info, "language", lang_hint or "en"),
                "model": self.model_size,
            }
        except Exception as exc:
            return {"ok": False, "text": "", "error": str(exc)}
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
