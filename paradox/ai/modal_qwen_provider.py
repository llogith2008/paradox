"""Modal-hosted Qwen4-35B-A3B multimodal provider (text + vision + low-latency Skydive cursor brain).

Supports Modal Proxy Auth headers (`Modal-Key`, `Modal-Secret`) alongside Bearer
`MODAL_API_KEY`, handles Qwen4's interleaved `reasoning_content`, and supports
fast non-thinking mode for System-1 Skydive cursor/action loops.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from PIL import Image

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError

# Downscale raw 1920x1080 frames to <=1280px wide before sending to Qwen-VL.
# Cuts visual input tokens ~2.25x vs 1080p while keeping 24px ribbon/taskbar icons
# crisp (~16x16px, >1 ViT patch) and preserving normalized 0..1000 coordinates.
VLM_MAX_WIDTH = int(os.environ.get("PARADOX_VLM_MAX_WIDTH", "1280") or "1280")
VLM_JPEG_QUALITY = int(os.environ.get("PARADOX_VLM_JPEG_QUALITY", "78") or "78")


def downscale_image_for_vlm(
    image_bytes: bytes,
    *,
    max_width: int = VLM_MAX_WIDTH,
    quality: int = VLM_JPEG_QUALITY,
) -> tuple[bytes, str]:
    """Resize large desktop screenshots to <=max_width JPEG to cut VLM visual tokens ~4x."""
    if not image_bytes or max_width <= 0:
        return image_bytes, "image/jpeg"
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            w, h = im.size
            if w <= 0 or h <= 0:
                return image_bytes, "image/jpeg"
            # Avoid double-JPEG compression loss on already-annotated <=max_width frames.
            if im.format == "JPEG" and w <= max_width and len(image_bytes) <= 260_000:
                return image_bytes, "image/jpeg"
            rgb = im.convert("RGB")
            if w > max_width:
                new_h = max(1, round(h * (max_width / float(w))))
                rgb = rgb.resize((max_width, new_h), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=max(40, min(92, int(quality))), optimize=True)
            out = buf.getvalue()
            return (out if out else image_bytes), "image/jpeg"
    except Exception:
        return image_bytes, "image/jpeg"


class ModalQwenProvider(AIProvider):
    """High-end multimodal Qwen4-35B-A3B provider hosted on Modal."""

    name = "modal_qwen"

    def __init__(
        self,
        *,
        base_url: str = "",
        api_key: str = "",
        proxy_token_id: str = "",
        proxy_token_secret: str = "",
        default_model: str = "",
    ) -> None:
        self.base_url = (base_url or os.environ.get("MODAL_BASE_URL", "")).strip().rstrip("/")
        self.api_key = (api_key or os.environ.get("MODAL_API_KEY", "")).strip()
        self.proxy_token_id = (proxy_token_id or os.environ.get("MODAL_PROXY_TOKEN_ID", "")).strip()
        self.proxy_token_secret = (proxy_token_secret or os.environ.get("MODAL_PROXY_TOKEN_SECRET", "")).strip()
        self.default_model = (
            default_model
            or os.environ.get("LLM_MODEL", "").strip()
            or "qwen4-35b-a3b"
        )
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
        return bool(self.base_url and self.base_url.startswith(("http://", "https://")))

    def _headers(self) -> dict[str, str]:
        hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        if self.proxy_token_id:
            hdrs["Modal-Key"] = self.proxy_token_id
        if self.proxy_token_secret:
            hdrs["Modal-Secret"] = self.proxy_token_secret
        return hdrs

    def _chat_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/chat/completions"
        return f"{self.base_url}/v1/chat/completions"

    def _models_url(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/models"
        return f"{self.base_url}/v1/models"

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "MODAL_BASE_URL not configured"
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().get(self._models_url(), headers=self._headers(), timeout=timeout_sec)
            ms = int((time.perf_counter() - t0) * 1000)
            if resp.status_code == 200:
                data = resp.json().get("data") or []
                ids = [str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")]
                return True, f"Connected ({ms} ms, models: {', '.join(ids[:3]) or self.default_model})"
            return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as exc:
            return False, str(exc)

    def _extract_text(self, msg_obj: dict[str, Any]) -> str:
        content = (msg_obj.get("content") or "").strip()
        if content:
            return content
        return (msg_obj.get("reasoning_content") or "").strip()

    async def generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 30.0,
        tools: list[dict[str, Any]] | None = None,
        enable_thinking: bool = False,
        max_tokens: int = 2048,
    ) -> ModelResponse:
        if not self.is_configured():
            raise ProviderError(self.name, "MODAL_BASE_URL is missing.")

        target_model = (model or self.default_model or "qwen4-35b-a3b").strip()
        formatted: list[dict[str, Any]] = []
        if system_prompt:
            formatted.append({"role": "system", "content": system_prompt})
        for msg in messages:
            formatted.append({"role": msg.role, "content": msg.content})

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": formatted,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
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
            raise ProviderError(
                self.name,
                f"HTTP {resp.status_code}: {resp.text[:240]}",
                resp.status_code,
                retry_after=retry_after,
            )

        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(self.name, f"Empty choices from Modal Qwen: {str(data)[:220]}")
        msg_obj = choices[0].get("message") or {}
        text = self._extract_text(msg_obj)
        usage = data.get("usage") or {}
        return ModelResponse(
            text=text,
            provider=self.name,
            model=str(data.get("model") or target_model),
            latency_ms=latency_ms,
            usage=usage,
        )

    async def stream_generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 35.0,
    ) -> AsyncIterator[str]:
        if not self.is_configured():
            raise ProviderError(self.name, "MODAL_BASE_URL is missing.")

        target_model = (model or self.default_model or "qwen4-35b-a3b").strip()
        formatted: list[dict[str, Any]] = []
        if system_prompt:
            formatted.append({"role": "system", "content": system_prompt})
        for msg in messages:
            formatted.append({"role": msg.role, "content": msg.content})

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": formatted,
            "temperature": temperature,
            "max_tokens": 2048,
            "stream": True,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            async with self._get_client().stream(
                "POST",
                self._chat_url(),
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise ProviderError(
                        self.name,
                        f"HTTP {resp.status_code}: {body.decode('utf-8', 'replace')[:240]}",
                        resp.status_code,
                    )
                async for line in resp.aiter_lines():
                    s = line.strip()
                    if not s.startswith("data:"):
                        continue
                    chunk = s[5:].strip()
                    if not chunk or chunk == "[DONE]":
                        break
                    try:
                        obj = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        yield str(piece)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Stream timed out after {timeout_sec}s: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Stream network error: {exc}") from exc

    async def stream_analyze_image(
        self,
        *,
        model: str,
        prompt: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        timeout_sec: float = 25.0,
        max_tokens: int = 160,
    ) -> AsyncIterator[str]:
        """Stream vision tokens (non-thinking) so RIL cursor actions can dispatch before EOS."""
        if not self.is_configured():
            raise ProviderError(self.name, "MODAL_BASE_URL is missing.")
        if not image_bytes:
            raise ProviderError(self.name, "Empty image payload.")
        target_model = (model or self.default_model or "qwen4-35b-a3b").strip()
        resized, out_mime = downscale_image_for_vlm(image_bytes)
        b64 = base64.b64encode(resized).decode("ascii")
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{out_mime};base64,{b64}"}},
                    ],
                }
            ],
            "temperature": 0.05,
            "max_tokens": int(max_tokens),
            "stream": True,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            async with self._get_client().stream(
                "POST",
                self._chat_url(),
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise ProviderError(
                        self.name,
                        f"HTTP {resp.status_code}: {body.decode('utf-8', 'replace')[:240]}",
                        resp.status_code,
                    )
                async for line in resp.aiter_lines():
                    s = line.strip()
                    if not s.startswith("data:"):
                        continue
                    chunk = s[5:].strip()
                    if not chunk or chunk == "[DONE]":
                        break
                    try:
                        obj = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    piece = (choices[0].get("delta") or {}).get("content")
                    if piece:
                        yield str(piece)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Vision stream timed out after {timeout_sec}s: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Vision stream network error: {exc}") from exc

    async def analyze_image(
        self,
        *,
        model: str,
        prompt: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        timeout_sec: float = 25.0,
    ) -> ModelResponse:
        """Fast multimodal vision analysis & Skydive UI coordinate grounding on Qwen4-35B-A3B."""
        if not self.is_configured():
            raise ProviderError(self.name, "MODAL_BASE_URL is missing.")
        if not image_bytes:
            raise ProviderError(self.name, "Empty image payload.")

        target_model = (model or self.default_model or "qwen4-35b-a3b").strip()
        resized, out_mime = downscale_image_for_vlm(image_bytes)
        b64 = base64.b64encode(resized).decode("ascii")
        data_uri = f"data:{out_mime};base64,{b64}"
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ],
            "temperature": 0.05,
            "max_tokens": 512,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().post(
                self._chat_url(),
                headers=self._headers(),
                json=payload,
                timeout=timeout_sec,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"Vision request timed out after {timeout_sec}s: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"Vision network error: {exc}") from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            raise ProviderError(
                self.name,
                f"HTTP {resp.status_code}: {resp.text[:240]}",
                resp.status_code,
            )
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(self.name, "No vision candidates from Modal Qwen.")
        text = self._extract_text(choices[0].get("message") or {})
        if not text:
            raise ProviderError(self.name, "Empty vision text from Modal Qwen.")
        return ModelResponse(
            text=text,
            provider=self.name,
            model=str(data.get("model") or target_model),
            latency_ms=latency_ms,
            usage=data.get("usage") or {},
        )
