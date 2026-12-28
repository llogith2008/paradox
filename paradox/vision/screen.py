"""Linux screen capture (HUD Screen Share, Wayland Portal, X11 mss) and Vision analysis."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import mss
import pytesseract
from PIL import Image

from paradox.ai.router import ModelRouter
from paradox.config import SCREENSHOTS_DIR
from paradox.vision.frame_delta import FrameDeltaStream

_PORTAL_SCREENSHOT_SCRIPT = r"""
import json, sys
import gi
from gi.repository import Gio, GLib

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
loop = GLib.MainLoop()
box = {"code": -1, "uri": ""}

def on_resp(conn, sender, path, iface, signal, params):
    code, results = params.unpack()
    box["code"] = int(code)
    box["uri"] = str(results.get("uri", ""))
    loop.quit()

sub = bus.signal_subscribe(
    "org.freedesktop.portal.Desktop",
    "org.freedesktop.portal.Request",
    "Response",
    None,
    None,
    Gio.DBusSignalFlags.NONE,
    on_resp,
)
try:
    bus.call_sync(
        "org.freedesktop.portal.Desktop",
        "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
        GLib.Variant("(sa{sv})", ("", {"handle_token": GLib.Variant("s", "paradox_shot"), "interactive": GLib.Variant("b", False)})),
        GLib.VariantType("(o)"),
        Gio.DBusCallFlags.NONE,
        -1,
        None,
    )
    GLib.timeout_add_seconds(12, loop.quit)
    loop.run()
finally:
    bus.signal_unsubscribe(sub)
print(json.dumps(box))
"""

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")


@dataclass
class ScreenCaptureResult:
    """Captured screenshot metadata and image bytes."""

    ok: bool
    path: Path | None = None
    width: int = 0
    height: int = 0
    png_bytes: bytes = b""
    source: str = ""
    error: str | None = None


class ScreenCaptureManager:
    """Captures the desktop screen cleanly on Wayland or X11."""

    def __init__(self, output_dir: Path = SCREENSHOTS_DIR) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._hud_frame: tuple[bytes, int, int, float] | None = None
        self.delta_stream = FrameDeltaStream()

    def update_hud_frame(self, png_bytes: bytes) -> dict[str, Any]:
        """Store the latest PNG/JPEG frame streamed from the HUD screen-share and compute delta."""
        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        clean_bytes = buf.getvalue()
        w, h = img.size
        delta = self.delta_stream.ingest(clean_bytes)
        self._hud_frame = (clean_bytes, w, h, time.time())
        return {
            "width": w,
            "height": h,
            "bytes": len(clean_bytes),
            "delta": delta.to_dict(),
            "stream_stats": self.delta_stream.stats(),
        }

    def has_fresh_hud_frame(self, max_age_sec: float = 10.0) -> bool:
        if self._hud_frame is None:
            return False
        return (time.time() - self._hud_frame[3]) <= max_age_sec

    def clear_hud_frame(self) -> None:
        self._hud_frame = None

    @staticmethod
    def _is_blank(img: Image.Image) -> bool:
        extrema = img.convert("RGB").getextrema()
        return all(lo == hi for lo, hi in extrema)

    def _save_png(self, img: Image.Image, prefix: str = "screen") -> tuple[Path, bytes]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        out_path = self.output_dir / f"{prefix}_{ts}_{int((time.time() % 1) * 1000):03d}.png"
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
        out_path.write_bytes(png_bytes)
        return out_path, png_bytes

    def _capture_via_wayland_portal(self) -> ScreenCaptureResult:
        sys_py = "/usr/bin/python3"
        if not Path(sys_py).exists():
            return ScreenCaptureResult(ok=False, error="System python3 not found for Wayland portal.")
        try:
            proc = subprocess.run(
                [sys_py, "-c", _PORTAL_SCREENSHOT_SCRIPT],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            line = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout.strip() else "{}"
            info = json.loads(line)
            if info.get("code") != 0 or not info.get("uri"):
                return ScreenCaptureResult(
                    ok=False,
                    error="Wayland screenshot portal was declined or timed out. Click 'SHARE SCREEN' in the HUD for instant screen vision.",
                )
            uri_path = unquote(urlparse(info["uri"]).path)
            src_file = Path(uri_path)
            if not src_file.exists():
                return ScreenCaptureResult(ok=False, error="Portal screenshot URI file missing.")
            img = Image.open(src_file).convert("RGB")
            out_path, png_bytes = self._save_png(img)
            try:
                src_file.unlink(missing_ok=True)
            except Exception:
                pass
            return ScreenCaptureResult(
                ok=True,
                path=out_path,
                width=img.width,
                height=img.height,
                png_bytes=png_bytes,
                source="wayland_portal",
            )
        except Exception as exc:
            return ScreenCaptureResult(ok=False, error=f"Wayland portal screenshot failed: {exc}")

    def _capture_via_mss(self) -> ScreenCaptureResult:
        try:
            with mss.MSS() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                shot = sct.grab(mon)
                img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            if self._is_blank(img):
                return ScreenCaptureResult(
                    ok=False,
                    error="X11 mss captured a blank frame under Wayland.",
                )
            out_path, png_bytes = self._save_png(img)
            return ScreenCaptureResult(
                ok=True,
                path=out_path,
                width=img.width,
                height=img.height,
                png_bytes=png_bytes,
                source="mss",
            )
        except Exception as exc:
            return ScreenCaptureResult(ok=False, error=f"mss capture failed: {exc}")

    def capture_screen(self, save_to_disk: bool = True) -> ScreenCaptureResult:
        """Capture the current screen via HUD Screen Share (RAM), Wayland Portal, or X11 mss."""
        if self.has_fresh_hud_frame(max_age_sec=15.0) and self._hud_frame is not None:
            png_bytes, w, h, _ts = self._hud_frame
            if not save_to_disk:
                return ScreenCaptureResult(
                    ok=True,
                    path=None,
                    width=w,
                    height=h,
                    png_bytes=png_bytes,
                    source="hud_screen_share_ram",
                )
            img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
            out_path, clean_bytes = self._save_png(img)
            return ScreenCaptureResult(
                ok=True,
                path=out_path,
                width=w,
                height=h,
                png_bytes=clean_bytes,
                source="hud_screen_share",
            )

        session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
        if session_type == "wayland":
            res = self._capture_via_wayland_portal()
            if res.ok:
                return res
            # Fallback to mss just in case XWayland allows it, otherwise return clear guidance
            mss_res = self._capture_via_mss()
            return mss_res if mss_res.ok else res

        res = self._capture_via_mss()
        if res.ok:
            return res
        return self._capture_via_wayland_portal()


def extract_ocr_text(image_bytes: bytes, max_chars: int = 2500) -> str:
    """Run local Tesseract OCR on image bytes."""
    if not shutil.which("tesseract"):
        return ""
    try:
        img = Image.open(io.BytesIO(image_bytes))
        text = pytesseract.image_to_string(img) or ""
        return text.strip()[:max_chars]
    except Exception:
        return ""


class VisionScreenAnalyzer:
    """Implements Capture -> Analyze -> Identify -> Validate -> Execute -> Verify."""

    def __init__(self, *, capture: ScreenCaptureManager, router: ModelRouter) -> None:
        self.capture = capture
        self.router = router

    async def analyze_screen(self, question: str = "Describe what is currently visible on the screen and key UI elements.") -> dict[str, Any]:
        """Capture screen in RAM (no disk clutter), extract OCR text, and analyze via vision model."""
        shot = self.capture.capture_screen(save_to_disk=False)
        if not shot.ok:
            return {"ok": False, "error": shot.error}

        ocr_text = extract_ocr_text(shot.png_bytes, max_chars=1800)
        prompt = (
            f"Analyze this computer screenshot ({shot.width}x{shot.height}). "
            f"User request: {question}\n"
            "Be concise, accurate, and mention visible text, windows, or UI controls."
        )
        resp = await self.router.analyze_image(
            prompt=prompt,
            image_bytes=shot.png_bytes,
            mime_type="image/png",
        )
        return {
            "ok": True,
            "path": str(shot.path) if shot.path else "",
            "filename": shot.path.name if shot.path else "",
            "width": shot.width,
            "height": shot.height,
            "source": shot.source,
            "analysis": resp.text,
            "ocr_preview": ocr_text[:500],
            "provider": resp.provider,
            "model": resp.model,
            "latency_ms": resp.latency_ms,
        }

    async def identify_ui_target(self, target_description: str) -> dict[str, Any]:
        """Capture -> Analyze -> Identify -> Validate exact click target coordinates."""
        shot = self.capture.capture_screen()
        if not shot.ok:
            return {"ok": False, "found": False, "error": shot.error}

        prompt = (
            f"Locate the UI element described as: '{target_description}'.\n"
            "Return ONLY a JSON object with this exact schema:\n"
            '{"found": true/false, "confidence": 0.0-1.0, "x_norm": 0-1000, "y_norm": 0-1000, '
            '"element_label": "short label", "reason": "brief explanation"}\n'
            "Use normalized coordinates where (0,0) is top-left and (1000,1000) is bottom-right. "
            "If you are not sure the element is clearly visible, set found=false and confidence=0.0."
        )
        resp = await self.router.analyze_image(
            prompt=prompt,
            image_bytes=shot.png_bytes,
            mime_type="image/png",
        )
        match = _JSON_BLOCK_RE.search(resp.text)
        if not match:
            return {
                "ok": False,
                "found": False,
                "error": "Vision model did not return structured coordinates.",
                "raw": resp.text,
            }

        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {"ok": False, "found": False, "error": "Invalid JSON coordinates from vision model."}

        found = bool(parsed.get("found"))
        confidence = float(parsed.get("confidence", 0.0))
        x_norm = float(parsed.get("x_norm", -1))
        y_norm = float(parsed.get("y_norm", -1))

        if not found or confidence < 0.65 or not (0 <= x_norm <= 1000 and 0 <= y_norm <= 1000):
            return {
                "ok": False,
                "found": False,
                "confidence": confidence,
                "reason": parsed.get("reason", "Target not confidently identified."),
                "path": str(shot.path) if shot.path else "",
                "filename": shot.path.name if shot.path else "",
            }

        px = max(0, min(shot.width - 1, round((x_norm / 1000.0) * shot.width)))
        py = max(0, min(shot.height - 1, round((y_norm / 1000.0) * shot.height)))
        return {
            "ok": True,
            "found": True,
            "confidence": round(confidence, 2),
            "x": px,
            "y": py,
            "width": shot.width,
            "height": shot.height,
            "element_label": str(parsed.get("element_label") or target_description),
            "reason": str(parsed.get("reason") or ""),
            "path": str(shot.path) if shot.path else "",
            "filename": shot.path.name if shot.path else "",
        }
