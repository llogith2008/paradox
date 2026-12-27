"""Authorized laptop camera capture, image analysis, and OCR intelligence."""

from __future__ import annotations

import io
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
from PIL import Image

from paradox.ai.router import ModelRouter
from paradox.config import CAMERA_DIR
from paradox.vision.screen import extract_ocr_text


@dataclass
class CameraCaptureResult:
    """Result from capturing a single camera frame."""

    ok: bool
    path: Path | None = None
    width: int = 0
    height: int = 0
    jpeg_bytes: bytes = b""
    error: str | None = None


class CameraManager:
    """Captures single authorized webcam frames and runs OCR/vision analysis."""

    def __init__(self, output_dir: Path = CAMERA_DIR, device_index: int = 0) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.device_index = device_index
        self.is_active = False

    def _save_jpeg(self, img: Image.Image) -> tuple[Path, bytes]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        out_path = self.output_dir / f"cam_{ts}_{int((time.time() % 1) * 1000):03d}.jpg"
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        jpg_bytes = buf.getvalue()
        out_path.write_bytes(jpg_bytes)
        return out_path, jpg_bytes

    def capture_frame(self, device_index: int | None = None) -> CameraCaptureResult:
        """Open camera briefly, grab a single frame, save it, and release device."""
        idx = self.device_index if device_index is None else int(device_index)
        self.is_active = True
        cap = cv2.VideoCapture(idx)
        try:
            if not cap.isOpened():
                return CameraCaptureResult(ok=False, error=f"Could not open camera device /dev/video{idx}.")
            # Warm up 2 frames for auto-exposure, then grab clean frame
            frame = None
            ret = False
            for _ in range(3):
                ret, frame = cap.read()
                if not ret:
                    time.sleep(0.05)
            if not ret or frame is None:
                return CameraCaptureResult(ok=False, error="Camera opened but failed to read a frame.")

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            out_path, jpg_bytes = self._save_jpeg(img)
            return CameraCaptureResult(
                ok=True,
                path=out_path,
                width=img.width,
                height=img.height,
                jpeg_bytes=jpg_bytes,
            )
        finally:
            cap.release()
            self.is_active = False

    def save_hud_frame(self, image_bytes: bytes) -> CameraCaptureResult:
        """Save an authorized frame uploaded from the browser HUD."""
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        out_path, jpg_bytes = self._save_jpeg(img)
        return CameraCaptureResult(
            ok=True,
            path=out_path,
            width=img.width,
            height=img.height,
            jpeg_bytes=jpg_bytes,
        )

    async def analyze_image_bytes(
        self,
        *,
        router: ModelRouter,
        image_bytes: bytes,
        mime_type: str,
        question: str,
    ) -> dict[str, Any]:
        """Run both OCR and multimodal vision analysis on image bytes."""
        ocr_text = extract_ocr_text(image_bytes, max_chars=2500)
        prompt = (
            f"Analyze this image carefully.\n"
            f"User question: {question}\n"
            f"OCR extracted text (if any): {ocr_text[:800] or 'None'}\n"
            "Describe visible objects, scene details, and answer the question concisely and accurately."
        )
        resp = await router.analyze_image(
            prompt=prompt,
            image_bytes=image_bytes,
            mime_type=mime_type,
        )
        return {
            "analysis": resp.text,
            "ocr_text": ocr_text,
            "provider": resp.provider,
            "model": resp.model,
            "latency_ms": resp.latency_ms,
        }
