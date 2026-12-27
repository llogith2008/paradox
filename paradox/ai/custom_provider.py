"""OpenAI-compatible custom cloud endpoint provider for user-trained models (e.g. apex-mind-7b)."""

from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError


class CustomEndpointProvider(AIProvider):
    """Connects PARADOX to any OpenAI-compatible cloud endpoint hosting your own model."""

    name = "apex_mind"

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "",
        default_model: str = "apex-mind-7b",
    ) -> None:
        self.api_key = (api_key or os.environ.get("APEX_MIND_API_KEY", "")).strip()
        self.base_url = (base_url or os.environ.get("APEX_MIND_BASE_URL", "")).strip().rstrip("/")
        self.default_model = (default_model or os.environ.get("APEX_MIND_MODEL", "") or "apex-mind-7b").strip()
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _chat_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/chat/completions"
        return f"{self.base_url}/v1/chat/completions"

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "APEX_MIND_BASE_URL / APEX_MIND_API_KEY not set"
        try:
            resp = await self.generate(
                model=self.default_model,
                system_prompt="Reply with OK.",
                messages=[ChatMessage(role="user", content="ping")],
                temperature=0.0,
                timeout_sec=timeout_sec,
            )
            return bool(resp.text), f"Healthy ({resp.latency_ms} ms)"
        except ProviderError as exc:
            return False, str(exc)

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
        if not self.is_configured():
            raise ProviderError(self.name, "APEX_MIND_BASE_URL or APEX_MIND_API_KEY is missing.")

        target_model = (os.environ.get("APEX_MIND_MODEL", "").strip() or model or self.default_model)
        formatted: list[dict[str, Any]] = []
        if system_prompt:
            formatted.append({"role": "system", "content": system_prompt})
        for msg in messages:
            formatted.append({"role": msg.role, "content": msg.content})

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": formatted,
            "temperature": temperature,
            "max_tokens": 4096,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
                for t in tools
            ]
            payload["tool_choice"] = "auto"

        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                self._chat_url(),
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Request timed out after {timeout_sec}s: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Network failure: {exc}") from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            ra = resp.headers.get("retry-after")
            retry_after = float(ra) if ra and ra.replace(".", "", 1).isdigit() else None
            if retry_after is None:
                m_wait = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*s", resp.text, re.IGNORECASE)
                if m_wait:
                    retry_after = float(m_wait.group(1))
            raise ProviderError(
                self.name,
                f"HTTP {resp.status_code}: {resp.text[:240]}",
                resp.status_code,
                retry_after=retry_after,
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(self.name, f"Unexpected payload: {str(data)[:220]}")
        msg_obj = choices[0].get("message") or {}
        text = (msg_obj.get("content") or "").strip()
        usage = data.get("usage") or {}
        return ModelResponse(
            text=text,
            provider=self.name,
            model=target_model,
            latency_ms=latency_ms,
            usage={
                "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
            },
        )
