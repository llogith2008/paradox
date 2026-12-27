"""Voice synthesis, wake-word parsing, and interaction state management."""

from paradox.voice.manager import VoiceStateManager, parse_wake_command, is_stop_phrase
from paradox.voice.tts import TTSEngine, VOICE_CATALOG, clean_text_for_speech

__all__ = [
    "TTSEngine",
    "VOICE_CATALOG",
    "VoiceStateManager",
    "clean_text_for_speech",
    "parse_wake_command",
    "is_stop_phrase",
]
