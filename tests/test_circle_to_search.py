"""Tests for Desktop Circle-to-Search: region crop, OCR/Ask/Translate/Search/3D actions, API, and GTK3 overlay."""

from __future__ import annotations

import asyncio
import io
import py_compile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from paradox.ai.base import ModelResponse
from paradox.server.app import create_app
from paradox.vision.circle_search import crop_region_from_png, run_circle_action


def _sample_png(w: int = 400, h: int = 300) -> bytes:
    img = Image.new("RGB", (w, h), (10, 30, 60))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_circle_crop_and_actions(tmp_path: Path) -> None:
    raw = _sample_png()
    cropped = crop_region_from_png(raw, 20, 30, 120, 80, output_dir=tmp_path)
    assert cropped["ok"] is True
    assert cropped["width"] == 120 and cropped["height"] == 80
    assert Path(cropped["path"]).is_file()

    class _FakeRouter:
        async def analyze_image(self, *, prompt: str, image_bytes: bytes, mime_type: str = "image/png"):
            if "3D modeling" in prompt:
                return ModelResponse(text="a ceramic coffee mug", provider="gemini", model="fake", latency_ms=5)
            if "translate" in prompt.lower():
                return ModelResponse(text="வணக்கம் (Vanakkam)", provider="gemini", model="fake", latency_ms=5)
            return ModelResponse(text="42 is the answer.", provider="gemini", model="fake", latency_ms=5)

    r_ocr = None
    with (
        patch("paradox.vision.circle_search.extract_ocr_text", return_value="Hello World"),
        patch("paradox.tools.clipboard_tools.write_clipboard_sync", return_value={"ok": True}),
    ):
        r_ocr = asyncio.run(run_circle_action("ocr", crop_bytes=cropped["png_bytes"], router=_FakeRouter()))
    assert r_ocr["ok"] is True and r_ocr["copied"] is True and r_ocr["ocr_text"] == "Hello World"

    with patch("paradox.vision.circle_search.extract_ocr_text", return_value="Hello"):
        r_tr = asyncio.run(run_circle_action("translate", crop_bytes=cropped["png_bytes"], router=_FakeRouter()))
    assert r_tr["ok"] is True and "Vanakkam" in r_tr["answer"]

    with (
        patch("paradox.vision.circle_search.extract_ocr_text", return_value="Python Wayland"),
        patch("paradox.tools.web_tools.search_duckduckgo", return_value=[{"title": "Wayland Docs", "url": "https://example.com"}]),
        patch("paradox.tools.web_tools._open_in_browser", return_value=(True, "Opened.")),
    ):
        r_srch = asyncio.run(run_circle_action("search", crop_bytes=cropped["png_bytes"], router=_FakeRouter()))
    assert r_srch["ok"] is True and r_srch["query"] == "Python Wayland"

    with (
        patch("paradox.vision.circle_search.extract_ocr_text", return_value=""),
        patch("paradox.blender.create_blender_model", return_value={"ok": True, "summary": "Created mug"}),
    ):
        r_3d = asyncio.run(run_circle_action("3d", crop_bytes=cropped["png_bytes"], router=_FakeRouter(), blender_dir=tmp_path))
    assert r_3d["ok"] is True and r_3d["prompt"] == "a ceramic coffee mug"


def test_circle_search_server_endpoints_and_overlay_compile(tmp_path: Path) -> None:
    overlay_file = Path(__file__).resolve().parent.parent / "paradox" / "desktop" / "circle_overlay.py"
    py_compile.compile(str(overlay_file), doraise=True)

    shot_path = tmp_path / "shot.png"
    shot_path.write_bytes(_sample_png())

    app = create_app(
        db_path=tmp_path / "cs.db",
        settings_path=tmp_path / "settings.json",
        env_path=tmp_path / ".env",
        plugins_dir=tmp_path / "plugins",
        blender_dir=tmp_path / "blender",
        calendar_ics_path=tmp_path / "calendar.ics",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        mcp_config_path=tmp_path / "mcp.json",
        enable_telemetry_loop=False,
    )

    with TestClient(app) as client:
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert "CIRCLE_SEARCH" in names

        with patch("paradox.server.app.launch_circle_overlay", return_value={"ok": True, "pid": 123}):
            ov = client.post("/api/vision/circle-overlay").json()
        assert ov["ok"] is True

        with (
            patch("paradox.vision.circle_search.extract_ocr_text", return_value="Circle Test"),
            patch("paradox.tools.clipboard_tools.write_clipboard_sync", return_value={"ok": True}),
        ):
            res = client.post(
                "/api/vision/circle-search",
                json={"x": 10, "y": 10, "width": 100, "height": 60, "action": "ocr", "screenshot_path": str(shot_path)},
            ).json()
        assert res["ok"] is True and res["ocr_text"] == "Circle Test"
