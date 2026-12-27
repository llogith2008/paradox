"""Tests for voice utilities and Linux host telemetry."""

from paradox.config import VoiceSettings
from paradox.system.telemetry import collect_telemetry, format_telemetry_summary
from paradox.voice.manager import is_stop_phrase, parse_wake_command
from paradox.voice.tts import clean_text_for_speech, rate_float_to_edge_str


def test_speech_text_cleanup_and_rate() -> None:
    raw = "Here is **Python** `print(1)`:\n```python\nprint(1)\n```\nDone."
    cleaned = clean_text_for_speech(raw)
    assert "**" not in cleaned
    assert "```" not in cleaned
    assert "I've included the code on screen." in cleaned

    assert rate_float_to_edge_str(1.0) == "+0%"
    assert rate_float_to_edge_str(1.15) == "+15%"
    assert rate_float_to_edge_str(0.85) == "-15%"


def test_wake_word_and_stop_phrase() -> None:
    assert parse_wake_command("Hey Paradox, epdi irukka?", require_wake=True) == (True, "epdi irukka?")
    assert parse_wake_command("Paradox what is the time", require_wake=True) == (True, "what is the time")
    assert parse_wake_command("Random background chatter", require_wake=True) == (False, "")
    assert parse_wake_command("Random command", require_wake=False) == (True, "Random command")

    assert is_stop_phrase("Stop speaking!") is True
    assert is_stop_phrase("pothum") is True
    assert is_stop_phrase("tell me more") is False


def test_voice_settings_defaults() -> None:
    vs = VoiceSettings()
    assert vs.continuous_listening is True
    assert vs.wake_word_enabled is False
    assert vs.stt_lang == "en-IN"
    assert vs.auto_listen_after_speak is True
    assert vs.barge_in_while_speaking is False


def test_linux_telemetry() -> None:
    tel = collect_telemetry()
    assert "cpu_percent" in tel
    assert tel["ram_total_gb"] > 0
    summary = format_telemetry_summary(tel)
    assert "CPU" in summary
    assert "RAM" in summary
