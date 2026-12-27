"""Optional low-CPU local acoustic wake-word engine (openWakeWord over ONNX Runtime)."""

from __future__ import annotations

from typing import Any


class AcousticWakeEngine:
    """Detects wake-words from 16kHz int16 PCM audio frames when openwakeword is installed."""

    def __init__(self, models: tuple[str, ...] = ("hey_paradox",), threshold: float = 0.5) -> None:
        self.models = models
        self.threshold = float(threshold)
        self._model: Any = None

    @staticmethod
    def is_available() -> bool:
        try:
            import openwakeword  # noqa: F401
            return True
        except Exception:
            return False

    def _ensure_model(self) -> bool:
        if self._model is not None:
            return True
        if not self.is_available():
            return False
        from openwakeword.model import Model

        self._model = Model(wakeword_models=list(self.models), inference_framework="onnx")
        return True

    def process_pcm16_frame(self, pcm16: Any) -> tuple[bool, str, float]:
        """Score a 16kHz mono int16 frame; returns (triggered, model_name, score)."""
        if not self._ensure_model():
            return False, "", 0.0
        preds = self._model.predict(pcm16) or {}
        best_name, best_score = "", 0.0
        for name, val in preds.items():
            score = float(val)
            if score > best_score:
                best_name, best_score = str(name), score
        return best_score >= self.threshold, best_name, best_score
