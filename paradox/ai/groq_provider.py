"""Groq LPU ultra-fast inference provider (OpenAI-compatible REST + SSE)."""

from __future__ import annotations

import json
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError

GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class GroqProvider(AIProvider):
    """Calls Groq's LPU API for sub-100ms time-to-first-token inference."""

    name = "groq"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key.strip()
        self._client: httpx.AsyncClient | None = None

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=3.0, read=25.0, write=5.0, pool=3.0),
                limits=httpx.Limits(max_keepalive_connections=12, max_connections=24, keepalive_expiry=60.0),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    async def check_health(self, timeout_sec: float = 5.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "GROQ_API_KEY not configured"
        try:
            resp = await self._get_client().get(
                f"{GROQ_BASE_URL}/models",
                headers=self._headers(),
                timeout=timeout_sec,
            )
            if resp.status_code == 200:
                return True, "Groq LPU API reachable"
            return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as exc:
            return False, f"Connection error: {exc}"

    def _build_messages(self, system_prompt: str, messages: list[ChatMessage]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if system_prompt.strip():
            out.append({"role": "system", "content": system_prompt})
        for msg in messages:
            if msg.role == "system" or not msg.content.strip():
                continue
            role = "assistant" if msg.role == "assistant" else "user"
            out.append({"role": role, "content": msg.content})
        return out

    async def generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 30.0,
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        if not self.is_configured():
            raise ProviderError(self.name, "GROQ_API_KEY is missing")

        chat_messages = self._build_messages(system_prompt, messages)
        if not chat_messages:
            raise ProviderError(self.name, "Cannot send an empty conversation")

        payload: dict[str, Any] = {
            "model": model,
            "messages": chat_messages,
            "temperature": temperature,
            "max_tokens": 8192,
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
                f"{GROQ_BASE_URL}/chat/completions",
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
            raise ProviderError(self.name, f"Unexpected Groq payload: {str(data)[:220]}")

        msg_obj = choices[0].get("message") or {}
        text = (msg_obj.get("content") or "").strip()
        tool_calls: list[dict[str, Any]] = []
        for tc in msg_obj.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                args = {}
            if fn.get("name"):
                tool_calls.append({"name": str(fn["name"]), "args": args})

        if not text and not tool_calls:
            raise ProviderError(self.name, "Groq returned empty text")

        return ModelResponse(
            text=text,
            provider=self.name,
            model=model,
            latency_ms=latency_ms,
            usage=data.get("usage") or {},
            tool_calls=tool_calls,
        )

    async def stream_generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 30.0,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str]:
        if not self.is_configured():
            raise ProviderError(self.name, "GROQ_API_KEY is missing")

        chat_messages = self._build_messages(system_prompt, messages)
        payload: dict[str, Any] = {
            "model": model,
            "messages": chat_messages,
            "temperature": temperature,
            "max_tokens": 2048,
            "stream": True,
        }
        emitted = False
        try:
            async with self._get_client().stream(
                "POST",
                f"{GROQ_BASE_URL}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                    raise ProviderError(self.name, f"HTTP {resp.status_code}: {body}", resp.status_code)
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        chunk = json.loads(raw)
                    except Exception:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content") or ""
                    if delta:
                        emitted = True
                        yield delta
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Stream timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Stream error: {exc}") from exc
        if not emitted:
            raise ProviderError(self.name, "Groq stream returned no text")
