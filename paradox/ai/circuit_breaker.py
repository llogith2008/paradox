"""Health-aware AI provider circuit breaker and EWMA latency tracker.

Prevents repeated timeouts and wasted round-trips against degraded, rate-limited,
or quota-exhausted providers while promoting healthy low-latency models.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any


@dataclass
class _ModelHealth:
    ewma_latency_ms: float = 0.0
    consecutive_failures: int = 0
    total_ok: int = 0
    total_fail: int = 0
    open_until: float = 0.0
    last_error_code: int | None = None
    last_updated: float = 0.0


class ProviderHealthTracker:
    """Thread-safe EWMA latency + exponential-cooldown circuit breaker."""

    def __init__(
        self,
        *,
        failure_threshold: int = 2,
        base_cooldown_sec: float = 20.0,
        max_cooldown_sec: float = 300.0,
        daily_quota_cooldown_sec: float = 600.0,
        ewma_alpha: float = 0.35,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.base_cooldown_sec = float(base_cooldown_sec)
        self.max_cooldown_sec = float(max_cooldown_sec)
        self.daily_quota_cooldown_sec = float(daily_quota_cooldown_sec)
        self.ewma_alpha = float(ewma_alpha)
        self._lock = threading.Lock()
        self._stats: dict[tuple[str, str], _ModelHealth] = {}

    def _entry(self, provider: str, model: str) -> _ModelHealth:
        key = (provider, model)
        ent = self._stats.get(key)
        if ent is None:
            ent = _ModelHealth()
            self._stats[key] = ent
        return ent

    def is_available(self, provider: str, model: str, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        with self._lock:
            ent = self._stats.get((provider, model))
            if ent is None:
                return True
            return ts >= ent.open_until

    def record_success(self, provider: str, model: str, latency_ms: float, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        lat = max(0.0, float(latency_ms))
        with self._lock:
            ent = self._entry(provider, model)
            ent.total_ok += 1
            ent.consecutive_failures = 0
            ent.open_until = 0.0
            ent.last_error_code = None
            ent.last_updated = ts
            if ent.ewma_latency_ms <= 0.0:
                ent.ewma_latency_ms = lat
            else:
                a = self.ewma_alpha
                ent.ewma_latency_ms = a * lat + (1.0 - a) * ent.ewma_latency_ms

    def record_failure(
        self,
        provider: str,
        model: str,
        *,
        status_code: int | None = None,
        is_daily_quota: bool = False,
        retry_after: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        with self._lock:
            ent = self._entry(provider, model)
            ent.total_fail += 1
            ent.consecutive_failures += 1
            ent.last_error_code = status_code
            ent.last_updated = ts

            if is_daily_quota or status_code == 410:
                ent.open_until = ts + self.daily_quota_cooldown_sec
            elif ent.consecutive_failures >= self.failure_threshold:
                exp = min(ent.consecutive_failures - self.failure_threshold, 5)
                cooldown = min(self.max_cooldown_sec, self.base_cooldown_sec * (2 ** exp))
                if retry_after is not None and retry_after > 0:
                    cooldown = max(cooldown, min(self.max_cooldown_sec, float(retry_after)))
                ent.open_until = ts + cooldown

    def rank_attempts(
        self,
        attempts: list[tuple[str, str, bool]],
        *,
        now: float | None = None,
    ) -> list[tuple[str, str, bool]]:
        """Put healthy candidates ahead of open-circuit ones without dropping any fallback."""
        ts = time.monotonic() if now is None else now
        healthy: list[tuple[str, str, bool]] = []
        cooling: list[tuple[str, str, bool]] = []
        with self._lock:
            for item in attempts:
                ent = self._stats.get((item[0], item[1]))
                if ent is None or ts >= ent.open_until:
                    healthy.append(item)
                else:
                    cooling.append(item)
        return healthy + cooling

    def reset(self) -> None:
        with self._lock:
            self._stats.clear()

    def snapshot(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        ts = time.monotonic() if now is None else now
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for (prov, model), ent in sorted(self._stats.items()):
                remaining = max(0.0, ent.open_until - ts)
                out[f"{prov}/{model}"] = {
                    "ewma_latency_ms": round(ent.ewma_latency_ms, 1),
                    "total_ok": ent.total_ok,
                    "total_fail": ent.total_fail,
                    "consecutive_failures": ent.consecutive_failures,
                    "circuit_open": remaining > 0.0,
                    "cooldown_remaining_sec": round(remaining, 1),
                    "last_error_code": ent.last_error_code,
                }
        return out
