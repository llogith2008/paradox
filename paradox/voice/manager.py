"""Wake-word parsing, interrupt detection, and voice interaction state."""

from __future__ import annotations

import re
from dataclasses import dataclass

_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?:hey|hi|ok|okay|hello|yo)?\s*(?:paradox|ஜார்விஸ்)\b[\s,:\-]*",
    re.IGNORECASE,
)

_STOP_PHRASES = {
    "stop",
    "stop speaking",
    "stop talking",
    "be quiet",
    "quiet",
    "silence",
    "shut up",
    "cancel",
    "halt",
    "pothum",
    "podhum",
    "niruthu",
    "stop paradox",
    "paradox stop",
}


def parse_wake_command(transcript: str, wake_word: str = "paradox", require_wake: bool = True) -> tuple[bool, str]:
    """Check if transcript activates PARADOX and return (triggered, cleaned_prompt)."""
    text = transcript.strip()
    if not text:
        return False, ""

    if not require_wake:
        return True, text

    custom = re.escape(wake_word.strip().lower() or "paradox")
    pattern = re.compile(
        rf"^\s*(?:hey|hi|ok|okay|hello|yo)?\s*(?:{custom}|paradox|ஜார்விஸ்)\b[\s,:\-]*",
        re.IGNORECASE,
    )
    match = pattern.match(text)
    if match:
        remainder = text[match.end():].strip()
        return True, remainder

    # Also match wake word anywhere at start of phrase after filler words.
    contains = re.search(rf"\b(?:{custom}|paradox)\b[\s,:\-]*(.*)$", text, re.IGNORECASE)
    if contains:
        return True, contains.group(1).strip()

    return False, ""


def is_stop_phrase(transcript: str) -> bool:
    """Return True if the user is asking PARADOX to stop speaking immediately."""
    normalized = re.sub(r"[^\w\s]", "", transcript.lower()).strip()
    return normalized in _STOP_PHRASES


@dataclass
class VoiceStateManager:
    """Tracks the current assistant voice/UI state."""

    state: str = "idle"  # "idle" | "listening" | "thinking" | "speaking"
    last_transcript: str = ""

    def set_state(self, new_state: str) -> str:
        if new_state not in {"idle", "listening", "thinking", "speaking"}:
            raise ValueError(f"Invalid voice state: {new_state}")
        self.state = new_state
        return self.state
