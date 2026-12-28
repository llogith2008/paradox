"""Live per-stage latency & OSWorld-Human efficiency profiler for PARADOX."""

from __future__ import annotations

import math
import threading
from collections import deque
from typing import Any

STAGES = ("capture", "diff", "encode", "upload", "ttft", "decode", "exec", "settle", "barge_in")


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def step_ratio(agent_steps: int, human_steps: int) -> float:
    """OSWorld-Human step efficiency ratio (lower is better; 1.0 == optimal human)."""
    if human_steps <= 0:
        return 1.0
    return round(max(0.0, agent_steps / human_steps), 3)


def weighted_efficiency_score(completed: bool, agent_steps: int, human_steps: int) -> float:
    """Weighted Efficiency Score (WES): rewards completion scaled by min(1, human/agent)."""
    if not completed:
        return 0.0
    if agent_steps <= 0 or human_steps <= 0:
        return 1.0
    return round(min(1.0, human_steps / agent_steps), 4)


def late_step_slowdown_ratio(step_latencies_ms: list[float]) -> float:
    """Compare mean latency of final third vs first third (detects context bloat slowdown)."""
    if len(step_latencies_ms) < 3:
        return 1.0
    third = max(1, len(step_latencies_ms) // 3)
    head = sum(step_latencies_ms[:third]) / third
    tail = sum(step_latencies_ms[-third:]) / third
    if head <= 0:
        return 1.0
    return round(tail / head, 3)


def estimate_action_tokens(text: str) -> int:
    """Conservative token count estimate (~4 chars/token; min 1 for non-empty)."""
    clean = (text or "").strip()
    if not clean:
        return 0
    return max(1, (len(clean) + 3) // 4)


class PipelineProfiler:
    """Thread-safe rolling stage-latency recorder with p50/p95/mean summaries."""

    def __init__(self, max_samples: int = 200) -> None:
        self.max_samples = max(10, int(max_samples))
        self._lock = threading.Lock()
        self._samples: dict[str, deque[float]] = {s: deque(maxlen=self.max_samples) for s in STAGES}
        self._tokens_per_action: deque[int] = deque(maxlen=self.max_samples)

    def record(self, stage: str, latency_ms: float) -> None:
        key = (stage or "").strip().lower()
        if key not in self._samples:
            self._samples[key] = deque(maxlen=self.max_samples)
        with self._lock:
            self._samples[key].append(max(0.0, float(latency_ms)))

    def record_action_tokens(self, tokens: int) -> None:
        with self._lock:
            self._tokens_per_action.append(max(0, int(tokens)))

    def snapshot(self) -> dict[str, Any]:
        stages_out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for stage, dq in sorted(self._samples.items()):
                vals = sorted(dq)
                if not vals:
                    stages_out[stage] = {"count": 0, "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
                else:
                    stages_out[stage] = {
                        "count": len(vals),
                        "mean_ms": round(sum(vals) / len(vals), 2),
                        "p50_ms": round(_percentile(vals, 50), 2),
                        "p95_ms": round(_percentile(vals, 95), 2),
                        "max_ms": round(vals[-1], 2),
                    }
            tpa = list(self._tokens_per_action)
        return {
            "stages": stages_out,
            "avg_tokens_per_action": round(sum(tpa) / len(tpa), 2) if tpa else 0.0,
            "action_samples": len(tpa),
        }


DEFAULT_PROFILER = PipelineProfiler()
