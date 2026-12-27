"""Tests for PARADOX 2.0 integrations: GroqProvider, Matplotlib Charts, GENERATE_IMAGE, and Tavily/Cartesia."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from paradox.ai.groq_provider import GroqProvider
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.research.visual_gen import render_data_chart
from paradox.tools.base import ToolRegistry
from paradox.tools.doc_tools import register_doc_tools


def test_groq_provider_registered_and_chart_renders(tmp_path: Path) -> None:
    router = ModelRouter(ParadoxSettings())
    assert "groq" in router.providers
    assert isinstance(router.providers["groq"], GroqProvider)

    async def _run() -> None:
        chart_path = tmp_path / "perf.png"
        res = await render_data_chart(
            {
                "type": "bar",
                "title": "Latency Comparison",
                "labels": ["Groq", "Gemini", "Local"],
                "values": [95, 320, 1400],
                "unit": "ms",
            },
            output_path=chart_path,
        )
        assert res is not None
        assert res["ok"] is True
        assert chart_path.is_file()
        assert chart_path.stat().st_size > 5000

        reg = ToolRegistry()
        fake_router = SimpleNamespace(generate=AsyncMock())
        register_doc_tools(reg, fake_router)
        with (
            patch("paradox.tools.doc_tools._resolve_safe_path", side_effect=lambda p: tmp_path / Path(p).name),
            patch("paradox.research.visual_gen.generate_ai_image", new=AsyncMock(return_value={
                "ok": True,
                "path": str(tmp_path / "art.jpg"),
                "filename": "art.jpg",
                "width": 512,
                "height": 512,
                "provider": "huggingface-flux",
            })),
        ):
            img_res = await reg.execute("GENERATE_IMAGE", {"prompt": "futuristic solar city", "filename": "art.jpg"})
        assert img_res.ok is True
        assert img_res.data["provider"] == "huggingface-flux"

    asyncio.run(_run())
