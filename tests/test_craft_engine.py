"""Tests for PARADOX Multi-Stage Craft Knowledge Engine (10-slide/10-page enforcement)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pptx import Presentation

from paradox.research.craft_knowledge import craft_structured_document
from paradox.tools.base import ToolRegistry
from paradox.tools.doc_tools import register_doc_tools


def test_craft_engine_enforces_10_slides_and_builds_multi_layout_pptx(tmp_path: Path) -> None:
    async def _run() -> None:
        # Simulate LLM returning only 4 outline items first -> top-up adds 6 more -> 3 batches of deep writing
        call_idx = 0

        async def _fake_generate(*, system_prompt: str, messages, temperature: float = 0.35):
            nonlocal call_idx
            call_idx += 1
            prompt_txt = messages[0].content
            if "Plan a 10-item outline" in prompt_txt:
                return SimpleNamespace(
                    text=json.dumps(
                        {
                            "title": "Clean Energy 2026",
                            "subtitle": "Global Grid & Storage",
                            "executive_summary": "Analysis of solar, wind, and grid storage.",
                            "key_takeaways": ["Solar LCOE dropped", "LFP batteries dominate"],
                            "slides": [
                                {"heading": f"Topic {i + 1}", "layout": "metrics_grid" if i == 1 else "two_column", "focus": f"Focus {i + 1}", "image_query": ""}
                                for i in range(4)
                            ],
                        }
                    )
                )
            if "Generate EXACTLY 6 MORE" in prompt_txt:
                return SimpleNamespace(
                    text=json.dumps(
                        {
                            "slides": [
                                {"heading": f"Topic {i + 5}", "layout": "two_column", "focus": f"Focus {i + 5}", "image_query": ""}
                                for i in range(6)
                            ]
                        }
                    )
                )
            # Batched writing
            return SimpleNamespace(
                text=json.dumps(
                    {
                        "items": [
                            {
                                "heading": "Written Slide",
                                "layout": "metrics_grid",
                                "paragraphs": ["Deep analysis paragraph."],
                                "bullets": ["Point 1", "Point 2", "Point 3", "Point 4"],
                                "metrics": [{"label": "Efficiency", "value": "94%"}, {"label": "Cost", "value": "-40%"}],
                            }
                            for _ in range(4)
                        ],
                        "comparison_table": {
                            "title": "Storage Tech",
                            "headers": ["Type", "Cycle Life", "Cost"],
                            "rows": [["LFP", "4000+", "Low"], ["Sodium", "3000+", "Very Low"]],
                        },
                    }
                )
            )

        fake_router = SimpleNamespace(generate=AsyncMock(side_effect=_fake_generate))

        with patch("paradox.research.craft_knowledge.is_online", return_value=False):
            doc = await craft_structured_document(
                router=fake_router,
                doc_kind="10-slide presentation",
                topic="Clean Energy",
                target_count=10,
                is_presentation=True,
                research=False,
            )
        assert len(doc["sections"]) == 10
        assert doc["comparison_table"] is not None

        reg = ToolRegistry()
        register_doc_tools(reg, fake_router)
        with (
            patch("paradox.research.craft_knowledge.is_online", return_value=False),
            patch("paradox.tools.doc_tools._resolve_safe_path", side_effect=lambda p: tmp_path / Path(p).name if str(p) != str(tmp_path) else tmp_path),
        ):
            res = await reg.execute(
                "CREATE_PRESENTATION",
                {"topic": "Clean Energy", "filename": "energy10.pptx", "folder": str(tmp_path), "slides": 10},
            )
        assert res.ok is True
        prs = Presentation(str(tmp_path / "energy10.pptx"))
        # 1 title + 10 content + 1 table + 1 takeaways = 13 slides
        assert len(prs.slides) == 13

    asyncio.run(_run())
