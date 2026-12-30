"""Google Gemini REST provider."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError, ToolCall

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider(AIProvider):
    """Async REST client for Google Gemini models."""

    name = "gemini"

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

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "GEMINI_API_KEY not configured"
        try:
            resp = await self._get_client().get(
                f"{GEMINI_BASE_URL}/models",
                params={"key": self._api_key},
                timeout=timeout_sec,
            )
            if resp.status_code == 200:
                count = len(resp.json().get("models", []))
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
            raise ProviderError(self.name, "GEMINI_API_KEY is missing")

        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system" or not msg.content.strip():
                continue
            role = "model" if msg.role == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": msg.content}]})

        if not contents:
            raise ProviderError(self.name, "Cannot send an empty conversation")

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": 8192,
            },
        }
        if system_prompt.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                        }
                        for t in tools
                    ]
                }
            ]

        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                f"{GEMINI_BASE_URL}/models/{model}:generateContent",
                params={"key": self._api_key},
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
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError(self.name, "No candidates returned by Gemini")

        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        tool_calls: list[ToolCall] = []
        for idx, p in enumerate(parts):
            if isinstance(p, dict) and "functionCall" in p:
                fc = p["functionCall"] or {}
                tool_calls.append(
                    ToolCall(
                        id=f"gem_tc_{idx}",
                        name=str(fc.get("name", "")).upper(),
                        args=dict(fc.get("args") or {}),
                    )
                )
        if not text and not tool_calls:
            raise ProviderError(self.name, "Empty response text from Gemini")

        usage_raw = data.get("usageMetadata", {})
        usage = {
            "input_tokens": int(usage_raw.get("promptTokenCount", 0)),
            "output_tokens": int(usage_raw.get("candidatesTokenCount", 0)),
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
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[str]:
        if not self.is_configured():
            raise ProviderError(self.name, "GEMINI_API_KEY is missing")

        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system" or not msg.content.strip():
                continue
            role = "model" if msg.role == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": msg.content}]})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": 2048},
        }
        if system_prompt.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                        }
                        for t in tools
                    ]
                }
            ]

        emitted = False
        try:
            async with self._get_client().stream(
                "POST",
                f"{GEMINI_BASE_URL}/models/{model}:streamGenerateContent",
                params={"key": self._api_key, "alt": "sse"},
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
                    cands = data.get("candidates") or []
                    if not cands:
                        continue
                    parts = cands[0].get("content", {}).get("parts", [])
                    delta = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                    if delta:
                        emitted = True
                        yield delta
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Stream timed out after {timeout_sec}s") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Stream error: {exc}") from exc

        if not emitted:
            raise ProviderError(self.name, "Empty stream from Gemini")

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
            raise ProviderError(self.name, "GEMINI_API_KEY is missing")

        b64 = base64.b64encode(image_bytes).decode("ascii")
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": mime_type, "data": b64}},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1200},
        }
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                f"{GEMINI_BASE_URL}/models/{model}:generateContent",
                params={"key": self._api_key},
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

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError(self.name, "No vision candidates returned by Gemini")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise ProviderError(self.name, "Empty vision text from Gemini")
        return ModelResponse(text=text, provider=self.name, model=model, latency_ms=latency_ms)

    async def transcribe_audio(
        self,
        *,
        model: str,
        audio_bytes: bytes,
        mime_type: str = "audio/wav",
        language_hint: str = "en-IN",
        timeout_sec: float = 15.0,
    ) -> ModelResponse:
        """Transcribe short voice commands accurately (English, Indian English, Tamil, Tanglish)."""
        if not self.is_configured():
            raise ProviderError(self.name, "GEMINI_API_KEY is missing")
        if not audio_bytes:
            raise ProviderError(self.name, "Empty audio payload")

        b64 = base64.b64encode(audio_bytes).decode("ascii")
        prompt = (
            f"Transcribe this user voice command verbatim (language hint: {language_hint}; "
            "may include Indian English, Tamil, or Tanglish). "
            "Return ONLY the spoken words with no quotes, explanation, or markdown. "
            "If there is no intelligible speech (only silence or noise), return exactly EMPTY."
        )
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": mime_type, "data": b64}},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
        }
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                f"{GEMINI_BASE_URL}/models/{model}:generateContent",
                params={"key": self._api_key},
                json=payload,
                timeout=timeout_sec,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Audio transcription timed out after {timeout_sec}s") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Network error: {exc}") from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            raise ProviderError(self.name, f"HTTP {resp.status_code}: {resp.text[:240]}", resp.status_code)

        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError(self.name, "No transcription candidates returned by Gemini")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if text.upper() == "EMPTY":
            text = ""
        return ModelResponse(text=text, provider=self.name, model=model, latency_ms=latency_ms)
