"""Shared interfaces and data structures for AI model providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any


class ProviderError(RuntimeError):
    """Raised when an AI provider fails to produce a valid response."""

    def __init__(
        self,
        provider: str,
        message: str,
        status_code: int | None = None,
        *,
        retry_after: float | None = None,
    ) -> None:
        self.provider = provider
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(f"[{provider}] {message}")

    @property
    def is_retryable(self) -> bool:
        if self.status_code in {408, 429, 500, 502, 503, 504}:
            return True
        low = str(self).lower()
        return self.status_code is None and ("timed out" in low or "network error" in low)


@dataclass(frozen=True)
class ToolCall:
    """Structured tool invocation emitted by native function-calling models."""

    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChatMessage:
    """Single message in a multi-turn conversation."""

    role: str  # "user" | "assistant" | "system"
    content: str


@dataclass
class ModelResponse:
    """Normalized completion returned by any provider."""

    text: str
    provider: str
    model: str
    latency_ms: int
    used_fallback: bool = False
    usage: dict[str, int] = field(default_factory=dict)
    tool_calls: list[ToolCall] = field(default_factory=list)


class AIProvider(ABC):
    """Abstract interface implemented by every AI backend."""

    name: str

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True when credentials for this provider are present."""

    @abstractmethod
    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        """Verify live reachability of the provider API."""

    @abstractmethod
    async def generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 25.0,
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        """Generate an assistant reply for the given conversation."""

    async def stream_generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 30.0,
    ) -> AsyncIterator[str]:
        """Yield response text chunks as they arrive; defaults to single-shot generate."""
        resp = await self.generate(
            model=model,
            system_prompt=system_prompt,
            messages=messages,
            temperature=temperature,
            timeout_sec=timeout_sec,
        )
        yield resp.text

    async def analyze_image(
        self,
        *,
        model: str,
        prompt: str,
        image_bytes: bytes,
        mime_type: str = "image/png",
        timeout_sec: float = 30.0,
    ) -> ModelResponse:
        """Analyze an image using a multimodal vision model."""
        raise ProviderError(self.name, f"{self.name} does not support image analysis")
