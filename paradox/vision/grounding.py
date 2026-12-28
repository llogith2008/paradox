"""Hybrid System-1 / System-2 GUI Grounding (Agent S2 Mixture-of-Grounding pattern).

Escalation ladder minimizes latency and token spend:
- Tier 0: Accessibility tree (AT-SPI2) semantic element lookup — 0 LLM tokens.
- Tier 1: Local Tesseract OCR bounding-box match — 0 LLM tokens.
- Tier 2: System-2 VLM grounding fallback — handles unlabeled icons & dense UIs.
"""

from __future__ import annotations

import asyncio
import io
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from PIL import Image

ATSpiLookupFn = Callable[[str, str], Awaitable[dict[str, Any] | None]]
VLMLookupFn = Callable[[str, bytes], Awaitable[dict[str, Any] | None]]


@dataclass(frozen=True)
class GroundingResult:
    """Unified grounding output across all escalation tiers."""

    found: bool
    tier: str  # "atspi" | "ocr" | "vlm" | "none"
    x: int = 0
    y: int = 0
    bbox: tuple[int, int, int, int] | None = None
    label: str = ""
    confidence: float = 0.0
    latency_ms: float = 0.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "tier": self.tier,
            "x": self.x,
            "y": self.y,
            "bbox": list(self.bbox) if self.bbox else None,
            "label": self.label,
            "confidence": round(self.confidence, 3),
            "latency_ms": round(self.latency_ms, 2),
            "reason": self.reason,
        }


def _match_ocr_bbox(image_bytes: bytes, query: str) -> tuple[tuple[int, int, int, int], str, float] | None:
    """Locate target text phrase via local Tesseract TSV output (zero LLM tokens)."""
    import pytesseract

    q_clean = " ".join(re.findall(r"[a-z0-9]+", (query or "").lower()))
    if not q_clean:
        return None
    q_tokens = q_clean.split()

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    n = len(data.get("text", []))
    words: list[tuple[str, int, int, int, int, float]] = []
    for i in range(n):
        raw = str(data["text"][i] or "").strip()
        norm = re.sub(r"[^a-z0-9]+", "", raw.lower())
        if not norm:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = 0.0
        if conf < 25:
            continue
        l = int(data["left"][i])
        t = int(data["top"][i])
        w = int(data["width"][i])
        h = int(data["height"][i])
        words.append((norm, l, t, l + w, t + h, conf))

    if not words:
        return None

    # Exact contiguous phrase match first
    k = len(q_tokens)
    if k <= len(words):
        for i in range(len(words) - k + 1):
            window = words[i : i + k]
            if [w[0] for w in window] == q_tokens:
                l = min(w[1] for w in window)
                t = min(w[2] for w in window)
                r = max(w[3] for w in window)
                b = max(w[4] for w in window)
                avg_conf = sum(w[5] for w in window) / k / 100.0
                return (l, t, r, b), " ".join(w[0] for w in window), min(1.0, avg_conf)

    # Single-token substring fallback (e.g. button label "Submit" inside "Submit!")
    best: tuple[float, tuple[int, int, int, int], str] | None = None
    for norm, l, t, r, b, conf in words:
        if k == 1 and (q_clean == norm or q_clean in norm):
            score = (1.0 if q_clean == norm else 0.78) * (conf / 100.0)
            if best is None or score > best[0]:
                best = (score, (l, t, r, b), norm)
    if best is not None:
        return best[1], best[2], best[0]
    return None


class HybridGrounder:
    """3-tier System-1/System-2 UI grounder with per-tier telemetry."""

    def __init__(
        self,
        *,
        atspi_lookup: ATSpiLookupFn | None = None,
        vlm_lookup: VLMLookupFn | None = None,
    ) -> None:
        self._atspi_lookup = atspi_lookup
        self._vlm_lookup = vlm_lookup
        self._lock = threading.Lock()
        self._hits = {"atspi": 0, "ocr": 0, "vlm": 0, "miss": 0}
        self._total_ms = 0.0
        self._calls = 0

    def _record(self, tier: str, latency_ms: float) -> None:
        with self._lock:
            self._calls += 1
            self._total_ms += latency_ms
            if tier in self._hits:
                self._hits[tier] += 1
            else:
                self._hits["miss"] += 1

    async def locate(
        self,
        target: str,
        *,
        app_name: str = "",
        image_bytes: bytes | None = None,
        allow_vlm: bool = True,
    ) -> GroundingResult:
        """Locate a UI element using AT-SPI2 -> local OCR -> System-2 VLM."""
        t0 = time.perf_counter()

        # Tier 0: AT-SPI2 semantic accessibility tree
        if self._atspi_lookup is not None:
            try:
                hit = await self._atspi_lookup(app_name, target)
                if hit and hit.get("found"):
                    ms = (time.perf_counter() - t0) * 1000
                    self._record("atspi", ms)
                    bbox_raw = hit.get("bbox")
                    bbox = tuple(int(v) for v in bbox_raw) if isinstance(bbox_raw, (list, tuple)) and len(bbox_raw) == 4 else None
                    return GroundingResult(
                        found=True,
                        tier="atspi",
                        x=int(hit["x"]),
                        y=int(hit["y"]),
                        bbox=bbox,  # type: ignore[arg-type]
                        label=str(hit.get("label") or target),
                        confidence=float(hit.get("confidence", 0.98)),
                        latency_ms=ms,
                    )
            except Exception:
                pass

        # Tier 1: Local Tesseract OCR bounding box (zero LLM tokens)
        if image_bytes:
            try:
                ocr_hit = await asyncio.to_thread(_match_ocr_bbox, image_bytes, target)
                if ocr_hit is not None:
                    (l, t, r, b), label, conf = ocr_hit
                    ms = (time.perf_counter() - t0) * 1000
                    self._record("ocr", ms)
                    return GroundingResult(
                        found=True,
                        tier="ocr",
                        x=(l + r) // 2,
                        y=(t + b) // 2,
                        bbox=(l, t, r, b),
                        label=label,
                        confidence=conf,
                        latency_ms=ms,
                    )
            except Exception:
                pass

        # Tier 2: System-2 VLM grounding fallback
        if allow_vlm and self._vlm_lookup is not None and image_bytes:
            try:
                vlm_hit = await self._vlm_lookup(target, image_bytes)
                if vlm_hit and vlm_hit.get("found"):
                    ms = (time.perf_counter() - t0) * 1000
                    self._record("vlm", ms)
                    return GroundingResult(
                        found=True,
                        tier="vlm",
                        x=int(vlm_hit["x"]),
                        y=int(vlm_hit["y"]),
                        label=str(vlm_hit.get("label") or target),
                        confidence=float(vlm_hit.get("confidence", 0.75)),
                        latency_ms=ms,
                    )
            except Exception:
                pass

        ms = (time.perf_counter() - t0) * 1000
        self._record("miss", ms)
        return GroundingResult(
            found=False,
            tier="none",
            latency_ms=ms,
            reason=f"Target '{target}' not located by AT-SPI2, OCR, or VLM grounding.",
        )

    def stats(self) -> dict[str, Any]:
        with self._lock:
            avg_ms = (self._total_ms / self._calls) if self._calls else 0.0
            return {
                "calls": self._calls,
                "hits": dict(self._hits),
                "avg_latency_ms": round(avg_ms, 2),
                "zero_token_rate": round(
                    ((self._hits["atspi"] + self._hits["ocr"]) / self._calls) if self._calls else 0.0,
                    4,
                ),
            }
