"""Multi-model AI router with hot-switching, availability checks, and fallback."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections.abc import AsyncIterator
from typing import Any

from paradox.ai.antigravity_provider import AntigravityProvider
from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError
from paradox.ai.circuit_breaker import ProviderHealthTracker
from paradox.ai.custom_provider import CustomEndpointProvider
from paradox.ai.gemini_provider import GeminiProvider
from paradox.ai.groq_provider import GroqProvider
from paradox.ai.modal_qwen_provider import ModalQwenProvider
from paradox.ai.nvidia_provider import NvidiaProvider
from paradox.config import MODEL_CATALOG, ParadoxSettings, ModelSpec, get_api_keys

logger = logging.getLogger(__name__)


class ModelRouter:
    """Routes reasoning requests across configured AI providers with automatic fallback."""

    def __init__(self, settings: ParadoxSettings) -> None:
        self.settings = settings
        keys = get_api_keys()
        self.health = ProviderHealthTracker()
        self.providers: dict[str, AIProvider] = {
            "modal_qwen": ModalQwenProvider(
                base_url=keys.get("modal_base_url", ""),
                api_key=keys.get("modal_api_key", ""),
                proxy_token_id=keys.get("modal_proxy_token_id", ""),
                proxy_token_secret=keys.get("modal_proxy_token_secret", ""),
                default_model=keys.get("llm_model", "") or "qwen4-35b-a3b",
            ),
            "expert_vision": ModalQwenProvider(
                base_url=keys.get("vision_expert_base_url", ""),
                api_key=keys.get("vision_expert_api_key", ""),
                default_model=os.environ.get("PARADOX_VISION_EXPERT_MODEL", "").strip() or "qwen4-35b-a3b",
            ),
            "gemini": GeminiProvider(keys["gemini"]),
            "nvidia": NvidiaProvider(keys["nvidia"]),
            "groq": GroqProvider(keys.get("groq", "")),
            "apex_mind": CustomEndpointProvider(
                api_key=keys.get("apex_mind", ""),
                base_url=keys.get("apex_mind_base_url", ""),
            ),
            "antigravity": AntigravityProvider(),
        }

    async def aclose(self) -> None:
        for provider in self.providers.values():
            close_fn = getattr(provider, "aclose", None)
            if close_fn is not None:
                await close_fn()

    def catalog(self) -> list[dict[str, Any]]:
        """Return all supported models annotated with availability & active state."""
        items: list[dict[str, Any]] = []
        for spec in MODEL_CATALOG:
            prov = self.providers.get(spec.provider)
            configured = bool(prov and prov.is_configured())
            items.append(
                {
                    "id": spec.id,
                    "provider": spec.provider,
                    "label": spec.label,
                    "role": spec.role,
                    "description": spec.description,
                    "configured": configured,
                    "is_primary": (
                        spec.provider == self.settings.primary_provider
                        and spec.id == self.settings.primary_model
                    ),
                    "is_fallback": (
                        spec.provider == self.settings.fallback_provider
                        and spec.id == self.settings.fallback_model
                    ),
                }
            )
        return items

    def find_model_spec(self, model_id: str) -> ModelSpec | None:
        for spec in MODEL_CATALOG:
            if spec.id == model_id:
                return spec
        return None

    def select_primary(self, provider: str, model: str) -> None:
        """Hot-swap the primary AI model without restarting the server."""
        if provider not in self.providers:
            raise ValueError(f"Unsupported provider: {provider}")
        self.settings.primary_provider = provider
        self.settings.primary_model = model

    def select_fallback(self, provider: str, model: str) -> None:
        """Hot-swap the fallback AI model."""
        if provider not in self.providers:
            raise ValueError(f"Unsupported provider: {provider}")
        self.settings.fallback_provider = provider
        self.settings.fallback_model = model

    async def check_providers(self) -> dict[str, dict[str, Any]]:
        """Run live availability checks for all registered providers."""
        status: dict[str, dict[str, Any]] = {}
        for name, prov in self.providers.items():
            ok, detail = await prov.check_health()
            status[name] = {
                "configured": prov.is_configured(),
                "healthy": ok,
                "detail": detail,
            }
        return status

    def health_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return live EWMA latency and circuit-breaker state for every attempted model."""
        return self.health.snapshot()

    def _build_text_attempts(self, reasoning_mode: bool = False) -> list[tuple[str, str, bool]]:
        attempts: list[tuple[str, str, bool]] = []
        if reasoning_mode:
            if self.settings.primary_provider == "groq" and self.settings.primary_model == "openai/gpt-oss-20b":
                attempts.append(("groq", "openai/gpt-oss-120b", False))
            else:
                attempts.append((self.settings.primary_provider, self.settings.primary_model, False))
            attempts.extend([
                ("groq", "openai/gpt-oss-120b", True),
                ("gemini", "gemini-3-flash-preview", True),
                (self.settings.fallback_provider, self.settings.fallback_model, True),
                ("gemini", "gemini-3.1-flash-lite", True),
                ("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", True),
            ])
            return self.health.rank_attempts(attempts)
        attempts.extend([
            (self.settings.primary_provider, self.settings.primary_model, False),
            (self.settings.fallback_provider, self.settings.fallback_model, True),
            ("gemini", "gemini-3.1-flash-lite", True),
            ("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", True),
            ("gemini", "gemini-3-flash-preview", True),
        ])
        return self.health.rank_attempts(attempts)

    async def generate(
        self,
        *,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        reasoning_mode: bool = False,
        patience_mode: bool = False,
    ) -> ModelResponse:
        """Send conversation to primary model, retrying transient errors before falling back.

        When ``patience_mode=True`` (for long multi-chunk builds), HTTP 429 per-minute
        token-bucket limits wait for the next minute's refill (up to 65s per wait, max 3
        refill cycles) and resume on the same model instead of aborting or downgrading early.
        """
        temp = self.settings.temperature if temperature is None else temperature
        timeout = float(self.settings.request_timeout_sec)

        attempts = self._build_text_attempts(reasoning_mode=reasoning_mode)

        errors: list[str] = []
        seen: set[tuple[str, str]] = set()
        max_retries = 4 if patience_mode else 2
        for prov_name, model_id, is_fallback in attempts:
            if (prov_name, model_id) in seen:
                continue
            seen.add((prov_name, model_id))

            provider = self.providers.get(prov_name)
            if provider is None or not provider.is_configured():
                errors.append(f"{prov_name}/{model_id}: not configured")
                continue

            for retry_idx in range(max_retries):
                t_call = time.perf_counter()
                try:
                    response = await provider.generate(
                        model=model_id,
                        system_prompt=system_prompt,
                        messages=messages,
                        temperature=temp,
                        timeout_sec=timeout,
                        tools=tools,
                    )
                    call_ms = response.latency_ms or int((time.perf_counter() - t_call) * 1000)
                    self.health.record_success(prov_name, model_id, call_ms)
                    response.used_fallback = is_fallback
                    return response
                except ProviderError as exc:
                    err_low = str(exc).lower()
                    is_daily_quota = (
                        "per day" in err_low
                        or "tpd" in err_low
                        or "rpd" in err_low
                        or (exc.retry_after is not None and exc.retry_after > 75.0)
                    )
                    is_rate_limit = (exc.status_code == 429 or "429" in err_low or "rate" in err_low) and not is_daily_quota
                    can_retry = (retry_idx < max_retries - 1) and (
                        (patience_mode and is_rate_limit) or (retry_idx == 0 and exc.is_retryable and not is_daily_quota)
                    )
                    if can_retry:
                        if patience_mode and is_rate_limit:
                            # Wait for the per-minute token bucket to refill before resuming.
                            raw_wait = exc.retry_after if exc.retry_after is not None else (20.0 * (retry_idx + 1))
                            delay = min(max(raw_wait + 1.5, 5.0), 65.0)
                            logger.info(
                                "Rate limit on %s/%s; waiting %.1fs for token refill (attempt %d/%d)",
                                prov_name,
                                model_id,
                                delay,
                                retry_idx + 1,
                                max_retries - 1,
                            )
                        else:
                            delay = min(
                                exc.retry_after if exc.retry_after is not None else (0.15 + random.uniform(0, 0.1)),
                                2.0,
                            )
                        await asyncio.sleep(delay)
                        continue
                    self.health.record_failure(
                        prov_name,
                        model_id,
                        status_code=exc.status_code,
                        is_daily_quota=is_daily_quota,
                        retry_after=exc.retry_after,
                    )
                    logger.warning("Provider attempt failed (%s/%s): %s", prov_name, model_id, exc)
                    errors.append(str(exc))
                    break

        raise ProviderError("router", "All AI providers failed: " + " | ".join(errors))

    async def stream_generate(
        self,
        *,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float | None = None,
        reasoning_mode: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream text deltas from primary model with fallback before first chunk."""
        temp = self.settings.temperature if temperature is None else temperature
        timeout = float(max(self.settings.request_timeout_sec, 30))

        attempts = self._build_text_attempts(reasoning_mode=reasoning_mode)
        errors: list[str] = []
        seen: set[tuple[str, str]] = set()
        for prov_name, model_id, is_fallback in attempts:
            if (prov_name, model_id) in seen:
                continue
            seen.add((prov_name, model_id))
            provider = self.providers.get(prov_name)
            if provider is None or not provider.is_configured():
                errors.append(f"{prov_name}/{model_id}: not configured")
                continue
            t0 = time.perf_counter()
            emitted_any = False
            try:
                async for delta in provider.stream_generate(
                    model=model_id,
                    system_prompt=system_prompt,
                    messages=messages,
                    temperature=temp,
                    timeout_sec=timeout,
                ):
                    emitted_any = True
                    yield {
                        "delta": delta,
                        "provider": prov_name,
                        "model": model_id,
                        "used_fallback": is_fallback,
                        "latency_ms": int((time.perf_counter() - t0) * 1000),
                    }
                if emitted_any:
                    self.health.record_success(prov_name, model_id, int((time.perf_counter() - t0) * 1000))
                    return
            except ProviderError as exc:
                self.health.record_failure(prov_name, model_id, status_code=exc.status_code, retry_after=exc.retry_after)
                logger.warning("Stream attempt failed (%s/%s): %s", prov_name, model_id, exc)
                errors.append(str(exc))
                if emitted_any:
                    return
        raise ProviderError("router", "All AI stream providers failed: " + " | ".join(errors))

    def _vision_attempts(self, tier: str = "fast") -> list[tuple[str, str, bool]]:
        norm_tier = (tier or "fast").strip().lower()
        if norm_tier == "expert":
            raw: list[tuple[str, str, bool]] = [
                (self.settings.vision_expert_provider, self.settings.vision_expert_model, False),
                ("gemini", "gemini-3-flash-preview", True),
                ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", True),
                (self.settings.vision_fallback_provider, self.settings.vision_fallback_model, True),
                (self.settings.vision_provider, self.settings.vision_model, True),
            ]
        else:
            raw = [
                (self.settings.vision_provider, self.settings.vision_model, False),
                (self.settings.vision_fallback_provider, self.settings.vision_fallback_model, True),
                ("gemini", "gemini-3.1-flash-lite", True),
                ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", True),
            ]
        return self.health.rank_attempts(raw)

    async def stream_analyze_image(
        self,
        *,
        prompt: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        max_tokens: int = 160,
        tier: str = "fast",
    ) -> AsyncIterator[str]:
        """Stream vision tokens from the requested tier ('fast' or 'expert') with automatic fallback."""
        norm_tier = (tier or "fast").strip().lower()
        base_timeout = float(max(self.settings.request_timeout_sec, 25))
        timeout = min(base_timeout, 20.0) if norm_tier == "expert" else base_timeout
        errors: list[str] = []
        seen: set[tuple[str, str]] = set()
        for prov_name, model_id, _is_fallback in self._vision_attempts(tier=norm_tier):
            if (prov_name, model_id) in seen:
                continue
            seen.add((prov_name, model_id))
            provider = self.providers.get(prov_name)
            if provider is None or not provider.is_configured():
                errors.append(f"{prov_name}/{model_id}: not configured")
                continue
            self.last_vision_provider = f"{prov_name}/{model_id}"
            self.last_vision_tier = norm_tier
            stream_fn = getattr(provider, "stream_analyze_image", None)
            emitted = False
            t0 = time.perf_counter()
            try:
                if stream_fn is not None:
                    async for piece in stream_fn(
                        model=model_id,
                        prompt=prompt,
                        image_bytes=image_bytes,
                        mime_type=mime_type,
                        timeout_sec=timeout,
                        max_tokens=max_tokens,
                    ):
                        emitted = True
                        yield piece
                else:
                    resp = await provider.analyze_image(
                        model=model_id,
                        prompt=prompt,
                        image_bytes=image_bytes,
                        mime_type=mime_type,
                        timeout_sec=timeout,
                    )
                    emitted = True
                    yield resp.text
                self.health.record_success(prov_name, model_id, int((time.perf_counter() - t0) * 1000))
                return
            except ProviderError as exc:
                self.health.record_failure(
                    prov_name, model_id, status_code=exc.status_code, retry_after=exc.retry_after
                )
                logger.warning("Vision stream attempt failed (%s/%s, tier=%s): %s", prov_name, model_id, norm_tier, exc)
                errors.append(str(exc))
                if emitted:
                    return
        raise ProviderError("router", "All vision providers failed: " + " | ".join(errors))

    async def analyze_image(
        self,
        *,
        prompt: str,
        image_bytes: bytes,
        mime_type: str = "image/png",
        tier: str = "fast",
    ) -> ModelResponse:
        """Analyze an image using the requested tier ('fast' or 'expert') with automatic fallback."""
        norm_tier = (tier or "fast").strip().lower()
        base_timeout = float(max(self.settings.request_timeout_sec, 30))
        timeout = min(base_timeout, 20.0) if norm_tier == "expert" else base_timeout
        attempts = self._vision_attempts(tier=norm_tier)
        errors: list[str] = []
        seen: set[tuple[str, str]] = set()
        for prov_name, model_id, is_fallback in attempts:
            if (prov_name, model_id) in seen:
                continue
            seen.add((prov_name, model_id))
            provider = self.providers.get(prov_name)
            if provider is None or not provider.is_configured():
                errors.append(f"{prov_name}/{model_id}: not configured")
                continue
            t0 = time.perf_counter()
            try:
                resp = await provider.analyze_image(
                    model=model_id,
                    prompt=prompt,
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                    timeout_sec=timeout,
                )
                call_ms = resp.latency_ms or int((time.perf_counter() - t0) * 1000)
                self.health.record_success(prov_name, model_id, call_ms)
                self.last_vision_provider = f"{prov_name}/{model_id}"
                self.last_vision_tier = norm_tier
                resp.used_fallback = is_fallback
                return resp
            except ProviderError as exc:
                self.health.record_failure(
                    prov_name, model_id, status_code=exc.status_code, retry_after=exc.retry_after
                )
                logger.warning("Vision attempt failed (%s/%s, tier=%s): %s", prov_name, model_id, norm_tier, exc)
                errors.append(str(exc))
        raise ProviderError("router", "All vision providers failed: " + " | ".join(errors))
