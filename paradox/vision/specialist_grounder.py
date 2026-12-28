"""Plug-and-play adapter for dedicated GUI grounding specialists.

Supports UI-TARS-7B, ShowUI, or OmniParser V2 servers exposing either:
- A simple JSON endpoint returning ``{"found": true, "x": ..., "y": ...}``
- An OpenAI-compatible ``/v1/chat/completions`` endpoint emitting coordinates.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from typing import Any

import httpx

_POINT_RE = re.compile(r"\(?\s*(\d{1,5})\s*,\s*(\d{1,5})\s*\)?")


class SpecialistGrounder:
    """Optional remote grounding specialist client wired ahead of generic VLM fallback."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_sec: float = 8.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._explicit_url = base_url
        self._explicit_key = api_key
        self._explicit_model = model
        self.timeout_sec = float(timeout_sec)
        self._transport = transport
        self._lock = threading.Lock()
        self._calls = 0
        self._hits = 0
        self._total_ms = 0.0

    @property
    def base_url(self) -> str:
        raw = self._explicit_url if self._explicit_url is not None else os.environ.get("GROUNDING_BASE_URL", "")
        return raw.strip().rstrip("/")

    @property
    def api_key(self) -> str:
        raw = self._explicit_key if self._explicit_key is not None else os.environ.get("GROUNDING_API_KEY", "")
        return raw.strip()

    @property
    def model(self) -> str:
        raw = self._explicit_model if self._explicit_model is not None else os.environ.get("GROUNDING_MODEL", "ui-tars-7b")
        return raw.strip() or "ui-tars-7b"

    def is_configured(self) -> bool:
        return bool(self.base_url and self.base_url.startswith(("http://", "https://")))

    async def locate(self, target: str, image_bytes: bytes) -> dict[str, Any] | None:
        if not self.is_configured():
            return None
        t0 = time.perf_counter()
        b64 = base64.b64encode(image_bytes).decode("ascii")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "temperature": 0.0,
            "max_tokens": 48,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Locate UI element '{target}'. Reply ONLY with pixel coordinates x,y or NOT_FOUND."},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }
            ],
        }
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self.timeout_sec) as client:
                resp = await client.post(f"{self.base_url}/v1/chat/completions", headers=headers, json=payload)
            if resp.status_code != 200:
                return None
            data = resp.json()
            # Support direct grounding servers returning {"found": true, "x": ..., "y": ...}
            if "found" in data and "x" in data and "y" in data:
                if data["found"]:
                    lat_ms = (time.perf_counter() - t0) * 1000
                    with self._lock:
                        self._calls += 1
                        self._hits += 1
                        self._total_ms += lat_ms
                    return {"found": True, "x": int(data["x"]), "y": int(data["y"]), "label": target, "confidence": float(data.get("confidence", 0.9))}
                return None

            content = ""
            choices = data.get("choices") or []
            if choices:
                content = str(choices[0].get("message", {}).get("content") or "").strip()
            if not content or "NOT_FOUND" in content.upper():
                with self._lock:
                    self._calls += 1
                    self._total_ms += (time.perf_counter() - t0) * 1000
                return None
            m = _POINT_RE.search(content)
            if m:
                lat_ms = (time.perf_counter() - t0) * 1000
                with self._lock:
                    self._calls += 1
                    self._hits += 1
                    self._total_ms += lat_ms
                return {"found": True, "x": int(m.group(1)), "y": int(m.group(2)), "label": target, "confidence": 0.88}
            # Allow JSON payload inside text
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict) and "x" in parsed and "y" in parsed:
                    lat_ms = (time.perf_counter() - t0) * 1000
                    with self._lock:
                        self._calls += 1
                        self._hits += 1
                        self._total_ms += lat_ms
                    return {"found": True, "x": int(parsed["x"]), "y": int(parsed["y"]), "label": target, "confidence": 0.88}
            except json.JSONDecodeError:
                pass
        except Exception:
            pass
        with self._lock:
            self._calls += 1
            self._total_ms += (time.perf_counter() - t0) * 1000
        return None

    def status(self) -> dict[str, Any]:
        with self._lock:
            avg_ms = (self._total_ms / self._calls) if self._calls else 0.0
            return {
                "configured": self.is_configured(),
                "base_url": self.base_url,
                "model": self.model,
                "calls": self._calls,
                "hits": self._hits,
                "avg_latency_ms": round(avg_ms, 2),
            }
