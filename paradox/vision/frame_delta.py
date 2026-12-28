"""Skydive-inspired adaptive frame-delta streaming and ROI change detection.

Replaces naive fixed-interval full-PNG screenshot polling with perceptual
hashing and tile-level diffing so static screens skip vision uploads entirely
and localized UI updates emit compact ROI bounding boxes.
"""

from __future__ import annotations

import asyncio
import io
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image


@dataclass(frozen=True)
class FrameDelta:
    """Result of comparing an incoming screen frame against the previous frame."""

    changed: bool
    skipped: bool
    change_ratio: float
    dhash: str
    width: int
    height: int
    roi_box: tuple[int, int, int, int] | None  # (left, top, right, bottom) in pixels
    raw_bytes: int
    timestamp: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed": self.changed,
            "skipped": self.skipped,
            "change_ratio": round(self.change_ratio, 4),
            "dhash": self.dhash,
            "width": self.width,
            "height": self.height,
            "roi_box": list(self.roi_box) if self.roi_box else None,
            "raw_bytes": self.raw_bytes,
            "timestamp": self.timestamp,
            "reason": self.reason,
        }


def compute_dhash(img: Image.Image, hash_size: int = 8) -> str:
    """Compute a compact horizontal-gradient perceptual difference hash."""
    small = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = diff.flatten()
    val = 0
    for b in bits:
        val = (val << 1) | int(bool(b))
    hex_len = (hash_size * hash_size + 3) // 4
    return f"{val:0{hex_len}x}"


def hamming_distance(h1: str, h2: str) -> int:
    """Return Hamming bit distance between two equal-length hex hashes."""
    if not h1 or not h2 or len(h1) != len(h2):
        return 64
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def crop_roi_bytes(
    image_bytes: bytes,
    roi_box: tuple[int, int, int, int],
    *,
    fmt: str = "JPEG",
    quality: int = 80,
) -> bytes:
    """Crop a pixel ROI box from an image frame and return compact encoded bytes."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    l, t, r, b = roi_box
    l = max(0, min(img.width - 1, int(l)))
    t = max(0, min(img.height - 1, int(t)))
    r = max(l + 1, min(img.width, int(r)))
    b = max(t + 1, min(img.height, int(b)))
    cropped = img.crop((l, t, r, b))
    buf = io.BytesIO()
    if fmt.upper() == "PNG":
        cropped.save(buf, format="PNG")
    else:
        cropped.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


class FrameDeltaStream:
    """Stateful stream filter tracking screen deltas and byte/token savings."""

    def __init__(
        self,
        *,
        grid_size: int = 16,
        pixel_diff_threshold: float = 10.0,
        tile_change_threshold: float = 0.015,
        min_frame_change_ratio: float = 0.008,
        dhash_skip_distance: int = 1,
        roi_padding_px: int = 24,
        keyframe_interval_sec: float = 30.0,
    ) -> None:
        self.grid_size = max(4, int(grid_size))
        self.pixel_diff_threshold = float(pixel_diff_threshold)
        self.tile_change_threshold = float(tile_change_threshold)
        self.min_frame_change_ratio = float(min_frame_change_ratio)
        self.dhash_skip_distance = int(dhash_skip_distance)
        self.roi_padding_px = int(roi_padding_px)
        self.keyframe_interval_sec = float(keyframe_interval_sec)

        self._prev_gray_small: np.ndarray | None = None
        self._prev_dhash: str = ""
        self._last_keyframe_ts: float = 0.0
        self._frames_seen: int = 0
        self._frames_skipped: int = 0
        self._frames_roi: int = 0
        self._bytes_seen: int = 0
        self._bytes_emitted: int = 0
        self._last_action_mono: float | None = None

    def record_action_ts(self, now: float | None = None) -> None:
        """Record timestamp when a GUI/desktop action was dispatched (for Δt cues)."""
        self._last_action_mono = time.monotonic() if now is None else float(now)

    def elapsed_since_last_action_ms(self, now: float | None = None) -> int | None:
        """Return milliseconds elapsed since the last recorded action, or None."""
        if self._last_action_mono is None:
            return None
        ts = time.monotonic() if now is None else float(now)
        return max(0, int((ts - self._last_action_mono) * 1000))

    def delta_t_tag(self, now: float | None = None) -> str:
        """Compact FlashCUA-style elapsed-time cue injected into fast-loop prompts."""
        dt = self.elapsed_since_last_action_ms(now=now)
        return f"[Δt={dt}ms]" if dt is not None else ""

    async def wait_for_change(
        self,
        capture_fn: Callable[[], bytes],
        *,
        timeout_ms: int = 1500,
        poll_ms: int = 80,
        settle_ms: int = 160,
    ) -> dict[str, Any]:
        """Wait for the screen to change after an action and settle (replaces fixed sleep()).

        Returns dict with ``changed``, ``settled``, ``elapsed_ms``, ``polls``, and ``last_delta``.
        """
        t0 = time.monotonic()
        deadline = t0 + max(0.05, timeout_ms / 1000.0)
        poll_s = max(0.02, poll_ms / 1000.0)
        settle_s = max(0.0, settle_ms / 1000.0)

        saw_change = False
        last_change_ts = 0.0
        last_delta: FrameDelta | None = None
        polls = 0

        while True:
            raw = await asyncio.to_thread(capture_fn)
            delta = self.ingest(raw)
            polls += 1
            last_delta = delta
            now = time.monotonic()

            if polls == 1 and delta.reason == "keyframe":
                # Establish baseline if stream was empty, then wait for an actual post-action change
                if now >= deadline:
                    break
                await asyncio.sleep(poll_s)
                continue

            if delta.changed:
                saw_change = True
                last_change_ts = now
            elif saw_change and (now - last_change_ts) >= settle_s:
                return {
                    "changed": True,
                    "settled": True,
                    "elapsed_ms": int((now - t0) * 1000),
                    "polls": polls,
                    "last_delta": delta.to_dict(),
                }

            if now >= deadline:
                break
            await asyncio.sleep(poll_s)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "changed": saw_change,
            "settled": False,
            "elapsed_ms": elapsed_ms,
            "polls": polls,
            "last_delta": last_delta.to_dict() if last_delta else None,
        }

    def reset(self) -> None:
        self._prev_gray_small = None
        self._prev_dhash = ""
        self._last_keyframe_ts = 0.0
        self._frames_seen = 0
        self._frames_skipped = 0
        self._frames_roi = 0
        self._bytes_seen = 0
        self._bytes_emitted = 0

    def ingest(self, image_bytes: bytes, *, timestamp: float | None = None) -> FrameDelta:
        """Analyze an incoming PNG/JPEG frame and decide skip vs ROI vs full keyframe."""
        now = time.time() if timestamp is None else float(timestamp)
        raw_len = len(image_bytes)
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        w, h = img.size
        dhash = compute_dhash(img)

        # Downsample cleanly to a fixed grid multiple for O(1) fast tile diffing
        sample_side = self.grid_size * 8
        gray_small = np.asarray(
            img.convert("L").resize((sample_side, sample_side), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )

        self._frames_seen += 1
        self._bytes_seen += raw_len

        # First frame or periodic keyframe sync
        if self._prev_gray_small is None or (now - self._last_keyframe_ts) >= self.keyframe_interval_sec:
            self._prev_gray_small = gray_small
            self._prev_dhash = dhash
            self._last_keyframe_ts = now
            self._bytes_emitted += raw_len
            return FrameDelta(
                changed=True,
                skipped=False,
                change_ratio=1.0,
                dhash=dhash,
                width=w,
                height=h,
                roi_box=(0, 0, w, h),
                raw_bytes=raw_len,
                timestamp=now,
                reason="keyframe",
            )

        diff = np.abs(gray_small - self._prev_gray_small)
        changed_mask = diff > self.pixel_diff_threshold
        overall_ratio = float(changed_mask.mean())
        ham = hamming_distance(dhash, self._prev_dhash)

        if overall_ratio < self.min_frame_change_ratio and ham <= self.dhash_skip_distance:
            self._frames_skipped += 1
            return FrameDelta(
                changed=False,
                skipped=True,
                change_ratio=overall_ratio,
                dhash=dhash,
                width=w,
                height=h,
                roi_box=None,
                raw_bytes=raw_len,
                timestamp=now,
                reason="static_skip",
            )

        # Compute bounding box over tiles that exceeded the local change threshold
        tile = 8
        grid_mask = changed_mask.reshape(self.grid_size, tile, self.grid_size, tile).mean(axis=(1, 3))
        ys, xs = np.where(grid_mask >= self.tile_change_threshold)
        if xs.size == 0 or ys.size == 0:
            self._frames_skipped += 1
            return FrameDelta(
                changed=False,
                skipped=True,
                change_ratio=overall_ratio,
                dhash=dhash,
                width=w,
                height=h,
                roi_box=None,
                raw_bytes=raw_len,
                timestamp=now,
                reason="below_tile_threshold",
            )

        cell_w = w / self.grid_size
        cell_h = h / self.grid_size
        pad = self.roi_padding_px
        left = max(0, int(xs.min() * cell_w) - pad)
        top = max(0, int(ys.min() * cell_h) - pad)
        right = min(w, int((xs.max() + 1) * cell_w) + pad)
        bottom = min(h, int((ys.max() + 1) * cell_h) + pad)
        roi_area_frac = ((right - left) * (bottom - top)) / max(1.0, float(w * h))

        self._prev_gray_small = gray_small
        self._prev_dhash = dhash
        est_emitted = int(raw_len * min(1.0, max(0.08, roi_area_frac)))
        self._bytes_emitted += est_emitted

        if roi_area_frac < 0.65:
            self._frames_roi += 1
            reason = "roi_delta"
        else:
            self._last_keyframe_ts = now
            reason = "full_delta"

        return FrameDelta(
            changed=True,
            skipped=False,
            change_ratio=overall_ratio,
            dhash=dhash,
            width=w,
            height=h,
            roi_box=(left, top, right, bottom),
            raw_bytes=raw_len,
            timestamp=now,
            reason=reason,
        )

    def stats(self) -> dict[str, Any]:
        skip_rate = (self._frames_skipped / self._frames_seen) if self._frames_seen else 0.0
        bytes_saved = max(0, self._bytes_seen - self._bytes_emitted)
        byte_savings_rate = (bytes_saved / self._bytes_seen) if self._bytes_seen else 0.0
        return {
            "frames_seen": self._frames_seen,
            "frames_skipped": self._frames_skipped,
            "frames_roi": self._frames_roi,
            "skip_rate": round(skip_rate, 4),
            "bytes_seen": self._bytes_seen,
            "bytes_emitted_est": self._bytes_emitted,
            "bytes_saved_est": bytes_saved,
            "byte_savings_rate": round(byte_savings_rate, 4),
        }
