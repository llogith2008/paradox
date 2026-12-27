"""Tests for multilingual personality detection and model router fallback."""

import asyncio
import pytest

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError
from paradox.ai.personality import build_system_prompt, detect_language_style, detect_mood
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings


def test_language_detection() -> None:
    assert detect_language_style("Open my schedule for tomorrow") == "english"
    assert detect_language_style("Epdi irukka Paradox, nalla irukkiya?") == "tanglish"
    assert detect_language_style("வணக்கம் ஜார்விஸ், எப்படி இருக்கீங்க?") == "tamil"


def test_mood_and_prompt_builder() -> None:
    assert detect_mood("Why is this stupid error happening again?!") == "stressed"
    assert detect_mood("Explain how asyncio works") == "curious"
    prompt = build_system_prompt(
        language_style="tanglish",
        mood="stressed",
        memories=[("user_info", "name", "Logith")],
        system_summary="Linux | CPU 12%",
    )
    assert "Tanglish" in prompt
    assert "empathetically" in prompt
    assert "Logith" in prompt
    assert "CPU 12%" in prompt


class _FailingProvider(AIProvider):
    name = "gemini"

    def is_configured(self) -> bool:
        return True

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        return False, "down"

    async def generate(self, **kwargs) -> ModelResponse:
        raise ProviderError("gemini", "simulated outage", 503)


class _OkProvider(AIProvider):
    name = "nvidia"

    def is_configured(self) -> bool:
        return True

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        return True, "ok"

    async def generate(self, *, model: str, system_prompt: str, messages: list[ChatMessage], **kwargs) -> ModelResponse:
        return ModelResponse(text="Fallback worked", provider="nvidia", model=model, latency_ms=42)


def test_router_automatic_fallback() -> None:
    settings = ParadoxSettings(
        primary_provider="gemini",
        primary_model="gemini-3.1-flash-lite",
        fallback_provider="nvidia",
        fallback_model="nvidia/nemotron-3.5-bolt-e4b",
    )
    router = ModelRouter(settings)
    router.providers["gemini"] = _FailingProvider()
    router.providers["nvidia"] = _OkProvider()

    resp = asyncio.run(
        router.generate(system_prompt="test", messages=[ChatMessage(role="user", content="Hi")])
    )
    assert resp.text == "Fallback worked"
    assert resp.provider == "nvidia"
    assert resp.used_fallback is True


def test_router_emergency_backup_when_primary_and_fallback_same_failing() -> None:
    settings = ParadoxSettings(
        primary_provider="gemini",
        primary_model="gemini-3.1-flash-lite",
        fallback_provider="gemini",
        fallback_model="gemini-3.1-flash-lite",
    )
    router = ModelRouter(settings)
    router.providers["gemini"] = _FailingProvider()
    router.providers["nvidia"] = _OkProvider()

    resp = asyncio.run(
        router.generate(system_prompt="test", messages=[ChatMessage(role="user", content="Hi")])
    )
    assert resp.text == "Fallback worked"
    assert resp.provider == "nvidia"
    assert resp.used_fallback is True
