"""Tests for Phase 2C web/SSRF safety, formatted PDF/DOCX docs, PDF reader, and WhatsApp."""

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from paradox.ai.base import ModelResponse
from paradox.config import ParadoxSettings
from paradox.memory.store import MemoryStore
from paradox.ai.router import ModelRouter
from paradox.server.app import create_app
from paradox.tools import WebSessionState, build_default_registry
from paradox.tools.web_tools import _is_safe_public_url


def test_ssrf_url_validation_and_search_result_memory(tmp_path: Path, monkeypatch) -> None:
    assert _is_safe_public_url("https://docs.python.org/3/")[0] is True
    assert _is_safe_public_url("http://127.0.0.1:8765")[0] is False
    assert _is_safe_public_url("http://localhost/admin")[0] is False
    assert _is_safe_public_url("http://192.168.0.10/")[0] is False
    assert _is_safe_public_url("file:///etc/passwd")[0] is False

    store = MemoryStore(db_path=tmp_path / "mem.db")
    web_state = WebSessionState(
        last_query="python tutorials",
        last_results=[
            {"index": "1", "title": "First", "url": "https://example.com/1", "snippet": ""},
            {"index": "2", "title": "Second", "url": "https://example.com/2", "snippet": ""},
        ],
    )
    opened: list[str] = []
    monkeypatch.setattr("paradox.tools.web_tools._open_in_browser", lambda u: (opened.append(u) or True, f"Opened {u}"))

    registry = build_default_registry(store, web_state=web_state)
    res = asyncio.run(registry.execute("OPEN_URL", {"result_index": 2}))
    assert res.ok is True
    assert opened == ["https://example.com/2"]


def test_formatted_pdf_docx_assignment_and_read_pdf(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    store = MemoryStore(db_path=tmp_path / "mem.db")
    router = ModelRouter(ParadoxSettings())

    async def _fake_gen(*, system_prompt, messages, temperature=None):
        return ModelResponse(
            text='{"title": "Linux Process Scheduling", "subtitle": "OS Assignment", "sections": [{"heading": "Introduction", "paragraphs": ["CFS balances CPU time fairly across runnable tasks."], "bullets": ["O(log N) red-black tree", "Low latency interactivity"]}]}',
            provider="gemini",
            model="gemini-3.1-flash-lite",
            latency_ms=25,
        )

    router.generate = _fake_gen  # type: ignore[method-assign]
    registry = build_default_registry(store, router=router)

    # 1) Create formatted PDF assignment (offline research=False so test stays deterministic)
    pdf_res = asyncio.run(
        registry.execute(
            "CREATE_ASSIGNMENT",
            {"topic": "Linux Process Scheduling", "filename": "sched.pdf", "folder": "~/Documents", "format": "pdf", "research": False},
        )
    )
    assert pdf_res.ok is True
    pdf_path = tmp_path / "Documents" / "sched.pdf"
    assert pdf_path.exists() and pdf_path.stat().st_size > 500

    # 2) Verify READ_PDF extracts text from the generated PDF
    read_res = asyncio.run(registry.execute("READ_PDF", {"path": "~/Documents/sched.pdf"}))
    assert read_res.ok is True
    assert "Linux Process Scheduling" in read_res.data["content"]
    assert "CFS balances CPU time fairly" in read_res.data["content"]

    # 3) Overwriting existing PDF triggers confirmation gate
    dup_res = asyncio.run(
        registry.execute(
            "CREATE_ASSIGNMENT",
            {"topic": "Linux Process Scheduling", "filename": "sched.pdf", "folder": "~/Documents", "format": "pdf", "research": False},
        )
    )
    assert dup_res.ok is False
    assert dup_res.requires_confirmation is True

    # 4) Create formatted DOCX case study
    docx_res = asyncio.run(
        registry.execute(
            "CREATE_CASE_STUDY",
            {"topic": "Wayland Security Model", "filename": "wayland.docx", "folder": "~/Documents", "format": "docx", "research": False},
        )
    )
    assert docx_res.ok is True
    assert (tmp_path / "Documents" / "wayland.docx").stat().st_size > 1000

    # 5) Rename file cleanly
    ren_res = asyncio.run(
        registry.execute("RENAME_FILE", {"source": "~/Documents/wayland.docx", "new_name": "wayland_study.docx"})
    )
    assert ren_res.ok is True
    assert (tmp_path / "Documents" / "wayland_study.docx").exists()


def test_whatsapp_find_and_confirmation_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("paradox.tools.whatsapp_tools.is_online", lambda: True)
    store = MemoryStore(db_path=tmp_path / "mem.db")
    store.upsert_memory("whatsapp_contacts", "Amma", "+919876543210")

    registry = build_default_registry(store)
    found = asyncio.run(registry.execute("WHATSAPP_FIND", {"contact": "Amma"}))
    assert found.ok is True
    assert found.data["contacts"][0]["phone"] == "+919876543210"

    # Unverified unknown contact must fail cleanly
    unknown = asyncio.run(registry.execute("WHATSAPP_FIND", {"contact": "RandomPerson"}))
    assert unknown.ok is False

    # Sending message requires explicit confirmation
    gate = asyncio.run(registry.execute("WHATSAPP_SEND", {"recipient": "Amma", "message": "Reached safely"}))
    assert gate.ok is False
    assert gate.requires_confirmation is True
    assert "919876543210" in (gate.confirmation_prompt or "")


def test_server_phase2c_health_and_tool_count(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "srv.db",
        settings_path=tmp_path / "settings.json",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        enable_telemetry_loop=False,
    )
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["phase"] in {"2C", "3A", "3B", "4.0", "6.0", "7.0", "8.0"}
        assert h["tools_count"] >= 36
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        for expected in ("WEB_SEARCH", "GOOGLE_SEARCH", "YOUTUBE_SEARCH", "OPEN_URL", "READ_WEBPAGE", "READ_PDF", "CREATE_ASSIGNMENT", "CREATE_CASE_STUDY", "WHATSAPP_OPEN", "WHATSAPP_FIND", "WHATSAPP_SEND"):
            assert expected in names
