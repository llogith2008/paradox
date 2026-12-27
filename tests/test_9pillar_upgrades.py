"""Tests for 9-pillar upgrades: DDG unwrapping, image relevance, PPTX fix, YouTube-to-PDF, and RAM vision."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from paradox.research.images import _relevance_score
from paradox.tools.base import ToolRegistry
from paradox.tools.doc_tools import register_doc_tools
from paradox.tools.web_tools import _unwrap_ddg_href
from paradox.vision.circle_search import crop_region_from_png
from paradox.vision.screen import ScreenCaptureManager


def test_ddg_redirect_unwrapping_and_image_relevance() -> None:
    assert _unwrap_ddg_href("/l/?uddg=https%3A%2F%2Fexample.com%2Farticle&rut=123") == "https://example.com/article"
    assert _unwrap_ddg_href("//duckduckgo.com/l/?uddg=https%3A%2F%2Fpython.org") == "https://python.org"
    assert _unwrap_ddg_href("https://docs.python.org") == "https://docs.python.org"

    tokens = {"quantum", "computing"}
    good = _relevance_score({"alt": "Quantum computing processor chip", "url": "https://ex.com/quantum.jpg"}, tokens)
    bad = _relevance_score({"alt": "", "url": "https://ex.com/site-logo-banner.png"}, tokens)
    assert good > bad


def test_in_memory_screen_capture_and_circle_crop_zero_disk_writes(tmp_path: Path) -> None:
    img = Image.new("RGB", (320, 200), (10, 40, 90))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    mgr = ScreenCaptureManager(output_dir=tmp_path)
    mgr.update_hud_frame(png_bytes)
    shot = mgr.capture_screen(save_to_disk=False)
    assert shot.ok is True
    assert shot.path is None
    assert shot.source == "hud_screen_share_ram"

    cropped = crop_region_from_png(shot.png_bytes, 20, 20, 120, 80, output_dir=tmp_path, save_to_disk=False)
    assert cropped["ok"] is True
    assert cropped["path"] is None
    assert cropped["width"] == 120
    assert list(tmp_path.iterdir()) == []


def test_create_presentation_and_youtube_to_pdf_tools(tmp_path: Path) -> None:
    async def _run() -> None:
        reg = ToolRegistry()
        fake_router = SimpleNamespace(
            generate=AsyncMock(
                return_value=SimpleNamespace(
                    text=json.dumps(
                        {
                            "title": "Neural Networks Overview",
                            "subtitle": "Core Architectures",
                            "executive_summary": "A concise overview of modern neural networks.",
                            "key_takeaways": ["Transformers scale well", "Attention enables context"],
                            "sections": [
                                {"heading": "Perceptrons", "bullets": ["Weights and biases", "Activation functions"]},
                                {"heading": "Transformers", "bullets": ["Self-attention", "Parallel training", "Positional encoding", "Scaling laws"]},
                            ],
                            "comparison_table": {
                                "title": "Architecture Comparison",
                                "headers": ["Model", "Context", "Speed"],
                                "rows": [["RNN", "Sequential", "Slow"], ["Transformer", "Parallel", "Fast"]],
                            },
                        }
                    ),
                    provider="gemini",
                    model="gemini-2.5-flash",
                )
            )
        )
        register_doc_tools(reg, fake_router)

        with (
            patch("paradox.tools.doc_tools.is_online", return_value=False),
            patch("paradox.tools.doc_tools._resolve_safe_path", side_effect=lambda p: tmp_path / Path(p).name if str(p) != str(tmp_path) else tmp_path),
        ):
            pres_res = await reg.execute(
                "CREATE_PRESENTATION",
                {"topic": "Neural Networks", "filename": "nn_deck.pptx", "folder": str(tmp_path), "slides": 4},
            )
        assert pres_res.ok is True
        assert Path(pres_res.data["path"]).is_file()
        assert Path(pres_res.data["path"]).stat().st_size > 1000

        # Test YOUTUBE_TO_PDF end-to-end with mocked transcript + keyframe
        kf = tmp_path / "kf1.jpg"
        Image.new("RGB", (320, 180), (20, 80, 140)).save(kf, format="JPEG")
        with (
            patch("paradox.tools.doc_tools._resolve_safe_path", side_effect=lambda p: tmp_path / Path(p).name if str(p) != str(tmp_path) else tmp_path),
            patch("paradox.research.youtube.fetch_youtube_transcript", new=AsyncMock(return_value={
                "ok": True,
                "video_id": "dQw4w9WgXcQ",
                "title": "Test Lecture",
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "transcript": "Neural networks learn representations through gradient descent.",
            })),
            patch("paradox.research.youtube.extract_youtube_keyframes", new=AsyncMock(return_value=[
                {"path": str(kf), "filename": "kf1.jpg", "caption": "Keyframe #1", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
            ])),
        ):
            yt_res = await reg.execute(
                "YOUTUBE_TO_PDF",
                {"video": "dQw4w9WgXcQ", "filename": "lecture_notes.pdf", "folder": str(tmp_path)},
            )
        assert yt_res.ok is True
        assert yt_res.data["frames_captured"] == 1
        assert Path(yt_res.data["path"]).is_file()
        assert Path(yt_res.data["path"]).stat().st_size > 500

    asyncio.run(_run())
