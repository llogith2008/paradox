"""Tests for PARADOX SKILL.md loader, parallel subagent workflow, MCP client, and checklist/question tools."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from paradox.skills import discover_skills, list_skills_summary, load_skill_content
from paradox.tools.agent_tools import register_agent_tools
from paradox.tools.base import ToolRegistry
from paradox.tools.mcp_tools import register_mcp_tools


def test_skill_loader_discovers_and_loads_builtin_skills() -> None:
    skills = discover_skills()
    assert "deep-research" in skills
    assert "code-review" in skills
    assert "app-builder" in skills
    assert "parallel-agents" in skills

    summary = list_skills_summary()
    assert "AVAILABLE SKILLS" in summary
    assert "deep-research" in summary

    spec = load_skill_content("deep-research")
    assert spec is not None
    assert "PARALLEL_WORKFLOW" in spec.body


def test_agent_tools_subagent_parallel_steps_and_question() -> None:
    async def _fake_gen(*, system_prompt, messages, temperature=0.3, reasoning_mode=True):
        return SimpleNamespace(text=f"Handled: {messages[0].content[:40]}", model="mock-120b", provider="groq")

    fake_router = SimpleNamespace(generate=AsyncMock(side_effect=_fake_gen))
    reg = ToolRegistry()
    register_agent_tools(reg, router=fake_router)

    r_skill = asyncio.run(reg.execute("LOAD_SKILL", {"name": "code-review"}))
    assert r_skill.ok is True
    assert "CODE_TEST" in r_skill.data["instructions"]

    r_sub = asyncio.run(reg.execute("SUBAGENT_RUN", {"role": "Security Auditor", "task": "Check auth flow"}))
    assert r_sub.ok is True
    assert "Handled:" in r_sub.data["output"]

    r_par = asyncio.run(
        reg.execute(
            "PARALLEL_WORKFLOW",
            {
                "tasks": [
                    {"role": "Researcher A", "task": "Find battery cost trends"},
                    {"role": "Researcher B", "task": "Find solid state timelines"},
                ],
                "synthesize_goal": "Combine battery research",
            },
        )
    )
    assert r_par.ok is True
    assert len(r_par.data["workers"]) == 2
    assert r_par.data["synthesis"]

    r_steps = asyncio.run(
        reg.execute(
            "UPDATE_STEPS",
            {"steps": [{"title": "Load skill", "status": "done"}, {"title": "Run tests", "status": "in_progress"}]},
        )
    )
    assert r_steps.ok is True
    assert "1/2 done" in r_steps.summary

    r_q = asyncio.run(reg.execute("ASK_QUESTION", {"question": "Which DB?", "options": ["SQLite", "Postgres"]}))
    assert r_q.ok is True
    assert r_q.data["options"] == ["SQLite", "Postgres"]


def test_mcp_tools_add_and_list_servers(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp_servers.json"
    reg = ToolRegistry()
    register_mcp_tools(reg, config_path=cfg)

    r_add = asyncio.run(reg.execute("MCP_ADD_SERVER", {"name": "docs", "url": "http://127.0.0.1:9999/mcp"}))
    assert r_add.ok is True

    r_list = asyncio.run(reg.execute("MCP_LIST_SERVERS", {}))
    assert r_list.ok is True
    assert len(r_list.data["servers"]) == 1
    assert r_list.data["servers"][0]["name"] == "docs"


def test_visual_audit_pptx_structural(tmp_path: Path) -> None:
    from paradox.research.pptx_designer import create_pptx_deck
    from paradox.research.visual_audit import audit_visual_document

    out_pptx = tmp_path / "audit_test.pptx"
    asyncio.run(
        create_pptx_deck(
            output_path=out_pptx,
            title="Audit Test",
            subtitle="Sub",
            slides_data=[{"heading": "Overview", "bullets": ["Point 1", "Point 2", "Point 3"]}],
        )
    )
    res = asyncio.run(audit_visual_document(out_pptx, run_vision=False))
    assert res["ok"] is True
    assert res["slides"] == 2
    assert res["thin_slides"] == []


def test_all_11_skills_and_web_builder(tmp_path: Path) -> None:
    from paradox.knowledge import needs_reasoning_model, select_knowledge_playbooks
    from paradox.research.web_builder import build_modern_website

    skills = discover_skills()
    for expected in (
        "web-builder",
        "backend-api",
        "security-audit",
        "diagrams-dataviz",
        "devops-linux",
        "media-browser",
        "visual-qa",
    ):
        assert expected in skills

    assert needs_reasoning_model("create a restaurant website") is True
    kb = select_knowledge_playbooks("create a restaurant website")
    assert "CREATE_WEBSITE" in kb

    async def _fake_gen(*, system_prompt, messages, temperature=0.35, reasoning_mode=True):
        return SimpleNamespace(
            text="<!DOCTYPE html><html><head><title>Test</title></head><body><header><h1>Gourmet</h1></header>" + ("<section>Card</section>" * 40) + "</body></html>"
        )

    fake_router = SimpleNamespace(generate=AsyncMock(side_effect=_fake_gen))
    out_html = tmp_path / "site.html"
    res = asyncio.run(build_modern_website(router=fake_router, topic="Gourmet Haven Restaurant", output_path=out_html))
    assert res["ok"] is True
    assert out_html.is_file()


def test_engineering_reference_skill_and_reference_sheet_pdf() -> None:
    from paradox.research.pdf_designer import render_reference_sheet_html

    spec = load_skill_content("engineering-reference")
    assert spec is not None
    assert "SCR (Thyristor)" in spec.body
    assert "Bernoulli" in spec.body

    html_ref = render_reference_sheet_html(
        title="Power Electronics Reference Guide",
        subtitle="Core semiconductor devices",
        sections=[{"heading": "Commutation", "paragraphs": [], "bullets": ["Natural (Class F)", "Forced (Classes A-E)"]}],
        comparison_table={"title": "Comparison", "headers": ["Device", "Control"], "rows": [["MOSFET", "Gate"]]},
    )
    assert "#2563eb" in html_ref
    assert "MOSFET" in html_ref


def test_tool_equipped_subagent_and_context_compaction(tmp_path: Path) -> None:
    from paradox.ai.router import ModelRouter
    from paradox.config import ParadoxSettings
    from paradox.memory.context import ConversationManager
    from paradox.memory.store import MemoryStore

    call_n = 0

    async def _fake_tool_subagent(*, system_prompt, messages, temperature=0.3, reasoning_mode=True):
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            return SimpleNamespace(text='```json\n{"tool": "LOAD_SKILL", "args": {"name": "security-audit"}}\n```', model="m", provider="p")
        return SimpleNamespace(text="Audited using security-audit skill.", model="m", provider="p")

    reg = ToolRegistry()
    register_agent_tools(reg, router=SimpleNamespace(generate=AsyncMock(side_effect=_fake_tool_subagent)))
    r = asyncio.run(reg.execute("SUBAGENT_RUN", {"role": "Sec Agent", "task": "Audit security", "allow_tools": True}))
    assert r.ok is True
    assert "LOAD_SKILL" in r.data["tools_used"]

    store = MemoryStore(db_path=tmp_path / "m.db")
    eng = ConversationManager(store=store, router=ModelRouter(ParadoxSettings()), settings=ParadoxSettings())
    msgs = [{"id": i, "role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i} details"} for i in range(20)]
    tail, summary = eng._compact_history(msgs, keep_tail=6)
    assert len(tail) == 6
    assert "Turn 0 details" in summary


def test_branched_coding_subagent_and_generate_image(tmp_path: Path, monkeypatch) -> None:
    from paradox.ai.router import ModelRouter
    from paradox.config import ParadoxSettings
    from paradox.tools.doc_tools import register_doc_tools

    async def _fake_coder(*, system_prompt, messages, temperature=0.3, reasoning_mode=True):
        assert "Isolated workspace directory:" in system_prompt
        return SimpleNamespace(text="Completed isolated edit.", model="m", provider="p")

    reg = ToolRegistry()
    register_agent_tools(reg, router=SimpleNamespace(generate=AsyncMock(side_effect=_fake_coder)))
    r_sub = asyncio.run(reg.execute("SUBAGENT_RUN", {"role": "Coder", "task": "Refactor helper", "workspace": "branch"}))
    assert r_sub.ok is True
    assert r_sub.data["workspace"] == "branch"

    fake_img = tmp_path / "gen.png"
    fake_img.write_bytes(b"\x89PNG\r\n\x1a\n")

    async def _fake_gen_img(prompt: str, output_path=None):
        return {"ok": True, "path": str(output_path or fake_img), "source": "mock"}

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("paradox.research.visual_gen.generate_ai_image", _fake_gen_img)
    doc_reg = ToolRegistry()
    register_doc_tools(doc_reg, ModelRouter(ParadoxSettings()))
    r_img = asyncio.run(doc_reg.execute("GENERATE_IMAGE", {"prompt": "Futuristic solar boat", "folder": "~/Downloads"}))
    assert r_img.ok is True
    assert doc_reg.get("GENERATE_IMAGE") is not None
