"""NVIDIA NIM OpenAI-compatible REST provider."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError, ToolCall

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"


class NvidiaProvider(AIProvider):
    """Async REST client for NVIDIA NIM models."""

    name = "nvidia"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key.strip()
        self._client: httpx.AsyncClient | None = None

    def set_api_key(self, api_key: str) -> None:
        self._api_key = api_key.strip()

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=3.5, read=25.0, write=5.0, pool=3.5),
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

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "NVIDIA_API_KEY not configured"
        try:
            resp = await self._get_client().get(
                f"{NVIDIA_BASE_URL}/models",
                headers=self._headers(),
                timeout=timeout_sec,
            )
            if resp.status_code == 200:
                count = len(resp.json().get("data", []))
                return True, f"Connected ({count} models visible)"
            return False, f"HTTP {resp.status_code}"
        except Exception as exc:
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
            raise ProviderError(self.name, "NVIDIA_API_KEY is missing")

        chat_messages: list[dict[str, str]] = []
        if system_prompt.strip():
            chat_messages.append({"role": "system", "content": system_prompt})
        for msg in messages:
            if msg.role == "system" or not msg.content.strip():
                continue
            role = "assistant" if msg.role == "assistant" else "user"
            chat_messages.append({"role": role, "content": msg.content})

        if len(chat_messages) <= (1 if system_prompt.strip() else 0):
            raise ProviderError(self.name, "Cannot send an empty conversation")

        # Reasoning/hybrid models emit thinking tokens before content; keep enough budget.
        is_reasoning = any(
            tag in model for tag in ("lightning", "kimi", "glm", "ultra", "reason", "super-vl", "qwen4")
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": chat_messages,
            "temperature": temperature,
            "max_tokens": 5200 if is_reasoning else 4096,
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

        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                f"{NVIDIA_BASE_URL}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Request timed out after {timeout_sec}s") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Network error: {exc}") from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            detail = resp.text[:240]
            ra = resp.headers.get("retry-after")
            retry_after = float(ra) if ra and ra.replace(".", "", 1).isdigit() else None
            raise ProviderError(self.name, f"HTTP {resp.status_code}: {detail}", resp.status_code, retry_after=retry_after)

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(self.name, "No choices returned by NVIDIA NIM")

        message = choices[0].get("message", {})
        text = (message.get("content") or "").strip()
        tool_calls: list[ToolCall] = []
        for idx, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                parsed_args = {}
            tool_calls.append(
                ToolCall(
                    id=str(tc.get("id") or f"nim_tc_{idx}"),
                    name=str(fn.get("name", "")).upper(),
                    args=parsed_args,
                )
            )
        if not text and not tool_calls:
            raise ProviderError(self.name, "Empty completion content returned by NVIDIA NIM")

        usage_raw = data.get("usage", {})
        usage = {
            "input_tokens": int(usage_raw.get("prompt_tokens", 0)),
            "output_tokens": int(usage_raw.get("completion_tokens", 0)),
        }
        return ModelResponse(
            text=text,
            provider=self.name,
            model=model,
            latency_ms=latency_ms,
            usage=usage,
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
    ) -> AsyncIterator[str]:
        if not self.is_configured():
            raise ProviderError(self.name, "NVIDIA_API_KEY is missing")

        chat_messages: list[dict[str, str]] = []
        if system_prompt.strip():
            chat_messages.append({"role": "system", "content": system_prompt})
        for msg in messages:
            if msg.role == "system" or not msg.content.strip():
                continue
            role = "assistant" if msg.role == "assistant" else "user"
            chat_messages.append({"role": role, "content": msg.content})

        is_reasoning = any(
            tag in model for tag in ("lightning", "kimi", "glm", "ultra", "reason", "super-vl", "qwen4")
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": chat_messages,
            "temperature": temperature,
            "max_tokens": 3200 if is_reasoning else 900,
            "stream": True,
        }
        emitted = False
        try:
            async with self._get_client().stream(
                "POST",
                f"{NVIDIA_BASE_URL}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                    raise ProviderError(self.name, f"HTTP {resp.status_code}: {body}", resp.status_code)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {}).get("content") or ""
                    if delta:
                        emitted = True
                        yield delta
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Stream timed out after {timeout_sec}s") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Stream error: {exc}") from exc

        if not emitted:
            raise ProviderError(self.name, "Empty stream from NVIDIA NIM")

    async def analyze_image(
        self,
        *,
        model: str,
        prompt: str,
        image_bytes: bytes,
        mime_type: str = "image/png",
        timeout_sec: float = 30.0,
    ) -> ModelResponse:
        if not self.is_configured():
            raise ProviderError(self.name, "NVIDIA_API_KEY is missing")

        b64 = base64.b64encode(image_bytes).decode("ascii")
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                    ],
                }
            ],
            "temperature": 0.2,
            "max_tokens": 1200,
        }
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                f"{NVIDIA_BASE_URL}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Vision request timed out after {timeout_sec}s") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Network error: {exc}") from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            raise ProviderError(self.name, f"HTTP {resp.status_code}: {resp.text[:240]}", resp.status_code)

        choices = resp.json().get("choices") or []
        if not choices:
            raise ProviderError(self.name, "No vision choices returned by NVIDIA NIM")
        text = (choices[0].get("message", {}).get("content") or "").strip()
        if not text:
            raise ProviderError(self.name, "Empty vision text returned by NVIDIA NIM")
        return ModelResponse(text=text, provider=self.name, model=model, latency_ms=latency_ms)
