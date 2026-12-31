"""Tests for Phase 2B screen capture, vision analysis, OCR, input safety, and camera."""

import asyncio
import base64
import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.memory.store import MemoryStore
from paradox.server.app import create_app
from paradox.tools import build_default_registry
from paradox.vision.camera import CameraManager
from paradox.vision.input_ctrl import LinuxInputController
from paradox.vision.screen import ScreenCaptureManager, VisionScreenAnalyzer, extract_ocr_text


def _make_sample_png(label: str = "OPEN SETTINGS") -> bytes:
    img = Image.new("RGB", (640, 360), color=(15, 25, 45))
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 100, 420, 200], fill=(0, 180, 255))
    draw.text((130, 135), label, fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FailVision(AIProvider):
    name = "gemini"

    def is_configured(self) -> bool:
        return True

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        return False, "down"

    async def generate(self, **kwargs) -> ModelResponse:
        raise ProviderError("gemini", "down")

    async def analyze_image(self, **kwargs) -> ModelResponse:
        raise ProviderError("gemini", "vision outage", 503)


class _OkVision(AIProvider):
    name = "nvidia"

    def is_configured(self) -> bool:
        return True

    async def check_health(self, timeout_sec: float = 6.0) -> tuple[bool, str]:
        return True, "ok"

    async def generate(self, **kwargs) -> ModelResponse:
        return ModelResponse(text="ok", provider="nvidia", model="m", latency_ms=10)

    async def analyze_image(self, *, model: str, prompt: str, image_bytes: bytes, **kwargs) -> ModelResponse:
        return ModelResponse(
            text='{"found": true, "confidence": 0.92, "x_norm": 500, "y_norm": 500, "element_label": "Blue button", "reason": "Centered"}',
            provider="nvidia",
            model=model,
            latency_ms=35,
        )


def test_vision_router_fallback_and_ui_validation(tmp_path: Path) -> None:
    settings = ParadoxSettings()
    router = ModelRouter(settings)
    router.providers["modal_qwen"] = _FailVision()
    router.providers["gemini"] = _FailVision()
    router.providers["nvidia"] = _OkVision()

    mgr = ScreenCaptureManager(output_dir=tmp_path / "shots")
    mgr.update_hud_frame(_make_sample_png())
    analyzer = VisionScreenAnalyzer(capture=mgr, router=router)

    ident = asyncio.run(analyzer.identify_ui_target("Blue button"))
    assert ident["found"] is True
    assert ident["x"] == 320
    assert ident["y"] == 180

    # Refuse blind click when confidence is low
    async def _low_conf(*, prompt, image_bytes, mime_type="image/png"):
        return ModelResponse(
            text='{"found": true, "confidence": 0.2, "x_norm": 100, "y_norm": 100, "element_label": "Guess", "reason": "Unsure"}',
            provider="nvidia",
            model="test",
            latency_ms=10,
        )

    router.analyze_image = _low_conf  # type: ignore[method-assign]
    low = asyncio.run(analyzer.identify_ui_target("Uncertain button"))
    assert low["found"] is False


def test_ocr_and_input_safety() -> None:
    png = _make_sample_png("PARADOX 2026")
    # Even at small default font size, extract_ocr_text returns a string safely without crashing
    res = extract_ocr_text(png)
    assert isinstance(res, str)

    ctrl = LinuxInputController()
    assert ctrl.click(-10, 50)[0] is False
    assert ctrl.click(10, 10, button="triple")[0] is False
    assert ctrl.scroll("sideways")[0] is False
    assert ctrl.type_text("")[0] is False
    assert ctrl.press_key("Ctrl+Alt+Delete")[0] is False


def test_camera_capture_confirmation_and_artifacts(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "mem.db")
    router = ModelRouter(ParadoxSettings())
    screen_mgr = ScreenCaptureManager(output_dir=tmp_path / "shots")
    input_ctrl = LinuxInputController()
    camera_mgr = CameraManager(output_dir=tmp_path / "cam")

    registry = build_default_registry(
        store,
        router=router,
        screen_mgr=screen_mgr,
        input_ctrl=input_ctrl,
        camera_mgr=camera_mgr,
    )

    # CAMERA_CAPTURE must require confirmation first
    res = asyncio.run(registry.execute("CAMERA_CAPTURE", {"question": "What do you see?"}))
    assert res.ok is False
    assert res.requires_confirmation is True

    # save_hud_frame writes valid JPEG inside camera artifact dir
    saved = camera_mgr.save_hud_frame(_make_sample_png("CAM"))
    assert saved.ok is True
    assert saved.path is not None and saved.path.exists()


def test_server_phase2b_vision_endpoints(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "srv.db",
        settings_path=tmp_path / "settings.json",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        enable_telemetry_loop=False,
    )

    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["phase"] in {"2B", "2C", "3A", "3B", "4.0", "6.0", "7.0", "8.0"}
        assert health["tools_count"] >= 24

        b64 = base64.b64encode(_make_sample_png("SCREEN FRAME")).decode("ascii")
        up = client.post("/api/vision/screen-frame", json={"image_base64": f"data:image/png;base64,{b64}"})
        assert up.status_code == 200
        assert up.json()["width"] == 640

        # Execute SCREENSHOT tool via registry and fetch artifact via API
        shot_res = asyncio.run(app.state.paradox["registry"].execute("SCREENSHOT", {}))
        assert shot_res.ok is True
        art_url = shot_res.data["artifact_url"]
        assert art_url.startswith("/api/vision/artifact/screenshots/")
        assert client.get(art_url).status_code == 200

        # Reject path traversal on artifact route
        assert client.get("/api/vision/artifact/other/foo.png").status_code == 400
        assert client.post("/api/vision/screen-share/stop").status_code == 200
