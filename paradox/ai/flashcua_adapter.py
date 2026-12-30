"""Plug-and-play client adapter for a remote FlashCUA GPU worker.

Designed for optional self-hosted endpoints (e.g. Pranjal2041/FlashCUA running
Qwen4-35B-A3B NVFP4 on 1x B300 or DeepSeek-V4.1-Flash on 4x B300, or any
OpenAI-compatible VLM server speaking RIL). Falls back cleanly when unset.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from paradox.planner.ril import StreamingRILEvent, StreamingRILParser, parse_ril_plan
from paradox.vision.frame_delta import crop_roi_bytes

ActionCallback = Callable[[StreamingRILEvent], Awaitable[None]]


@dataclass(frozen=True)
class FlashCUAWorkerConfig:
    """Runtime configuration resolved from environment variables."""

    base_url: str = ""
    api_key: str = ""
    proxy_token_id: str = ""
    proxy_token_secret: str = ""
    model: str = "qwen4-35b-a3b"
    timeout_sec: float = 10.0
    jpeg_quality: int = 80

    @classmethod
    def from_env(cls) -> "FlashCUAWorkerConfig":
        base = (
            os.environ.get("FLASHCUA_BASE_URL", "").strip()
            or os.environ.get("MODAL_BASE_URL", "").strip()
        ).rstrip("/")
        key = (
            os.environ.get("FLASHCUA_API_KEY", "").strip()
            or os.environ.get("MODAL_API_KEY", "").strip()
        )
        model = (
            os.environ.get("FLASHCUA_MODEL", "").strip()
            or os.environ.get("LLM_MODEL", "").strip()
            or "qwen4-35b-a3b"
        )
        return cls(
            base_url=base,
            api_key=key,
            proxy_token_id=os.environ.get("MODAL_PROXY_TOKEN_ID", "").strip(),
            proxy_token_secret=os.environ.get("MODAL_PROXY_TOKEN_SECRET", "").strip(),
            model=model,
            timeout_sec=float(os.environ.get("FLASHCUA_TIMEOUT_SEC", "10.0") or 10.0),
            jpeg_quality=max(40, min(95, int(os.environ.get("FLASHCUA_JPEG_QUALITY", "80") or 80))),
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.base_url.startswith(("http://", "https://")))


def _encode_frame_b64(
    frame_bytes: bytes,
    roi_box: tuple[int, int, int, int] | None,
    quality: int,
) -> tuple[str, int]:
    if roi_box is not None:
        encoded = crop_roi_bytes(frame_bytes, roi_box, fmt="JPEG", quality=quality)
    else:
        encoded = frame_bytes
    return base64.b64encode(encoded).decode("ascii"), len(encoded)


class FlashCUAWorker:
    """Async streaming client speaking RIL over HTTP/SSE to a FlashCUA-compatible GPU worker."""

    def __init__(
        self,
        config: FlashCUAWorkerConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._explicit_config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._lock = threading.Lock()
        self._calls = 0
        self._ok = 0
        self._fail = 0
        self._total_ms = 0.0
        self._total_ttft_ms = 0.0
        self._ttft_samples = 0
        self._total_actions = 0
        self._last_health: dict[str, Any] = {"ok": None, "detail": "Not probed"}

    @property
    def config(self) -> FlashCUAWorkerConfig:
        return self._explicit_config if self._explicit_config is not None else FlashCUAWorkerConfig.from_env()

    def is_configured(self) -> bool:
        return self.config.configured

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(connect=3.0, read=self.config.timeout_sec, write=5.0, pool=3.0),
                limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=60.0),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        if self.config.api_key:
            hdrs["Authorization"] = f"Bearer {self.config.api_key}"
        if self.config.proxy_token_id:
            hdrs["Modal-Key"] = self.config.proxy_token_id
        if self.config.proxy_token_secret:
            hdrs["Modal-Secret"] = self.config.proxy_token_secret
        return hdrs

    async def check_health(self, timeout_sec: float = 4.0) -> dict[str, Any]:
        cfg = self.config
        if not cfg.configured:
            self._last_health = {"ok": False, "configured": False, "detail": "FLASHCUA_BASE_URL not configured"}
            return self._last_health
        t0 = time.perf_counter()
        try:
            resp = await self._get_client().get(f"{cfg.base_url}/v1/models", headers=self._headers(), timeout=timeout_sec)
            lat_ms = round((time.perf_counter() - t0) * 1000, 1)
            if resp.status_code == 200:
                models = [m.get("id") for m in (resp.json().get("data") or []) if isinstance(m, dict)]
                self._last_health = {
                    "ok": True,
                    "configured": True,
                    "latency_ms": lat_ms,
                    "model": cfg.model,
                    "models": models[:10],
                    "detail": f"Connected ({lat_ms} ms)",
                }
            else:
                self._last_health = {
                    "ok": False,
                    "configured": True,
                    "latency_ms": lat_ms,
                    "detail": f"HTTP {resp.status_code}",
                }
        except Exception as exc:
            self._last_health = {
                "ok": False,
                "configured": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "detail": str(exc),
            }
        return self._last_health

    async def step(
        self,
        *,
        frame_bytes: bytes,
        instruction: str,
        roi_box: tuple[int, int, int, int] | None = None,
        delta_t_ms: int | None = None,
        on_ril_event: ActionCallback | None = None,
    ) -> dict[str, Any]:
        """Run one low-latency frame -> streaming RIL action turn on the FlashCUA worker."""
        cfg = self.config
        if not cfg.configured:
            return {
                "ok": False,
                "configured": False,
                "error": "FLASHCUA_BASE_URL is not configured.",
                "actions": [],
            }

        t_start = time.perf_counter()
        t_enc0 = time.perf_counter()
        b64, encoded_len = _encode_frame_b64(frame_bytes, roi_box, cfg.jpeg_quality)
        encode_ms = round((time.perf_counter() - t_enc0) * 1000, 2)

        dt_cue = f"[Δt={int(delta_t_ms)}ms] " if delta_t_ms is not None else ""
        roi_cue = f"[roi={list(roi_box)}] " if roi_box is not None else ""
        prompt = (
            f"{dt_cue}{roi_cue}Goal: {instruction}\n"
            "Respond ONLY with compact RIL commands, e.g. «click 512,340» or «type! \"text\"» or «key enter»."
        )
        payload = {
            "model": cfg.model,
            "stream": True,
            "temperature": 0.1,
            "max_tokens": 96,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }
            ],
        }

        parser = StreamingRILParser()
        chunks: list[str] = []
        ttft_ms: float | None = None
        streamed_actions: list[dict[str, Any]] = []
        try:
            async with self._get_client().stream(
                "POST",
                f"{cfg.base_url}/v1/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=cfg.timeout_sec,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                    raise RuntimeError(f"HTTP {resp.status_code}: {body}")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        break
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {}).get("content") or ""
                    if not delta:
                        continue
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - t_start) * 1000, 2)
                    chunks.append(delta)
                    for ev in parser.feed(delta):
                        if ev.kind == "action" and ev.step is not None:
                            streamed_actions.append(ev.step)
                        if on_ril_event is not None:
                            await on_ril_event(ev)
        except Exception as exc:
            total_ms = round((time.perf_counter() - t_start) * 1000, 2)
            with self._lock:
                self._calls += 1
                self._fail += 1
                self._total_ms += total_ms
            return {
                "ok": False,
                "configured": True,
                "error": str(exc),
                "actions": [],
                "encode_ms": encode_ms,
                "total_ms": total_ms,
            }

        full_text = "".join(chunks).strip()
        if not streamed_actions and full_text:
            plan = parse_ril_plan(full_text)
            if plan:
                streamed_actions = list(plan["steps"])

        total_ms = round((time.perf_counter() - t_start) * 1000, 2)
        with self._lock:
            self._calls += 1
            self._ok += 1
            self._total_ms += total_ms
            if ttft_ms is not None:
                self._total_ttft_ms += ttft_ms
                self._ttft_samples += 1
            self._total_actions += len(streamed_actions)

        return {
            "ok": True,
            "configured": True,
            "model": cfg.model,
            "raw_text": full_text,
            "actions": streamed_actions,
            "encoded_bytes": encoded_len,
            "encode_ms": encode_ms,
            "ttft_ms": ttft_ms,
            "total_ms": total_ms,
            "roi_used": roi_box is not None,
        }

    def status(self) -> dict[str, Any]:
        cfg = self.config
        with self._lock:
            avg_ms = (self._total_ms / self._calls) if self._calls else 0.0
            avg_ttft = (self._total_ttft_ms / self._ttft_samples) if self._ttft_samples else 0.0
            return {
                "configured": cfg.configured,
                "base_url": cfg.base_url,
                "model": cfg.model,
                "calls": self._calls,
                "ok": self._ok,
                "fail": self._fail,
                "avg_total_ms": round(avg_ms, 2),
                "avg_ttft_ms": round(avg_ttft, 2),
                "total_actions": self._total_actions,
                "last_health": dict(self._last_health),
            }
