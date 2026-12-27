"""Tests for PARADOX dynamic knowledge playbooks and Dual-Brain routing."""

from __future__ import annotations

from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.knowledge import needs_reasoning_model, select_knowledge_playbooks


def test_select_knowledge_playbooks_and_dual_brain_routing() -> None:
    yt_kb = select_knowledge_playbooks("in YouTube find today rasi palan and tell me the results")
    assert "SEARCH & YOUTUBE KNOWLEDGE PLAYBOOK" in yt_kb
    assert "FEW-SHOT EXAMPLES" in yt_kb
    assert "REASONING & VERIFICATION DISCIPLINE" in yt_kb
    assert "DOCUMENTS & PRESENTATION" not in yt_kb

    doc_kb = select_knowledge_playbooks("create a 10 slide presentation on AI")
    assert "DOCUMENTS & PRESENTATION CRAFT PLAYBOOK" in doc_kb

    casual_kb = select_knowledge_playbooks("hi how are you")
    assert "REASONING & VERIFICATION DISCIPLINE" in casual_kb
    assert "SEARCH & YOUTUBE" not in casual_kb

    assert needs_reasoning_model("in YouTube find today rasi palan") is True
    assert needs_reasoning_model("hi") is False

    s = ParadoxSettings()
    s.primary_provider = "groq"
    s.primary_model = "openai/gpt-oss-20b"
    router = ModelRouter(s)
    fast_attempts = router._build_text_attempts(reasoning_mode=False)
    smart_attempts = router._build_text_attempts(reasoning_mode=True)
    assert fast_attempts[0][:2] == ("groq", "openai/gpt-oss-20b")
    assert smart_attempts[0][:2] == ("groq", "openai/gpt-oss-120b")


def test_youtube_watch_playbook_and_recency_regex() -> None:
    from paradox.research.youtube import _RECENCY_YT_RE
    from paradox.tools.base import ToolRegistry
    from paradox.tools.web_tools import WebSessionState, register_web_tools

    watch_kb = select_knowledge_playbooks("watch the video and tell content")
    assert "YOUTUBE_WATCH" in watch_kb
    assert needs_reasoning_model("watch the video and tell content") is True
    assert _RECENCY_YT_RE.search("today rasi palan") is not None

    reg = ToolRegistry()
    register_web_tools(reg, WebSessionState())
    assert reg.get("YOUTUBE_WATCH") is not None


def test_pdf_designer_theme_and_section_visuals() -> None:
    from paradox.research.pdf_designer import render_magazine_html

    html_out = render_magazine_html(
        doc_kind="case study",
        title="EV Battery Recycling",
        subtitle="2026 Industry Report",
        executive_summary="Summary text.",
        key_takeaways=["Point 1"],
        sections=[
            {
                "heading": "Thermal Recovery",
                "paragraphs": ["Detailed paragraph."],
                "bullets": ["95% lithium recovery"],
                "metrics": [{"label": "Recovery", "value": "95%"}],
                "image_data_uri": "data:image/png;base64,AAAA",
                "image_query": "ev battery recycling plant",
            }
        ],
        images=[],
        references=["https://example.com"],
        theme="emerald_eco",
    )
    assert "#047857" in html_out
    assert "data:image/png;base64,AAAA" in html_out
    assert "95%" in html_out


def test_friend_knowledge_persona_and_episodic_context() -> None:
    from paradox.ai.personality import build_system_prompt

    prompt = build_system_prompt(
        language_style="tamil",
        mood="calm",
        system_summary="CPU 12%, RAM 42%, Online",
        recent_events=["[done] YOUTUBE_WATCH: Analyzed video", "Pending reminders: 1 (Call Mom)"],
    )
    assert "BEST-FRIEND & CO-BUILDER KNOWLEDGE" in prompt
    assert "Logith" in prompt
    assert "பேச்சுத் தமிழ்" in prompt
    assert "YOUTUBE_WATCH" in prompt
    assert "Pending reminders: 1" in prompt


def test_pptx_designer_dynamic_theme_and_clean_bullets(tmp_path) -> None:
    import asyncio
    from pptx import Presentation
    from paradox.research.pptx_designer import _clean_bullet_text, create_pptx_deck

    assert _clean_bullet_text("Left: Stator coils") == "Stator coils"
    assert _clean_bullet_text("Right: Pulse rate") == "Pulse rate"

    out_pptx = tmp_path / "emerald.pptx"
    asyncio.run(
        create_pptx_deck(
            output_path=out_pptx,
            title="Solar Microgrids",
            subtitle="2026 Deck",
            slides_data=[{"heading": "Grid Storage", "bullets": ["Left: LFP cells", "Right: 94% efficiency"]}],
            theme="emerald_eco",
        )
    )
    prs = Presentation(str(out_pptx))
    assert len(prs.slides) == 2
