"""Phase 2B tools: Screen capture, Vision analysis, Mouse/Keyboard automation, Camera, and OCR."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from contextlib import asynccontextmanager
from typing import Any, Callable

import numpy as np
from PIL import Image

from paradox.ai.router import ModelRouter
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.clipboard_tools import write_clipboard_sync
from paradox.tools.file_tools import _resolve_safe_path
from paradox.vision.camera import CameraManager
from paradox.vision.frame_delta import compute_dhash, hamming_distance
from paradox.vision.input_ctrl import LinuxInputController
from paradox.vision.screen import ScreenCaptureManager, VisionScreenAnalyzer, extract_ocr_text

_NO_CHANGE_WARNING = " WARNING: screen pixels did NOT visibly change after action."


def compute_frame_diff_info(
    before_bytes: bytes,
    after_bytes: bytes,
    *,
    roi_center: tuple[int, int] | None = None,
    roi_radius: int = 90,
) -> dict[str, Any]:
    """Compare two screenshots across both the full frame and an optional click ROI."""
    if not before_bytes or not after_bytes:
        return {"changed": False, "full_changed": False, "roi_changed": False, "bbox": None, "mean_diff": 0.0}
    try:
        with Image.open(io.BytesIO(before_bytes)) as b_im, Image.open(io.BytesIO(after_bytes)) as a_im:
            h1 = compute_dhash(b_im)
            h2 = compute_dhash(a_im)
            full_changed = hamming_distance(h1, h2) >= 2
            bw, bh = b_im.size
            b_gray = np.asarray(b_im.convert("L"), dtype=np.float32)
            a_gray = np.asarray(
                a_im.convert("L").resize((bw, bh), Image.Resampling.BILINEAR) if a_im.size != (bw, bh) else a_im.convert("L"),
                dtype=np.float32,
            )
            diff_full = np.abs(a_gray - b_gray)
            mean_diff = float(diff_full.mean())
            changed_frac = float((diff_full > 12.0).mean())
            changed_px = int((diff_full > 25.0).sum())
            if mean_diff >= 1.5 or changed_frac >= 0.002 or changed_px >= 40:
                full_changed = True

            roi_changed = False
            if roi_center is not None and bw > 0 and bh > 0:
                cx, cy = int(roi_center[0]), int(roi_center[1])
                r = max(16, int(roi_radius))
                x0, x1 = max(0, cx - r), min(bw, cx + r)
                y0, y1 = max(0, cy - r), min(bh, cy + r)
                if x1 > x0 and y1 > y0:
                    roi = diff_full[y0:y1, x0:x1]
                    if float(roi.mean()) >= 1.2 or float((roi > 15.0).mean()) >= 0.004:
                        roi_changed = True

            bbox: list[int] | None = None
            ys, xs = np.where(diff_full > 28.0)
            if xs.size >= 4:
                bbox = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]

            return {
                "changed": bool(full_changed or roi_changed),
                "full_changed": bool(full_changed),
                "roi_changed": bool(roi_changed),
                "bbox": bbox,
                "mean_diff": round(mean_diff, 3),
                "changed_frac": round(changed_frac, 4),
            }
    except Exception:
        return {"changed": False, "full_changed": False, "roi_changed": False, "bbox": None, "mean_diff": 0.0, "changed_frac": 0.0}


def extract_delta_roi(
    before_bytes: bytes,
    after_bytes: bytes,
    *,
    pad_frac: float = 0.18,
    min_size: int = 280,
    max_width: int = 640,
    quality: int = 72,
) -> tuple[bytes | None, list[int] | None, float]:
    """Crop a padded ROI around changed pixels between two frames.

    Returns ``(roi_jpeg_bytes, norm_roi_0_1000, changed_frac)``.
    Returns ``(None, None, changed_frac)`` when change is empty or too broad (>25%).
    """
    if not before_bytes or not after_bytes:
        return None, None, 0.0
    try:
        with Image.open(io.BytesIO(before_bytes)) as b_im, Image.open(io.BytesIO(after_bytes)) as a_im:
            aw, ah = a_im.size
            if aw < 64 or ah < 64:
                return None, None, 0.0
            a_rgb = a_im.convert("RGB")
            b_gray = np.asarray(
                b_im.convert("L").resize((aw, ah), Image.Resampling.BILINEAR) if b_im.size != (aw, ah) else b_im.convert("L"),
                dtype=np.float32,
            )
            a_gray = np.asarray(a_rgb.convert("L"), dtype=np.float32)
            diff = np.abs(a_gray - b_gray)
            changed_mask = diff > 20.0
            changed_frac = float(changed_mask.mean())
            if changed_frac < 0.001 or changed_frac > 0.25:
                return None, None, round(changed_frac, 4)
            ys, xs = np.where(changed_mask)
            if xs.size < 8:
                return None, None, round(changed_frac, 4)
            x0, x1 = int(xs.min()), int(xs.max())
            y0, y1 = int(ys.min()), int(ys.max())
            pad_x = max(int(aw * pad_frac), min_size // 2)
            pad_y = max(int(ah * pad_frac), min_size // 2)
            rx0 = max(0, x0 - pad_x)
            ry0 = max(0, y0 - pad_y)
            rx1 = min(aw, x1 + pad_x)
            ry1 = min(ah, y1 + pad_y)
            # If padded ROI covers >60% of the screen, a full global frame is better.
            if ((rx1 - rx0) * (ry1 - ry0)) / float(aw * ah) > 0.60:
                return None, None, round(changed_frac, 4)
            crop = a_rgb.crop((rx0, ry0, rx1, ry1))
            cw, ch = crop.size
            if cw > max_width > 0:
                crop = crop.resize((max_width, max(1, round(ch * (max_width / float(cw))))), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            crop.save(buf, format="JPEG", quality=max(45, min(90, int(quality))), optimize=True)
            norm_roi = [
                round((rx0 / aw) * 1000),
                round((ry0 / ah) * 1000),
                round((rx1 / aw) * 1000),
                round((ry1 / ah) * 1000),
            ]
            return buf.getvalue(), norm_roi, round(changed_frac, 4)
    except Exception:
        return None, None, 0.0


def crop_zoom_around(
    image_bytes: bytes,
    center_norm: tuple[int, int],
    *,
    radius_norm: int = 160,
    max_width: int = 640,
    quality: int = 80,
) -> tuple[bytes | None, list[int] | None]:
    """Crop a native-resolution zoomed patch around a normalized (0..1000) point.

    Used for 2x coarse-to-fine micro-refinement after a missed click on small icons.
    Returns ``(crop_jpeg_bytes, [x0_n, y0_n, x1_n, y1_n])``.
    """
    if not image_bytes or len(center_norm) != 2:
        return None, None
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            rgb = im.convert("RGB")
        w, h = rgb.size
        if w < 100 or h < 100:
            return None, None
        cx, cy = int(center_norm[0]), int(center_norm[1])
        r = max(60, min(400, int(radius_norm)))
        x0_n = max(0, cx - r)
        y0_n = max(0, cy - r)
        x1_n = min(1000, cx + r)
        y1_n = min(1000, cy + r)
        if x1_n - x0_n < 40 or y1_n - y0_n < 40:
            return None, None
        px0 = max(0, int(round((x0_n / 1000.0) * w)))
        py0 = max(0, int(round((y0_n / 1000.0) * h)))
        px1 = min(w, int(round((x1_n / 1000.0) * w)))
        py1 = min(h, int(round((y1_n / 1000.0) * h)))
        crop = rgb.crop((px0, py0, px1, py1))
        cw, ch = crop.size
        if max_width > 0 and cw > max_width:
            crop = crop.resize((max_width, max(1, round(ch * (max_width / float(cw))))), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=max(55, min(92, int(quality))), optimize=True)
        return buf.getvalue(), [x0_n, y0_n, x1_n, y1_n]
    except Exception:
        return None, None


def annotate_coordinate_grid(
    image_bytes: bytes,
    *,
    roi_norm: list[int] | None = None,
    cursor_norm: tuple[int, int] | None = None,
    som_elements: list[dict[str, Any]] | None = None,
    max_width: int = 1280,
    quality: int = 78,
) -> bytes:
    """Overlay a lightweight 0..1000 coordinate ruler grid (+ optional cursor crosshair & Set-of-Mark tags)."""
    if not image_bytes:
        return image_bytes
    try:
        from PIL import ImageDraw

        with Image.open(io.BytesIO(image_bytes)) as im:
            rgb = im.convert("RGB")
        w, h = rgb.size
        if w < 120 or h < 120:
            return image_bytes
        if max_width > 0 and w > max_width:
            h = max(1, round(h * (max_width / float(w))))
            w = max_width
            rgb = rgb.resize((w, h), Image.Resampling.BILINEAR)

        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        x0_n, y0_n, x1_n, y1_n = (
            (int(roi_norm[0]), int(roi_norm[1]), int(roi_norm[2]), int(roi_norm[3]))
            if (roi_norm and len(roi_norm) == 4)
            else (0, 0, 1000, 1000)
        )
        span_x = max(1, x1_n - x0_n)
        span_y = max(1, y1_n - y0_n)
        step = 100 if span_x >= 500 else 50

        first_x = ((x0_n + step - 1) // step) * step
        for gx in range(first_x, x1_n, step):
            px = int(round(((gx - x0_n) / float(span_x)) * w))
            if px <= 2 or px >= w - 2:
                continue
            alpha = 95 if gx % 200 == 0 else 48
            draw.line([(px, 0), (px, h)], fill=(0, 220, 255, alpha), width=1)
            lbl = str(gx)
            draw.rectangle([px - 12, 1, px + 14, 13], fill=(0, 0, 0, 175))
            draw.text((px - 10, 2), lbl, fill=(0, 245, 255, 255))

        first_y = ((y0_n + step - 1) // step) * step
        for gy in range(first_y, y1_n, step):
            py = int(round(((gy - y0_n) / float(span_y)) * h))
            if py <= 14 or py >= h - 2:
                continue
            alpha = 95 if gy % 200 == 0 else 48
            draw.line([(0, py), (w, py)], fill=(0, 220, 255, alpha), width=1)
            lbl = str(gy)
            draw.rectangle([1, py - 6, 27, py + 6], fill=(0, 0, 0, 175))
            draw.text((3, py - 5), lbl, fill=(0, 245, 255, 255))

        # Set-of-Mark (SoM) numbered tags over detected UIA / AT-SPI controls so VLMs can reply «click_id N»
        # with near-100% first-try accuracy instead of regressing raw pixel coordinates.
        if som_elements:
            for idx, el in enumerate(som_elements[:80], start=1):
                rect = el.get("norm_rect") if isinstance(el, dict) else None
                if not isinstance(rect, (list, tuple)) or len(rect) != 4:
                    continue
                ex0, ey0, ex1, ey1 = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
                if ex1 < x0_n or ex0 > x1_n or ey1 < y0_n or ey0 > y1_n:
                    continue
                bx0 = max(0, min(w - 1, int(round(((ex0 - x0_n) / float(span_x)) * w))))
                by0 = max(0, min(h - 1, int(round(((ey0 - y0_n) / float(span_y)) * h))))
                bx1 = max(bx0 + 1, min(w - 1, int(round(((ex1 - x0_n) / float(span_x)) * w))))
                by1 = max(by0 + 1, min(h - 1, int(round(((ey1 - y0_n) / float(span_y)) * h))))
                draw.rectangle([bx0, by0, bx1, by1], outline=(255, 200, 0, 185), width=1)
                tag = str(idx)
                tw = len(tag) * 6 + 4
                tx = max(0, min(w - tw - 1, bx0))
                ty = max(0, min(h - 12, by0))
                draw.rectangle([tx, ty, tx + tw, ty + 11], fill=(0, 0, 0, 215))
                draw.text((tx + 2, ty + 1), tag, fill=(255, 220, 40, 255))

        # Skydive-style live cursor feedback: draw a magenta crosshair at the last cursor position
        # so the VLM immediately sees whether the previous click landed on target or missed.
        if cursor_norm is not None and len(cursor_norm) == 2:
            cx_n, cy_n = int(cursor_norm[0]), int(cursor_norm[1])
            if x0_n <= cx_n <= x1_n and y0_n <= cy_n <= y1_n:
                cpx = int(round(((cx_n - x0_n) / float(span_x)) * w))
                cpy = int(round(((cy_n - y0_n) / float(span_y)) * h))
                draw.ellipse([cpx - 11, cpy - 11, cpx + 11, cpy + 11], outline=(255, 0, 220, 235), width=2)
                draw.line([(cpx - 16, cpy), (cpx + 16, cpy)], fill=(255, 0, 220, 235), width=2)
                draw.line([(cpx, cpy - 16), (cpx, cpy + 16)], fill=(255, 0, 220, 235), width=2)
                badge = f"@{cx_n},{cy_n}"
                bx = max(2, min(w - 64, cpx + 12))
                by = max(2, min(h - 14, cpy - 14))
                draw.rectangle([bx - 2, by - 1, bx + len(badge) * 6 + 2, by + 11], fill=(0, 0, 0, 195))
                draw.text((bx, by), badge, fill=(255, 110, 240, 255))

        out_im = Image.alpha_composite(rgb.convert("RGBA"), overlay).convert("RGB")
        buf = io.BytesIO()
        out_im.save(buf, format="JPEG", quality=max(50, min(90, int(quality))), optimize=True)
        return buf.getvalue() or image_bytes
    except Exception:
        return image_bytes


def compute_frame_changed(before_bytes: bytes, after_bytes: bytes) -> bool:
    """Return True if two screenshots differ visibly via dHash or grayscale pixel diff."""
    return bool(compute_frame_diff_info(before_bytes, after_bytes)["changed"])


def detect_canvas_bounds(img_bytes: bytes) -> list[int] | None:
    """Detect the largest contiguous bright drawing canvas rectangle ([x1, y1, x2, y2]) in pixels."""
    if not img_bytes:
        return None
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            rgb = np.asarray(im.convert("RGB"))
        h, w, _ = rgb.shape
        if w < 200 or h < 200:
            return None
        white = (rgb[:, :, 0] > 245) & (rgb[:, :, 1] > 245) & (rgb[:, :, 2] > 245)
        row_hits = np.where(white.sum(axis=1) > w * 0.45)[0]
        if row_hits.size < int(h * 0.2):
            return None
        best_r0 = best_r1 = int(row_hits[0])
        cur_r0 = prev_r = int(row_hits[0])
        for r in row_hits[1:]:
            ri = int(r)
            if ri <= prev_r + 3:
                prev_r = ri
            else:
                if (prev_r - cur_r0) > (best_r1 - best_r0):
                    best_r0, best_r1 = cur_r0, prev_r
                cur_r0 = prev_r = ri
        if (prev_r - cur_r0) > (best_r1 - best_r0):
            best_r0, best_r1 = cur_r0, prev_r
        if (best_r1 - best_r0) < int(h * 0.2):
            return None
        band = white[best_r0 : best_r1 + 1, :]
        col_hits = np.where(band.sum(axis=0) > band.shape[0] * 0.45)[0]
        if col_hits.size < int(w * 0.3):
            return None
        x0, x1 = int(col_hits[0]), int(col_hits[-1])
        if (x1 - x0) < int(w * 0.3):
            return None
        return [x0, best_r0, x1, best_r1]
    except Exception:
        return None


def _render_zoomed_crop(
    img_bytes: bytes,
    cx: int,
    cy: int,
    *,
    crop_w: int,
    crop_h: int,
    upscale: int = 2,
) -> tuple[bytes, int, int, int, int]:
    """Crop a clean zoomed region centered around (cx, cy) for normalized 0..1000 refinement."""
    with Image.open(io.BytesIO(img_bytes)) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        cw = min(w, max(240, int(crop_w)))
        ch = min(h, max(180, int(crop_h)))
        x0 = max(0, min(w - cw, int(cx) - cw // 2))
        y0 = max(0, min(h - ch, int(cy) - ch // 2))
        x1, y1 = x0 + cw, y0 + ch
        crop = rgb.crop((x0, y0, x1, y1))
        scale = max(1, min(3, int(upscale)))
        out = crop.resize((cw * scale, ch * scale), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, format="JPEG", quality=92)
        return buf.getvalue(), x0, y0, x1, y1

_RESTRICTED_PAGE_RE = re.compile(
    r"\b(proctored|certification\s+exam|final\s+exam|compliance\s+training|graded\s+quiz|recaptcha|hcaptcha|turnstile|verify\s+you\s+are\s+human)\b",
    re.IGNORECASE,
)


def register_vision_tools(
    registry: ToolRegistry,
    *,
    router: ModelRouter,
    screen_mgr: ScreenCaptureManager,
    input_ctrl: LinuxInputController,
    camera_mgr: CameraManager,
    on_camera_state: Callable[[bool], Any] | None = None,
    node_bridge: Any | None = None,
) -> None:
    """Register Phase 2B visual, input, camera, and OCR tools."""
    analyzer = VisionScreenAnalyzer(capture=screen_mgr, router=router)
    _json_block_re = re.compile(r"\{[\s\S]*\}")

    def _use_laptop() -> bool:
        if node_bridge is None:
            return False
        if hasattr(node_bridge, "should_use_laptop"):
            return bool(node_bridge.should_use_laptop())
        return bool(node_bridge.is_remote_target_active())

    def _require_laptop(tool_name: str) -> ToolResult | None:
        if _use_laptop() and not node_bridge.is_remote_target_active():
            msg = node_bridge.laptop_unavailable_error() if hasattr(node_bridge, "laptop_unavailable_error") else "Paired laptop is not connected."
            return ToolResult(ok=False, tool=tool_name, summary=msg, error=msg)
        return None

    def _save_latest_laptop_shot(img_bytes: bytes) -> tuple[str, str]:
        """Overwrite a single JPEG artifact to keep disk usage minimal."""
        try:
            screen_mgr.output_dir.mkdir(parents=True, exist_ok=True)
            out_path = screen_mgr.output_dir / "laptop_latest.jpg"
            out_path.write_bytes(img_bytes)
            return str(out_path), out_path.name
        except Exception:
            return "", ""

    @asynccontextmanager
    async def _hide_companion_during(reason: str = "action"):
        """Keep the desktop companion minimized across before-capture -> action -> settle -> after-capture."""
        sess = node_bridge.get_session() if hasattr(node_bridge, "get_session") else None
        caps = (sess.metadata.get("capabilities") or []) if (sess is not None and isinstance(sess.metadata, dict)) else []
        # Skip hide/unhide flicker when the companion window is already excluded from screen capture.
        if "exclude_from_capture" in caps:
            yield
            return
        can_hide = bool(sess is not None and sess.metadata and hasattr(node_bridge, "send_window_visibility"))
        hid = False
        if can_hide:
            try:
                hid = bool(await node_bridge.send_window_visibility(False, reason=reason))
            except Exception:
                hid = False
        if hid:
            await asyncio.sleep(0.15)
        try:
            yield
        finally:
            if can_hide:
                try:
                    await node_bridge.send_window_visibility(True, reason="done")
                except Exception:
                    pass

    async def _capture_remote_with_hide(reason: str = "screenshot") -> tuple[bool, bytes, int, int, str, str | None]:
        # Always capture a fresh frame for click grounding and vision analysis so stale stream frames
        # or uncovered/pre-action buffers never poison coordinates.
        if reason == "screenshot" and hasattr(node_bridge, "screenshot_bytes"):
            sess = node_bridge.get_session() if hasattr(node_bridge, "get_session") else None
            if sess is not None and getattr(sess, "last_full_frame_bytes", b""):
                try:
                    cached = await node_bridge.screenshot_bytes(prefer_cached=True, max_age_sec=0.8)
                    if cached[0] and cached[4].startswith("live_stream:"):
                        return cached
                except TypeError:
                    pass
        async with _hide_companion_during(reason):
            return await node_bridge.screenshot_bytes()

    async def _emit_cursor(x: int, y: int, label: str = "", action: str = "move", duration_ms: int = 900) -> None:
        if node_bridge is None or not hasattr(node_bridge, "send_overlay_cursor"):
            return
        # New Rust clients advertise 'local_overlay' and animate directly inside RPC dispatch (no duplicate ripple).
        sess = node_bridge.get_session() if hasattr(node_bridge, "get_session") else None
        caps = (sess.metadata.get("capabilities") or []) if (sess is not None and isinstance(sess.metadata, dict)) else []
        if "local_overlay" in caps:
            return
        try:
            await node_bridge.send_overlay_cursor(int(x), int(y), label=label, action=action, duration_ms=duration_ms)
        except Exception:
            pass

    async def _remote_identify_ui_target(target_description: str) -> dict[str, Any]:
        ok_s, raw, w, h, src, err = await _capture_remote_with_hide("identify_target")
        if not ok_s:
            return {"ok": False, "found": False, "error": err or "Remote screenshot failed."}
        if w <= 0 or h <= 0:
            try:
                with Image.open(io.BytesIO(raw)) as _im:
                    w, h = _im.size
            except Exception:
                return {"ok": False, "found": False, "error": "Remote screenshot dimensions missing."}
        prompt = (
            f"Locate the UI element described as: '{target_description}' on this {w}x{h} laptop screenshot.\n"
            "Return ONLY a JSON object with this exact schema:\n"
            '{"found": true/false, "confidence": 0.0-1.0, "x_norm": 0-1000, "y_norm": 0-1000, '
            '"element_label": "short label", "reason": "brief explanation"}\n'
            "Use normalized coordinates where (0,0) is top-left and (1000,1000) is bottom-right "
            "(read the cyan 0..1000 ruler ticks on the top and left edges for exact positions!). "
            "Be careful to distinguish adjacent toolbar icons (e.g. Pencil vs Fill bucket vs Eraser). "
            "If you are not sure the element is clearly visible, set found=false and confidence=0.0."
        )
        grid_raw = annotate_coordinate_grid(raw, max_width=960)
        resp = await router.analyze_image(prompt=prompt, image_bytes=grid_raw, mime_type="image/jpeg")
        match = _json_block_re.search(resp.text or "")
        if not match:
            return {"ok": False, "found": False, "error": "Vision model did not return structured coordinates.", "raw": resp.text}
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {"ok": False, "found": False, "error": "Invalid JSON coordinates from vision model."}
        found = bool(parsed.get("found"))
        confidence = float(parsed.get("confidence", 0.0))
        x_norm = float(parsed.get("x_norm", -1))
        y_norm = float(parsed.get("y_norm", -1))
        if not found or confidence < 0.55 or not (0 <= x_norm <= 1000 and 0 <= y_norm <= 1000):
            return {
                "ok": False,
                "found": False,
                "confidence": confidence,
                "reason": parsed.get("reason", "Target not confidently identified."),
            }
        px = max(0, min(w - 1, round((x_norm / 1000.0) * w)))
        py = max(0, min(h - 1, round((y_norm / 1000.0) * h)))
        label = str(parsed.get("element_label") or target_description)
        reason = str(parsed.get("reason") or "")
        refined = False

        # Pass 2: Clean 2x zoomed crop refined with VLM-native normalized 0..1000 coordinates.
        # Skip Pass 2 when Pass 1 already returned high confidence (>= 0.88) to cut latency in half.
        if w >= 640 and h >= 480 and confidence < 0.88:
            try:
                crop_w = min(w, max(440, int(w * 0.24)))
                crop_h = min(h, max(240, int(h * 0.24)))
                crop_bytes, x0, y0, x1, y1 = await asyncio.to_thread(
                    _render_zoomed_crop,
                    raw,
                    px,
                    py,
                    crop_w=crop_w,
                    crop_h=crop_h,
                    upscale=2,
                )
                refine_prompt = (
                    f"Locate the EXACT center of UI element: '{target_description}' in this zoomed image.\n"
                    "Return ONLY JSON:\n"
                    '{"found": true/false, "confidence": 0.0-1.0, "x_norm": 0-1000, "y_norm": 0-1000, '
                    '"element_label": "short label", "reason": "brief explanation"}\n'
                    "Use normalized 0-1000 coordinates relative to THIS cropped image "
                    "((0,0) is top-left, (1000,1000) is bottom-right). "
                    "If the requested element is NOT clearly visible inside this crop, set found=false."
                )
                r2 = await router.analyze_image(prompt=refine_prompt, image_bytes=crop_bytes, mime_type="image/jpeg")
                m2 = _json_block_re.search(r2.text or "")
                if m2:
                    p2 = json.loads(m2.group(0))
                    if not bool(p2.get("found")):
                        return {
                            "ok": False,
                            "found": False,
                            "confidence": float(p2.get("confidence", 0.0)),
                            "reason": p2.get("reason", f"Zoom verification did not find '{target_description}' inside x={x0}..{x1}, y={y0}..{y1}."),
                        }
                    c2 = float(p2.get("confidence", 0.0))
                    xn2 = float(p2.get("x_norm", -1))
                    yn2 = float(p2.get("y_norm", -1))
                    if c2 >= 0.65 and 0 <= xn2 <= 1000 and 0 <= yn2 <= 1000:
                        rx = round(x0 + (xn2 / 1000.0) * (x1 - x0))
                        ry = round(y0 + (yn2 / 1000.0) * (y1 - y0))
                        px = max(0, min(w - 1, rx))
                        py = max(0, min(h - 1, ry))
                        confidence = max(confidence, c2)
                        label = str(p2.get("element_label") or label)
                        reason = str(p2.get("reason") or reason)
                        refined = True
            except Exception:
                pass

        if confidence < 0.65:
            return {
                "ok": False,
                "found": False,
                "confidence": confidence,
                "reason": reason or "Target confidence below threshold after verification.",
            }

        return {
            "ok": True,
            "found": True,
            "confidence": round(confidence, 2),
            "x": px,
            "y": py,
            "width": w,
            "height": h,
            "source": src,
            "refined": refined,
            "element_label": label,
            "reason": reason,
            "_raw_bytes": raw,
        }

    async def take_screenshot() -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("SCREENSHOT")
            if blocked is not None:
                return blocked
            ok_s, raw, w, h, src, err = await _capture_remote_with_hide("screenshot")
            if not ok_s:
                msg = str(err or "Remote screenshot failed.")
                return ToolResult(ok=False, tool="SCREENSHOT", summary=msg, error=msg)
            path_str, fname = await asyncio.to_thread(_save_latest_laptop_shot, raw)
            ocr_preview = await asyncio.to_thread(extract_ocr_text, raw, 600)
            dev_id = node_bridge.default_target
            return ToolResult(
                ok=True,
                tool="SCREENSHOT",
                summary=f"Captured screenshot ({w}x{h}) from paired laptop '{dev_id}' via {src}.",
                data={
                    "device_id": dev_id,
                    "path": path_str,
                    "filename": fname,
                    "artifact_url": f"/api/vision/artifact/screenshots/{fname}" if fname else "",
                    "width": w,
                    "height": h,
                    "source": src,
                    "ocr_preview": ocr_preview,
                },
            )
        shot = await asyncio.to_thread(screen_mgr.capture_screen)
        if not shot.ok:
            return ToolResult(ok=False, tool="SCREENSHOT", summary=shot.error or "Screenshot failed.", error=shot.error)
        ocr_preview = await asyncio.to_thread(extract_ocr_text, shot.png_bytes, 600)
        fname = shot.path.name if shot.path else ""
        return ToolResult(
            ok=True,
            tool="SCREENSHOT",
            summary=f"Captured screenshot ({shot.width}x{shot.height}) via {shot.source}.",
            data={
                "path": str(shot.path) if shot.path else "",
                "filename": fname,
                "artifact_url": f"/api/vision/artifact/screenshots/{fname}" if fname else "",
                "width": shot.width,
                "height": shot.height,
                "source": shot.source,
                "ocr_preview": ocr_preview,
            },
        )

    async def vision_analysis(
        question: str = "Describe what is visible on the screen and any key UI elements.",
        image_path: str = "",
    ) -> ToolResult:
        if image_path.strip():
            try:
                resolved = _resolve_safe_path(image_path)
            except ValueError as exc:
                return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=str(exc), error=str(exc))
            if not resolved.is_file():
                return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=f"Image not found: {resolved}", error="File not found.")
            img_bytes = resolved.read_bytes()
            ext = resolved.suffix.lower()
            mime = "image/jpeg" if ext in {".jpg", ".jpeg"} else "image/png"
            info = await camera_mgr.analyze_image_bytes(
                router=router,
                image_bytes=img_bytes,
                mime_type=mime,
                question=question,
            )
            return ToolResult(
                ok=True,
                tool="VISION_ANALYSIS",
                summary=info["analysis"],
                data={"path": str(resolved), **info},
            )

        if _use_laptop():
            blocked = _require_laptop("VISION_ANALYSIS")
            if blocked is not None:
                return blocked
            ok_s, raw, w, h, src, err = await _capture_remote_with_hide("vision_analysis")
            if not ok_s:
                msg = str(err or "Remote screenshot failed.")
                return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=msg, error=msg)
            ocr_text = await asyncio.to_thread(extract_ocr_text, raw, 1800)
            canvas_bounds = await asyncio.to_thread(detect_canvas_bounds, raw)
            bounds_note = (
                f"\nDetected bright canvas bounds (exact pixels): x_min={canvas_bounds[0]}, y_min={canvas_bounds[1]}, "
                f"x_max={canvas_bounds[2]}, y_max={canvas_bounds[3]}."
                if canvas_bounds
                else ""
            )
            prompt = (
                f"Analyze this paired laptop screenshot ({w}x{h}). "
                f"User request: {question}{bounds_note}\n"
                "Be concise, accurate, and mention visible text, windows, or UI controls. "
                "When locating areas or icons, give pixel coordinates (x, y) within 0.."
                f"{w}x0..{h}."
            )
            resp = await router.analyze_image(prompt=prompt, image_bytes=raw, mime_type="image/jpeg")
            summary_text = resp.text + (
                f"\n[canvas_bounds={canvas_bounds}, screen_size={w}x{h}]" if canvas_bounds else f"\n[screen_size={w}x{h}]"
            )
            dev_id = node_bridge.default_target
            return ToolResult(
                ok=True,
                tool="VISION_ANALYSIS",
                summary=summary_text,
                data={
                    "ok": True,
                    "device_id": dev_id,
                    "width": w,
                    "height": h,
                    "canvas_bounds": canvas_bounds,
                    "source": src,
                    "analysis": resp.text,
                    "ocr_preview": ocr_text[:500],
                    "provider": resp.provider,
                    "model": resp.model,
                    "latency_ms": resp.latency_ms,
                },
            )

        res = await analyzer.analyze_screen(question)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=str(res.get("error")), error=res.get("error"))
        fname = res.get("filename", "")
        if fname:
            res["artifact_url"] = f"/api/vision/artifact/screenshots/{fname}"
        return ToolResult(
            ok=True,
            tool="VISION_ANALYSIS",
            summary=res["analysis"],
            data=res,
        )

    async def click_screen(
        target: str = "",
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
        fast: bool = False,
        verify: bool = True,
    ) -> ToolResult:
        # Capture -> Analyze -> Identify -> Validate -> Execute -> Verify
        if _use_laptop():
            blocked = _require_laptop("CLICK_SCREEN")
            if blocked is not None:
                return blocked

        chosen_x = x
        chosen_y = y
        identified: dict[str, Any] = {}
        before_raw = b""
        # Treat (0, 0) / non-positive placeholder coords as unset whenever a UI target label is provided
        # so the planner never blindly clicks the top-left (0, 0) window system menu!
        coords_missing = (
            chosen_x is None
            or chosen_y is None
            or (target.strip() and int(chosen_x) <= 0 and int(chosen_y) <= 0)
        )
        if target.strip() and coords_missing:
            identified = (
                await _remote_identify_ui_target(target.strip())
                if _use_laptop()
                else await analyzer.identify_ui_target(target.strip())
            )
            before_raw = identified.pop("_raw_bytes", b"") if isinstance(identified, dict) else b""
            if not identified.get("found"):
                return ToolResult(
                    ok=False,
                    tool="CLICK_SCREEN",
                    summary=f"Could not confidently locate '{target}' on screen ({identified.get('reason') or identified.get('error')}). Refusing blind click.",
                    error="UI target not confidently identified.",
                    data=identified,
                )
            chosen_x = int(identified["x"])
            chosen_y = int(identified["y"])

        if chosen_x is None or chosen_y is None:
            return ToolResult(
                ok=False,
                tool="CLICK_SCREEN",
                summary="Specify either a UI 'target' description or explicit (x, y) coordinates.",
                error="Missing click target or coordinates.",
            )

        if _use_laptop():
            btn = (button or "left").strip().lower()
            do_verify = bool(verify) and not (bool(fast) and not target.strip())
            if not do_verify:
                click_label = f"clicking {identified.get('element_label', target) or f'({chosen_x}, {chosen_y})'}"
                await _emit_cursor(int(chosen_x), int(chosen_y), label=click_label, action="click")
                res = await node_bridge.call_tool(
                    None,
                    "click",
                    {"x": int(chosen_x), "y": int(chosen_y), "button": btn, "double": btn == "double", "fast": True},
                )
                if not res.get("ok"):
                    err = str(res.get("error") or "Remote click failed.")
                    return ToolResult(ok=False, tool="CLICK_SCREEN", summary=err, error=err, data=res)
                return ToolResult(
                    ok=True,
                    tool="CLICK_SCREEN",
                    summary=f"Performed fast {btn} click at ({chosen_x}, {chosen_y}) on paired laptop '{res.get('device_id', '')}'.",
                    data={
                        "x": chosen_x,
                        "y": chosen_y,
                        "button": btn,
                        "fast": True,
                        "verified": False,
                        "device_id": res.get("device_id", ""),
                        "remote": res,
                    },
                )
            async with _hide_companion_during("click_action"):
                if not before_raw:
                    b_ok, b_bytes, _bw, _bh, _bsrc, _berr = await node_bridge.screenshot_bytes()
                    if b_ok and b_bytes:
                        before_raw = b_bytes
                click_label = f"clicking {identified.get('element_label', target) or f'({chosen_x}, {chosen_y})'}"
                await _emit_cursor(int(chosen_x), int(chosen_y), label=click_label, action="click")
                res = await node_bridge.call_tool(
                    None,
                    "click",
                    {"x": int(chosen_x), "y": int(chosen_y), "button": btn, "double": btn == "double", "fast": bool(fast)},
                )
                if not res.get("ok"):
                    err = str(res.get("error") or "Remote click failed.")
                    return ToolResult(ok=False, tool="CLICK_SCREEN", summary=err, error=err, data=res)
                await asyncio.sleep(0.25)
                v_ok, v_raw, _vw, _vh, _vsrc, _verr = await node_bridge.screenshot_bytes()
            v_fname = ""
            if v_ok and v_raw:
                _vp, v_fname = await asyncio.to_thread(_save_latest_laptop_shot, v_raw)
            diff_info = (
                compute_frame_diff_info(before_raw, v_raw, roi_center=(int(chosen_x), int(chosen_y)))
                if (before_raw and v_ok and v_raw)
                else {"changed": False, "bbox": None}
            )
            screen_changed = bool(diff_info["changed"])
            summary = (
                f"Performed {btn} click at ({chosen_x}, {chosen_y}) on paired laptop '{res.get('device_id', '')}'"
                + (f" on '{identified.get('element_label', target)}'" if target.strip() else "")
                + (" and verified screen state." if v_ok else ".")
                + (_NO_CHANGE_WARNING if (before_raw and v_ok and not screen_changed) else "")
            )
            return ToolResult(
                ok=True,
                tool="CLICK_SCREEN",
                summary=summary,
                data={
                    "x": chosen_x,
                    "y": chosen_y,
                    "button": btn,
                    "device_id": res.get("device_id", ""),
                    "identified": identified,
                    "verified": v_ok,
                    "screen_changed": screen_changed,
                    "changed_bbox": diff_info.get("bbox"),
                    "artifact_url": f"/api/vision/artifact/screenshots/{v_fname}" if v_fname else "",
                    "remote": res,
                },
            )

        local_before = await asyncio.to_thread(screen_mgr.capture_screen, False)
        ok, err = await asyncio.to_thread(input_ctrl.click, int(chosen_x), int(chosen_y), button)
        if not ok:
            return ToolResult(ok=False, tool="CLICK_SCREEN", summary=f"Click failed: {err}", error=err)

        # Verify screen after action
        await asyncio.sleep(0.25)
        verify_shot = await asyncio.to_thread(screen_mgr.capture_screen)
        verify_fname = verify_shot.path.name if verify_shot.ok and verify_shot.path else ""
        screen_changed = (
            compute_frame_changed(local_before.png_bytes, verify_shot.png_bytes)
            if (local_before.ok and verify_shot.ok)
            else False
        )
        return ToolResult(
            ok=True,
            tool="CLICK_SCREEN",
            summary=f"Performed {button} click at ({chosen_x}, {chosen_y})"
            + (f" on '{identified.get('element_label', target)}'" if target.strip() else "")
            + (" and verified screen state." if verify_shot.ok else ".")
            + (_NO_CHANGE_WARNING if (local_before.ok and verify_shot.ok and not screen_changed) else ""),
            data={
                "x": chosen_x,
                "y": chosen_y,
                "button": button,
                "identified": identified,
                "verified": verify_shot.ok,
                "screen_changed": screen_changed,
                "artifact_url": f"/api/vision/artifact/screenshots/{verify_fname}" if verify_fname else "",
            },
        )

    async def move_mouse(x: int, y: int) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("MOVE_MOUSE")
            if blocked is not None:
                return blocked
            await _emit_cursor(int(x), int(y), label=f"moving to ({int(x)}, {int(y)})", action="move")
            res = await node_bridge.call_tool(None, "move_mouse", {"x": int(x), "y": int(y)})
            if not res.get("ok"):
                err = str(res.get("error") or "Remote cursor move failed.")
                return ToolResult(ok=False, tool="MOVE_MOUSE", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="MOVE_MOUSE",
                summary=f"Moved cursor to ({int(x)}, {int(y)}) on paired laptop '{res.get('device_id', '')}'.",
                data={"x": int(x), "y": int(y), "device_id": res.get("device_id", ""), "remote": res},
            )
        mover = getattr(input_ctrl, "move_mouse", None) or getattr(input_ctrl, "move", None)
        if mover is None:
            return ToolResult(ok=False, tool="MOVE_MOUSE", summary="Cursor movement requires a connected paired laptop.", error="Unsupported locally.")
        res_m = await asyncio.to_thread(mover, int(x), int(y))
        if isinstance(res_m, tuple):
            ok, err = res_m
        else:
            ok, err = bool(res_m), ""
        if not ok:
            return ToolResult(ok=False, tool="MOVE_MOUSE", summary=f"Move mouse failed: {err}", error=err)
        return ToolResult(ok=True, tool="MOVE_MOUSE", summary=f"Moved cursor to ({int(x)}, {int(y)}).", data={"x": int(x), "y": int(y)})

    async def drag_mouse(
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        button: str = "left",
        steps: int = 14,
        label: str = "",
    ) -> ToolResult:
        btn = (button or "left").strip().lower()
        if btn not in {"left", "right", "middle"}:
            btn = "left"
        clamped_steps = max(1, min(100, int(steps)))
        ix1, iy1, ix2, iy2 = int(x1), int(y1), int(x2), int(y2)
        if _use_laptop():
            blocked = _require_laptop("DRAG_MOUSE")
            if blocked is not None:
                return blocked
            async with _hide_companion_during("drag_action"):
                b_ok, b_raw, _bw, _bh, _bsrc, _berr = await node_bridge.screenshot_bytes()
                await _emit_cursor(ix1, iy1, label=label or f"dragging to ({ix2}, {iy2})", action="drag")
                res = await node_bridge.call_tool(
                    None,
                    "drag_mouse",
                    {"x1": ix1, "y1": iy1, "x2": ix2, "y2": iy2, "button": btn, "steps": clamped_steps},
                )
                if not res.get("ok"):
                    err = str(res.get("error") or "Remote drag failed.")
                    return ToolResult(ok=False, tool="DRAG_MOUSE", summary=err, error=err, data=res)
                await asyncio.sleep(0.2)
                v_ok, v_raw, _vw, _vh, _vsrc, _verr = await node_bridge.screenshot_bytes()
            v_fname = ""
            if v_ok and v_raw:
                _vp, v_fname = await asyncio.to_thread(_save_latest_laptop_shot, v_raw)
            diff_info = (
                compute_frame_diff_info(b_raw, v_raw)
                if (b_ok and b_raw and v_ok and v_raw)
                else {"changed": False, "bbox": None}
            )
            screen_changed = bool(diff_info["changed"])
            bbox = diff_info.get("bbox")
            bbox_note = f" Changed region: {bbox}." if bbox else ""
            summary = (
                f"Dragged ({ix1}, {iy1}) -> ({ix2}, {iy2}) ({btn}) on paired laptop '{res.get('device_id', '')}'."
                + bbox_note
                + (_NO_CHANGE_WARNING if (b_ok and v_ok and not screen_changed) else "")
            )
            return ToolResult(
                ok=True,
                tool="DRAG_MOUSE",
                summary=summary,
                data={
                    "x1": ix1,
                    "y1": iy1,
                    "x2": ix2,
                    "y2": iy2,
                    "button": btn,
                    "steps": clamped_steps,
                    "label": label,
                    "device_id": res.get("device_id", ""),
                    "verified": v_ok,
                    "screen_changed": screen_changed,
                    "changed_bbox": bbox,
                    "artifact_url": f"/api/vision/artifact/screenshots/{v_fname}" if v_fname else "",
                    "remote": res,
                },
            )
        dragger = getattr(input_ctrl, "drag_mouse", None) or getattr(input_ctrl, "drag", None)
        if dragger is None:
            return ToolResult(
                ok=False,
                tool="DRAG_MOUSE",
                summary="Mouse drag requires a connected paired laptop (local input controller has no drag support).",
                error="Unsupported locally.",
            )
        local_before = await asyncio.to_thread(screen_mgr.capture_screen, False)
        res_d = await asyncio.to_thread(dragger, ix1, iy1, ix2, iy2, btn, clamped_steps)
        ok, err = res_d if isinstance(res_d, tuple) else (bool(res_d), "")
        if not ok:
            return ToolResult(ok=False, tool="DRAG_MOUSE", summary=f"Drag failed: {err}", error=err)
        await asyncio.sleep(0.2)
        verify_shot = await asyncio.to_thread(screen_mgr.capture_screen)
        screen_changed = (
            compute_frame_changed(local_before.png_bytes, verify_shot.png_bytes)
            if (local_before.ok and verify_shot.ok)
            else False
        )
        return ToolResult(
            ok=True,
            tool="DRAG_MOUSE",
            summary=f"Dragged ({ix1}, {iy1}) -> ({ix2}, {iy2}) ({btn})."
            + (_NO_CHANGE_WARNING if (local_before.ok and verify_shot.ok and not screen_changed) else ""),
            data={
                "x1": ix1,
                "y1": iy1,
                "x2": ix2,
                "y2": iy2,
                "button": btn,
                "steps": clamped_steps,
                "screen_changed": screen_changed,
            },
        )

    async def draw_path(
        points: list[list[int]],
        button: str = "left",
        steps_per_segment: int = 4,
        label: str = "",
    ) -> ToolResult:
        if not isinstance(points, list) or len(points) < 2:
            return ToolResult(
                ok=False,
                tool="DRAW_PATH",
                summary="DRAW_PATH requires a 'points' list with at least two [x, y] coordinates.",
                error="Invalid points list.",
            )
        clean_pts: list[list[int]] = []
        for pt in points[:500]:
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                return ToolResult(
                    ok=False,
                    tool="DRAW_PATH",
                    summary="Each point in DRAW_PATH must be a [x, y] coordinate pair.",
                    error="Invalid point entry.",
                )
            try:
                clean_pts.append([int(pt[0]), int(pt[1])])
            except (TypeError, ValueError):
                return ToolResult(
                    ok=False,
                    tool="DRAW_PATH",
                    summary="DRAW_PATH coordinates must be integers.",
                    error="Non-integer coordinate.",
                )
        btn = (button or "left").strip().lower()
        if btn not in {"left", "right", "middle"}:
            btn = "left"
        clamped_steps = max(1, min(25, int(steps_per_segment)))
        if _use_laptop():
            blocked = _require_laptop("DRAW_PATH")
            if blocked is not None:
                return blocked
            async with _hide_companion_during("draw_action"):
                b_ok, b_raw, _bw, _bh, _bsrc, _berr = await node_bridge.screenshot_bytes()
                await _emit_cursor(
                    clean_pts[0][0],
                    clean_pts[0][1],
                    label=label or f"drawing path ({len(clean_pts)} pts)",
                    action="draw",
                )
                res = await node_bridge.call_tool(
                    None,
                    "draw_path",
                    {"points": clean_pts, "button": btn, "steps_per_segment": clamped_steps},
                )
                if not res.get("ok"):
                    err = str(res.get("error") or "Remote draw_path failed.")
                    return ToolResult(ok=False, tool="DRAW_PATH", summary=err, error=err, data=res)
                await asyncio.sleep(0.2)
                v_ok, v_raw, _vw, _vh, _vsrc, _verr = await node_bridge.screenshot_bytes()
            v_fname = ""
            if v_ok and v_raw:
                _vp, v_fname = await asyncio.to_thread(_save_latest_laptop_shot, v_raw)
            diff_info = (
                compute_frame_diff_info(b_raw, v_raw)
                if (b_ok and b_raw and v_ok and v_raw)
                else {"changed": False, "bbox": None}
            )
            screen_changed = bool(diff_info["changed"])
            bbox = diff_info.get("bbox")
            bbox_note = f" Changed region: {bbox}." if bbox else ""
            summary = (
                f"Drew path across {len(clean_pts)} point(s) on paired laptop '{res.get('device_id', '')}'."
                + bbox_note
                + (_NO_CHANGE_WARNING if (b_ok and v_ok and not screen_changed) else "")
            )
            return ToolResult(
                ok=True,
                tool="DRAW_PATH",
                summary=summary,
                data={
                    "points_count": len(clean_pts),
                    "button": btn,
                    "steps_per_segment": clamped_steps,
                    "label": label,
                    "device_id": res.get("device_id", ""),
                    "verified": v_ok,
                    "screen_changed": screen_changed,
                    "changed_bbox": bbox,
                    "artifact_url": f"/api/vision/artifact/screenshots/{v_fname}" if v_fname else "",
                    "remote": res,
                },
            )
        drawer = getattr(input_ctrl, "draw_path", None)
        if drawer is None:
            return ToolResult(
                ok=False,
                tool="DRAW_PATH",
                summary="DRAW_PATH requires a connected paired laptop (local input controller has no draw_path support).",
                error="Unsupported locally.",
            )
        local_before = await asyncio.to_thread(screen_mgr.capture_screen, False)
        res_d = await asyncio.to_thread(drawer, clean_pts, btn, clamped_steps)
        ok, err = res_d if isinstance(res_d, tuple) else (bool(res_d), "")
        if not ok:
            return ToolResult(ok=False, tool="DRAW_PATH", summary=f"Draw path failed: {err}", error=err)
        await asyncio.sleep(0.2)
        verify_shot = await asyncio.to_thread(screen_mgr.capture_screen)
        screen_changed = (
            compute_frame_changed(local_before.png_bytes, verify_shot.png_bytes)
            if (local_before.ok and verify_shot.ok)
            else False
        )
        return ToolResult(
            ok=True,
            tool="DRAW_PATH",
            summary=f"Drew path across {len(clean_pts)} point(s)."
            + (_NO_CHANGE_WARNING if (local_before.ok and verify_shot.ok and not screen_changed) else ""),
            data={"points_count": len(clean_pts), "button": btn, "screen_changed": screen_changed},
        )

    async def type_text(
        text: str,
        auto_indent_editor: bool = False,
        paste_fast: bool = False,
        press_enter: bool = False,
        target: str = "",
    ) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("TYPE_TEXT")
            if blocked is not None:
                return blocked
            t_low = (target or "").strip().lower()
            if t_low and any(k in t_low for k in ("address bar", "url bar", "location bar")):
                await node_bridge.call_tool(None, "press_key", {"keys": "ctrl+l"})
                await asyncio.sleep(0.1)
            use_paste = bool(paste_fast) or (len(text) >= 128 and "\n" in text)
            res = await node_bridge.call_tool(None, "type_text", {"text": text, "paste_fast": use_paste})
            if not res.get("ok"):
                err = str(res.get("error") or "Remote type failed.")
                return ToolResult(ok=False, tool="TYPE_TEXT", summary=err, error=err, data=res)
            if press_enter:
                await node_bridge.call_tool(None, "press_key", {"keys": "enter"})
            return ToolResult(
                ok=True,
                tool="TYPE_TEXT",
                summary=f"Typed {len(text)} character(s){' + Enter' if press_enter else ''} on paired laptop '{res.get('device_id', '')}'.",
                data={"length": len(text), "paste_fast": use_paste, "press_enter": bool(press_enter), "device_id": res.get("device_id", ""), "remote": res},
            )
        ok, err = await asyncio.to_thread(input_ctrl.type_code_text, text, auto_indent_editor=bool(auto_indent_editor))
        if not ok:
            return ToolResult(ok=False, tool="TYPE_TEXT", summary=f"Type failed: {err}", error=err)
        if press_enter:
            await asyncio.to_thread(input_ctrl.press_key, "enter")
        return ToolResult(ok=True, tool="TYPE_TEXT", summary=f"Typed {len(text)} character(s){' + Enter' if press_enter else ''}.", data={"length": len(text), "press_enter": bool(press_enter)})

    async def screen_type_answer(
        text: str = "",
        question: str = "Solve the visible practice coding/text question concisely and provide ONLY the exact answer/code to enter.",
        target: str = "answer input field or code editor",
        method: str = "type",
        auto_indent_editor: bool = True,
        x: int | None = None,
        y: int | None = None,
        _confirmed: bool = False,
    ) -> ToolResult:
        laptop_active = _use_laptop()
        if laptop_active:
            blocked = _require_laptop("SCREEN_TYPE_ANSWER")
            if blocked is not None:
                return blocked
            ok_s, img_bytes, _sw, _sh, _ssrc, s_err = await node_bridge.screenshot_bytes()
            if not ok_s:
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=str(s_err or "Screen capture failed."), error=s_err)
            img_mime = "image/jpeg"
        else:
            shot = await asyncio.to_thread(screen_mgr.capture_screen)
            if not shot.ok:
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=shot.error or "Screen capture failed.", error=shot.error)
            img_bytes = shot.png_bytes
            img_mime = "image/png"

        ocr_txt = await asyncio.to_thread(extract_ocr_text, img_bytes, 2500)
        if _RESTRICTED_PAGE_RE.search(ocr_txt):
            return ToolResult(
                ok=False,
                tool="SCREEN_TYPE_ANSWER",
                summary="Refused: this appears to be a graded/proctored exam, compliance quiz, or CAPTCHA check.",
                error="Restricted exam or anti-bot check detected.",
            )

        answer_text = text.strip()
        if not answer_text:
            try:
                solved = await router.analyze_image(
                    prompt=f"{question}\nReply with ONLY the exact clean code or answer text (no extra explanation).",
                    image_bytes=img_bytes,
                    mime_type=img_mime,
                    tier="expert",
                )
            except TypeError:
                solved = await router.analyze_image(
                    prompt=f"{question}\nReply with ONLY the exact clean code or answer text (no extra explanation).",
                    image_bytes=img_bytes,
                    mime_type=img_mime,
                )
            answer_text = re.sub(r"^```[a-zA-Z0-9_-]*\n|\n```$", "", solved.text.strip()).strip()
            if not answer_text:
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary="Could not generate a clear answer from the screen.", error="Empty answer.")

        chosen_x, chosen_y = x, y
        identified: dict[str, Any] = {}
        if chosen_x is None or chosen_y is None or (int(chosen_x) <= 0 and int(chosen_y) <= 0):
            identified = (
                await _remote_identify_ui_target(target.strip() or "answer input field")
                if laptop_active
                else await analyzer.identify_ui_target(target.strip() or "answer input field")
            )
            if not identified.get("found"):
                return ToolResult(
                    ok=False,
                    tool="SCREEN_TYPE_ANSWER",
                    summary=f"Could not locate '{target}' on screen ({identified.get('reason') or identified.get('error')}). Answer ready:\n{answer_text}",
                    error="Answer box not located.",
                    data={"answer": answer_text, "identified": identified},
                )
            chosen_x, chosen_y = int(identified["x"]), int(identified["y"])

        mode = method.strip().lower()
        if mode not in {"type", "paste"}:
            mode = "type"

        if not _confirmed:
            preview = answer_text[:140].replace("\n", " ") + ("..." if len(answer_text) > 140 else "")
            return ToolResult(
                ok=False,
                tool="SCREEN_TYPE_ANSWER",
                summary=f"Confirmation required before clicking ({chosen_x}, {chosen_y}) and entering answer via {mode}.",
                requires_confirmation=True,
                confirmation_prompt=f"Click '{target}' at ({chosen_x}, {chosen_y}) and {mode} answer: \"{preview}\"?",
                data={"x": chosen_x, "y": chosen_y, "method": mode, "answer": answer_text},
            )

        if laptop_active:
            c_res = await node_bridge.call_tool(None, "click", {"x": int(chosen_x), "y": int(chosen_y), "button": "left"})
            if not c_res.get("ok"):
                err = str(c_res.get("error") or "Remote click failed.")
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Click failed: {err}", error=err)
            await asyncio.sleep(0.25)
            if mode == "paste":
                cb_res = await node_bridge.call_tool(None, "clipboard_set", {"text": answer_text})
                if not cb_res.get("ok"):
                    return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Clipboard copy failed: {cb_res.get('error')}", error=cb_res.get("error"))
                t_res = await node_bridge.call_tool(None, "press_key", {"keys": "ctrl+v"})
            else:
                t_res = await node_bridge.call_tool(None, "type_text", {"text": answer_text})
            if not t_res.get("ok"):
                err = str(t_res.get("error") or "Remote typing failed.")
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Typing answer failed: {err}", error=err)
            await asyncio.sleep(0.3)
            v_ok, v_raw, _vw, _vh, _vsrc, _verr = await node_bridge.screenshot_bytes()
            v_fname = ""
            if v_ok and v_raw:
                _vp, v_fname = await asyncio.to_thread(_save_latest_laptop_shot, v_raw)
            return ToolResult(
                ok=True,
                tool="SCREEN_TYPE_ANSWER",
                summary=f"Clicked ({chosen_x}, {chosen_y}) on paired laptop and entered {len(answer_text)} character(s) via {mode}.",
                data={
                    "x": chosen_x,
                    "y": chosen_y,
                    "method": mode,
                    "chars": len(answer_text),
                    "verified": v_ok,
                    "artifact_url": f"/api/vision/artifact/screenshots/{v_fname}" if v_fname else "",
                },
            )

        sw, sh = int(identified.get("width") or 0), int(identified.get("height") or 0)
        click_kw = {"screen_w": sw, "screen_h": sh} if sw > 0 and sh > 0 else {}
        ok_click, click_err = await asyncio.to_thread(input_ctrl.click, int(chosen_x), int(chosen_y), "left", **click_kw)
        if not ok_click:
            return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Click failed: {click_err}", error=click_err)
        await asyncio.sleep(0.25)

        if mode == "paste":
            cb_res = await asyncio.to_thread(write_clipboard_sync, answer_text)
            if not cb_res.get("ok"):
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Clipboard copy failed: {cb_res.get('error')}", error=cb_res.get("error"))
            ok_type, type_err = await asyncio.to_thread(input_ctrl.press_key, "ctrl+v")
        else:
            ok_type, type_err = await asyncio.to_thread(
                input_ctrl.type_code_text,
                answer_text,
                auto_indent_editor=bool(auto_indent_editor),
            )

        if not ok_type:
            return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Typing answer failed: {type_err}", error=type_err)

        await asyncio.sleep(0.3)
        verify_shot = await asyncio.to_thread(screen_mgr.capture_screen)
        verify_fname = verify_shot.path.name if verify_shot.ok and verify_shot.path else ""
        return ToolResult(
            ok=True,
            tool="SCREEN_TYPE_ANSWER",
            summary=f"Clicked ({chosen_x}, {chosen_y}) and entered {len(answer_text)} character(s) via {mode}.",
            data={
                "x": chosen_x,
                "y": chosen_y,
                "method": mode,
                "chars": len(answer_text),
                "verified": verify_shot.ok,
                "artifact_url": f"/api/vision/artifact/screenshots/{verify_fname}" if verify_fname else "",
            },
        )

    async def press_key(keys: str, repeat: int = 1) -> ToolResult:
        rep = max(1, min(25, int(repeat)))
        if _use_laptop():
            blocked = _require_laptop("PRESS_KEY")
            if blocked is not None:
                return blocked
            payload: dict[str, Any] = {"keys": keys}
            if rep > 1:
                payload["repeat"] = rep
            res = await node_bridge.call_tool(None, "press_key", payload)
            if not res.get("ok"):
                err = str(res.get("error") or "Remote key press failed.")
                return ToolResult(ok=False, tool="PRESS_KEY", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="PRESS_KEY",
                summary=f"Pressed '{keys}'{f' x{rep}' if rep > 1 else ''} on paired laptop '{res.get('device_id', '')}'.",
                data={"keys": keys, "repeat": rep, "device_id": res.get("device_id", ""), "remote": res},
            )
        for _ in range(rep):
            ok, err = await asyncio.to_thread(input_ctrl.press_key, keys)
            if not ok:
                return ToolResult(ok=False, tool="PRESS_KEY", summary=f"Key press failed: {err}", error=err)
        return ToolResult(ok=True, tool="PRESS_KEY", summary=f"Pressed key combination '{keys}'{f' x{rep}' if rep > 1 else ''}.", data={"keys": keys, "repeat": rep})

    async def batch_input(
        steps: list[dict[str, Any]],
        stop_on_error: bool = True,
        capture_after: bool = False,
    ) -> ToolResult:
        if not isinstance(steps, list) or not steps:
            return ToolResult(ok=False, tool="BATCH_INPUT", summary="BATCH_INPUT requires a non-empty 'steps' list.", error="Empty steps.")
        if not _use_laptop():
            return ToolResult(ok=False, tool="BATCH_INPUT", summary="BATCH_INPUT requires a connected paired laptop.", error="No paired laptop connected.")
        blocked = _require_laptop("BATCH_INPUT")
        if blocked is not None:
            return blocked
        res = await node_bridge.call_batch(steps, stop_on_error=bool(stop_on_error), capture_after=bool(capture_after))
        if not res.get("ok"):
            err = str(res.get("error") or "Batch input failed.")
            return ToolResult(ok=False, tool="BATCH_INPUT", summary=err, error=err, data=res)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        executed = data.get("executed", len(steps))
        elapsed = data.get("elapsed_ms")
        t_note = f" in {elapsed}ms" if elapsed is not None else ""
        return ToolResult(
            ok=True,
            tool="BATCH_INPUT",
            summary=f"Executed {executed}/{len(steps)} input action(s) in one batch{t_note} on paired laptop '{res.get('device_id', '')}'.",
            data={"device_id": res.get("device_id", ""), **data},
        )

    async def skydive_cursor_task(goal: str, max_steps: int = 16) -> ToolResult:
        if not goal.strip():
            return ToolResult(ok=False, tool="SKYDIVE_CURSOR_TASK", summary="Goal cannot be empty.", error="Empty goal.")
        if not _use_laptop():
            return ToolResult(
                ok=False,
                tool="SKYDIVE_CURSOR_TASK",
                summary="SKYDIVE_CURSOR_TASK requires a connected paired target PC.",
                error="No paired target PC connected.",
            )
        blocked = _require_laptop("SKYDIVE_CURSOR_TASK")
        if blocked is not None:
            return blocked
        from paradox.runtime.skydive_cursor import SkydiveCursorAgent

        agent = SkydiveCursorAgent(router=router, node_bridge=node_bridge)

        async def _on_step(evt: dict[str, Any]) -> None:
            # Live per-step progress to the desktop companion (floating bar + Control Deck).
            await node_bridge.send_json_message(
                {
                    "type": "agent_progress",
                    "text": str(evt.get("text") or "")[:300],
                    "step": int(evt.get("step") or 0),
                    "max_steps": int(evt.get("max_steps") or 0),
                }
            )

        res = await agent.run_goal(
            goal.strip(),
            max_steps=max(1, min(24, int(max_steps))),
            on_step=_on_step if hasattr(node_bridge, "send_json_message") else None,
        )
        if not res.get("ok"):
            err = str(res.get("error") or "Skydive cursor task failed.")
            return ToolResult(ok=False, tool="SKYDIVE_CURSOR_TASK", summary=err, error=err, data=res)
        summary = str(res.get("summary") or f"Completed cursor task '{goal}'.")
        audit_failed = isinstance(res.get("audit"), dict) and res["audit"].get("pass") is False
        is_incomplete = (res.get("done") is False) or audit_failed
        if is_incomplete and "incomplete" not in summary.lower():
            summary = f"[INCOMPLETE — goal not confirmed] {summary}"
        return ToolResult(
            ok=not is_incomplete,
            tool="SKYDIVE_CURSOR_TASK",
            summary=summary,
            error=summary if is_incomplete else None,
            data=res,
        )

    async def scroll_screen(direction: str = "down", steps: int = 3) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("SCROLL")
            if blocked is not None:
                return blocked
            res = await node_bridge.call_tool(
                None,
                "scroll",
                {"direction": direction, "amount": int(steps)},
            )
            if not res.get("ok"):
                err = str(res.get("error") or "Remote scroll failed.")
                return ToolResult(ok=False, tool="SCROLL", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="SCROLL",
                summary=f"Scrolled {direction} by {int(steps)} step(s) on paired laptop '{res.get('device_id', '')}'.",
                data={"direction": direction, "steps": int(steps), "device_id": res.get("device_id", ""), "remote": res},
            )
        ok, err = await asyncio.to_thread(input_ctrl.scroll, direction, int(steps))
        if not ok:
            return ToolResult(ok=False, tool="SCROLL", summary=f"Scroll failed: {err}", error=err)
        return ToolResult(ok=True, tool="SCROLL", summary=f"Scrolled {direction} by {steps} step(s).", data={"direction": direction, "steps": steps})

    async def camera_capture(
        question: str = "Describe what is visible in this camera photo and read any visible text.",
        device_index: int = 0,
        _confirmed: bool = False,
    ) -> ToolResult:
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CAMERA_CAPTURE",
                summary="Authorization required before activating laptop camera.",
                requires_confirmation=True,
                confirmation_prompt="Activate laptop camera to capture and analyze a photo?",
                data={"device_index": device_index},
            )

        if on_camera_state is not None:
            on_camera_state(True)
        try:
            cap = await asyncio.to_thread(camera_mgr.capture_frame, int(device_index))
        finally:
            if on_camera_state is not None:
                on_camera_state(False)

        if not cap.ok:
            return ToolResult(ok=False, tool="CAMERA_CAPTURE", summary=cap.error or "Camera capture failed.", error=cap.error)

        fname = cap.path.name if cap.path else ""
        analysis = await camera_mgr.analyze_image_bytes(
            router=router,
            image_bytes=cap.jpeg_bytes,
            mime_type="image/jpeg",
            question=question,
        )
        return ToolResult(
            ok=True,
            tool="CAMERA_CAPTURE",
            summary=analysis["analysis"],
            data={
                "path": str(cap.path) if cap.path else "",
                "filename": fname,
                "artifact_url": f"/api/vision/artifact/camera/{fname}" if fname else "",
                "width": cap.width,
                "height": cap.height,
                **analysis,
            },
        )

    async def camera_study(
        question: str = "Read all handwritten/printed text, explain diagrams or math problems, and produce clear study notes.",
        device_index: int = 0,
        _confirmed: bool = False,
    ) -> ToolResult:
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CAMERA_STUDY",
                summary="Camera authorization required before capturing notes/document for study mode.",
                requires_confirmation=True,
                confirmation_prompt="Turn on the camera indicator, capture a photo of your notes/document, and analyze it?",
                data={"device_index": device_index},
            )
        if on_camera_state is not None:
            on_camera_state(True)
        try:
            cap = await asyncio.to_thread(camera_mgr.capture_frame, int(device_index))
        finally:
            if on_camera_state is not None:
                on_camera_state(False)
        if not cap.ok:
            return ToolResult(ok=False, tool="CAMERA_STUDY", summary=cap.error or "Camera capture failed.", error=cap.error)
        fname = cap.path.name if cap.path else ""
        ocr_text = await asyncio.to_thread(extract_ocr_text, cap.jpeg_bytes, 3000)
        study_q = f"{question}\n\nOCR extract hint:\n{ocr_text}" if ocr_text else question
        analysis = await camera_mgr.analyze_image_bytes(
            router=router,
            image_bytes=cap.jpeg_bytes,
            mime_type="image/jpeg",
            question=study_q,
        )
        return ToolResult(
            ok=True,
            tool="CAMERA_STUDY",
            summary=analysis["analysis"],
            data={
                "path": str(cap.path) if cap.path else "",
                "filename": fname,
                "artifact_url": f"/api/vision/artifact/camera/{fname}" if fname else "",
                "ocr_text": ocr_text,
                **analysis,
            },
        )

    async def ocr_image(image_path: str) -> ToolResult:
        try:
            resolved = _resolve_safe_path(image_path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="OCR_IMAGE", summary=str(exc), error=str(exc))
        if not resolved.is_file():
            return ToolResult(ok=False, tool="OCR_IMAGE", summary=f"Image not found: {resolved}", error="File not found.")
        text = await asyncio.to_thread(extract_ocr_text, resolved.read_bytes(), 4000)
        return ToolResult(
            ok=True,
            tool="OCR_IMAGE",
            summary=f"Extracted {len(text)} character(s) of text from {resolved.name}." if text else f"No readable text detected in {resolved.name}.",
            data={"path": str(resolved), "ocr_text": text},
        )

    async def circle_search(
        action: str = "launch_overlay",
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        prompt: str = "",
    ) -> ToolResult:
        act = (action or "launch_overlay").strip().lower()
        if act == "launch_overlay" or x is None or y is None or width is None or height is None:
            if _use_laptop():
                return ToolResult(
                    ok=False,
                    tool="CIRCLE_SEARCH",
                    summary="The Linux GTK overlay is disabled in paired-laptop mode. Provide region (x, y, width, height) or use VISION_ANALYSIS on the laptop screen.",
                    error="Overlay unavailable in laptop mode.",
                )
            from paradox.desktop import launch_circle_overlay

            launched = await asyncio.to_thread(launch_circle_overlay, 8765)
            if not launched.get("ok"):
                return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=str(launched.get("error")), error=launched.get("error"))
            return ToolResult(
                ok=True,
                tool="CIRCLE_SEARCH",
                summary="Opened the Circle-to-Search lasso overlay. Draw a circle or box around anything on screen.",
                data=launched,
            )

        if _use_laptop():
            blocked = _require_laptop("CIRCLE_SEARCH")
            if blocked is not None:
                return blocked
            ok_s, raw_bytes, _lw, _lh, _lsrc, l_err = await node_bridge.screenshot_bytes()
            if not ok_s:
                return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=str(l_err or "Screen capture failed."), error=l_err)
            base_bytes = raw_bytes
        else:
            shot = await asyncio.to_thread(screen_mgr.capture_screen, False)
            if not shot.ok:
                return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=shot.error or "Screen capture failed.", error=shot.error)
            base_bytes = shot.png_bytes

        from paradox.vision.circle_search import crop_region_from_png, run_circle_action

        cropped = await asyncio.to_thread(
            crop_region_from_png,
            base_bytes,
            int(x),
            int(y),
            int(width),
            int(height),
            output_dir=screen_mgr.output_dir,
            save_to_disk=False,
        )
        if not cropped.get("ok"):
            return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=str(cropped.get("error")), error=cropped.get("error"))

        res = await run_circle_action(
            act,
            crop_bytes=cropped["png_bytes"],
            router=router,
            prompt=prompt,
        )
        if cropped.get("artifact_url"):
            res["artifact_url"] = cropped["artifact_url"]
        return ToolResult(
            ok=bool(res.get("ok")),
            tool="CIRCLE_SEARCH",
            summary=str(res.get("summary") or res.get("error") or "Circle search completed."),
            error=res.get("error"),
            data={k: v for k, v in res.items() if k != "png_bytes"},
        )

    registry.register(
        ToolSpec(
            name="SCREENSHOT",
            category="vision",
            description="Capture a screenshot of the paired laptop (or active target) and extract OCR text preview",
            parameters={},
            handler=take_screenshot,
        )
    )
    registry.register(
        ToolSpec(
            name="MOVE_MOUSE",
            category="input",
            description="Move the mouse cursor to exact (x, y) pixel coordinates on the paired laptop",
            parameters={"x": "x pixel coordinate", "y": "y pixel coordinate"},
            required_params=("x", "y"),
            handler=move_mouse,
        )
    )
    registry.register(
        ToolSpec(
            name="DRAG_MOUSE",
            category="input",
            description="Press and drag the mouse smoothly from (x1, y1) to (x2, y2) for drawing, shapes, or sliders; reports screen_changed",
            parameters={
                "x1": "start x pixel",
                "y1": "start y pixel",
                "x2": "end x pixel",
                "y2": "end y pixel",
                "button": "'left', 'right', or 'middle' (default 'left')",
                "steps": "interpolation steps (1-100, default 14)",
                "label": "optional overlay cursor label",
            },
            required_params=("x1", "y1", "x2", "y2"),
            handler=drag_mouse,
        )
    )
    registry.register(
        ToolSpec(
            name="DRAW_PATH",
            category="input",
            description="Draw a continuous polyline stroke across [[x, y], ...] coordinates on a canvas; reports screen_changed",
            parameters={
                "points": "list of [x, y] pixel coordinate pairs (at least 2 points)",
                "button": "'left', 'right', or 'middle' (default 'left')",
                "steps_per_segment": "interpolation steps per segment (1-25, default 4)",
                "label": "optional overlay cursor label",
            },
            required_params=("points",),
            handler=draw_path,
        )
    )
    registry.register(
        ToolSpec(
            name="VISION_ANALYSIS",
            category="vision",
            description="Analyze the current screen or a saved image using the multimodal vision model and OCR",
            parameters={"question": "what to inspect or answer about the screen/image", "image_path": "optional path to an image file (omit to analyze current screen)"},
            handler=vision_analysis,
        )
    )
    registry.register(
        ToolSpec(
            name="CLICK_SCREEN",
            category="input",
            description="Click on screen (supports visual 'target' or fast direct (x, y) coordinates)",
            parameters={"target": "visual description of button/field to locate and click", "x": "optional x pixel", "y": "optional y pixel", "button": "'left', 'double', or 'right'", "fast": "true/false skip settle & verification for max speed on (x,y)", "verify": "true/false capture after-screenshot"},
            handler=click_screen,
        )
    )
    registry.register(
        ToolSpec(
            name="BATCH_INPUT",
            category="input",
            description="Execute up to 32 cursor/keyboard steps (click, move_mouse, type_text, press_key, scroll, focus_window, sleep_ms) in ONE encrypted round-trip at full speed",
            parameters={"steps": "list of {action, args} objects", "stop_on_error": "true/false (default true)", "capture_after": "true/false capture final screenshot"},
            required_params=("steps",),
            handler=batch_input,
        )
    )
    registry.register(
        ToolSpec(
            name="SKYDIVE_CURSOR_TASK",
            category="input",
            description="Skydive-style closed-loop CURSOR-ONLY visual desktop controller powered by Qwen4-35B-A3B / vision model (sees screen -> smoothly moves cursor -> clicks/drags/types/scrolls -> verifies until goal is complete)",
            parameters={"goal": "desktop task to accomplish using visible cursor & keyboard actions", "max_steps": "maximum visual-motor iterations (default 16, max 24)"},
            required_params=("goal",),
            handler=skydive_cursor_task,
        )
    )
    registry.register(
        ToolSpec(
            name="TYPE_TEXT",
            category="input",
            description="Type text (supporting newlines, tabs, and code auto-indent clearing) into the currently focused application input",
            parameters={
                "text": "text string to type",
                "target": "optional UI target (if 'address bar'/'url bar', focuses via Ctrl+L first)",
                "press_enter": "true/false press Enter after typing",
                "auto_indent_editor": "true/false clear editor auto-indent after newlines",
            },
            required_params=("text",),
            handler=type_text,
        )
    )
    registry.register(
        ToolSpec(
            name="SCREEN_TYPE_ANSWER",
            category="vision",
            description="Capture practice question on screen, locate the answer box, ask confirmation, click it, and enter answer via real keystrokes (method='type' for no-paste editors) or Ctrl+V paste (method='paste')",
            parameters={
                "text": "optional answer/code to enter (if omitted, Vision AI solves the visible practice question)",
                "question": "optional solving instruction for Vision AI",
                "target": "visual description of the answer field or code editor",
                "method": "'type' (OS keystrokes, works when paste is blocked) or 'paste' (Ctrl+V)",
                "auto_indent_editor": "true/false clear editor auto-indent on newlines (default true)",
            },
            requires_confirmation=True,
            handler=screen_type_answer,
        )
    )
    registry.register(
        ToolSpec(
            name="PRESS_KEY",
            category="input",
            description="Press a keyboard key or shortcut (e.g. Return, Escape, ctrl+c, ctrl+v, ctrl+l, alt+tab)",
            parameters={"keys": "key name or shortcut combination"},
            required_params=("keys",),
            handler=press_key,
        )
    )
    registry.register(
        ToolSpec(
            name="SCROLL",
            category="input",
            description="Scroll the active window up or down",
            parameters={"direction": "'up' or 'down'", "steps": "number of scroll steps (1-15)"},
            handler=scroll_screen,
        )
    )
    registry.register(
        ToolSpec(
            name="CAMERA_CAPTURE",
            category="camera",
            description="Capture a photo from the laptop camera (authorization-gated with visible HUD indicator) and analyze/OCR it",
            parameters={"question": "what to analyze or read in the captured photo", "device_index": "camera index (default 0)"},
            requires_confirmation=True,
            handler=camera_capture,
        )
    )
    registry.register(
        ToolSpec(
            name="CAMERA_STUDY",
            category="camera",
            description="Capture notes, textbook pages, math problems, or diagrams via webcam (confirmation-gated + indicator) and explain/summarize them with OCR + Vision AI",
            parameters={"question": "what to explain or solve from the captured page", "device_index": "camera index (default 0)"},
            requires_confirmation=True,
            handler=camera_study,
        )
    )
    registry.register(
        ToolSpec(
            name="OCR_IMAGE",
            category="vision",
            description="Extract readable text from an image file using Tesseract OCR",
            parameters={"image_path": "path to image file inside user home"},
            required_params=("image_path",),
            handler=ocr_image,
        )
    )
    registry.register(
        ToolSpec(
            name="CIRCLE_SEARCH",
            category="vision",
            description="Launch interactive Circle-to-Search lasso overlay or run ask/ocr/translate/search/3d on a screen region",
            parameters={
                "action": "'launch_overlay', 'ask', 'ocr', 'translate', 'search', or '3d'",
                "x": "optional crop x",
                "y": "optional crop y",
                "width": "optional crop width",
                "height": "optional crop height",
                "prompt": "optional custom question",
            },
            handler=circle_search,
        )
    )

    async def screen_recall(query: str = "", action: str = "search", limit: int = 8) -> ToolResult:
        import json as _json
        from datetime import datetime as _dt, timezone as _tz
        from paradox.config import DATA_DIR as _DATA_DIR

        recall_path = _DATA_DIR / "screen_recall.json"
        act = (action or "search").strip().lower()
        if act == "clear":
            if recall_path.is_file():
                recall_path.unlink()
            return ToolResult(ok=True, tool="SCREEN_RECALL", summary="Cleared saved screen recall history.")

        entries: list[dict[str, Any]] = []
        if recall_path.is_file():
            try:
                loaded = _json.loads(recall_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    entries = loaded
            except Exception:
                entries = []

        if act == "capture":
            if _use_laptop():
                blocked = _require_laptop("SCREEN_RECALL")
                if blocked is not None:
                    return blocked
                ok_s, recall_bytes, _rw, _rh, _rsrc, r_err = await node_bridge.screenshot_bytes()
                if not ok_s:
                    return ToolResult(ok=False, tool="SCREEN_RECALL", summary=str(r_err or "Screen capture failed."), error=r_err)
            else:
                shot = await asyncio.to_thread(screen_mgr.capture_screen)
                if not shot.ok:
                    return ToolResult(ok=False, tool="SCREEN_RECALL", summary=shot.error or "Screen capture failed.", error=shot.error)
                recall_bytes = shot.png_bytes
            ocr_txt = await asyncio.to_thread(extract_ocr_text, recall_bytes, 1800)
            if _RESTRICTED_PAGE_RE.search(ocr_txt) or re.search(r"\b(password|1password|bitwarden|otp|cvv|incognito)\b", ocr_txt, re.I):
                return ToolResult(ok=True, tool="SCREEN_RECALL", summary="Skipped screen recall capture due to privacy filter (sensitive screen detected).")
            entries.insert(0, {"timestamp": _dt.now(_tz.utc).isoformat(), "text": ocr_txt[:1500]})
            recall_path.parent.mkdir(parents=True, exist_ok=True)
            recall_path.write_text(_json.dumps(entries[:60], ensure_ascii=False, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="SCREEN_RECALL", summary=f"Saved screen snapshot to recall timeline ({len(ocr_txt)} chars).", data={"saved": entries[0]})

        q = (query or "").strip().lower()
        matched = [e for e in entries if not q or q in str(e.get("text", "")).lower()][:max(1, min(int(limit), 20))]
        return ToolResult(
            ok=True,
            tool="SCREEN_RECALL",
            summary=f"Found {len(matched)} screen recall snapshot(s)" + (f" matching '{query}'." if query else "."),
            data={"snapshots": matched},
        )

    registry.register(
        ToolSpec(
            name="SCREEN_RECALL",
            category="vision",
            description="Capture or search your local OCR Screen Recall timeline (skips sensitive/password screens)",
            parameters={"query": "optional keyword to search in past screen text", "action": "'search', 'capture', or 'clear'", "limit": "max snapshots (default 8)"},
            handler=screen_recall,
        )
    )
