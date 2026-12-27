"""Tests for Phase 3A headless browsing, topic photo validation, and magazine HTML-to-PDF."""

import asyncio
import base64
import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pypdf import PdfReader

from paradox.ai.base import ModelResponse
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.memory.store import MemoryStore
from paradox.research.browser import _extract_html_content, browse_page
from paradox.research.images import _sync_download_and_validate
from paradox.research.pdf_designer import render_magazine_html, render_pdf_from_html
from paradox.server.app import create_app
from paradox.tools import build_default_registry


def _make_photo_data_uri(color=(20, 120, 220)) -> tuple[bytes, str]:
    img = Image.new("RGB", (600, 340), color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 560, 300], outline=(255, 255, 255), width=4)
    draw.text((80, 150), "PHASE 3A VISUAL", fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    raw = buf.getvalue()
    return raw, "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def test_html_content_and_image_candidate_extraction() -> None:
    html = """
    <html>
      <head>
        <title>Quantum Computing Overview</title>
        <meta property="og:image" content="https://example.org/hero.jpg" />
      </head>
      <body>
        <nav>Menu Home About</nav>
        <main>
          <article>
            <h1>Quantum Computing</h1>
            <p>Qubits use superposition and entanglement to solve specific problems exponentially faster.</p>
            <img src="/images/icon.svg" alt="skip svg" />
            <img src="/images/quantum-chip.png" alt="Quantum processor chip" />
          </article>
        </main>
        <footer>Copyright 2026</footer>
      </body>
    </html>
    """
    parsed = _extract_html_content(html, "https://example.org/quantum")
    assert parsed["title"] == "Quantum Computing Overview"
    assert "superposition" in parsed["content"]
    assert "Menu Home About" not in parsed["content"]
    urls = [i["url"] for i in parsed["images"]]
    assert "https://example.org/hero.jpg" in urls
    assert "https://example.org/images/quantum-chip.png" in urls
    assert all(not u.endswith(".svg") for u in urls)


def test_browse_page_blocks_ssrf() -> None:
    res = asyncio.run(browse_page("http://127.0.0.1:8765/api/health"))
    assert res["ok"] is False
    assert "Blocked" in res["error"]


def test_image_validation_rejects_tiny_icons(tmp_path: Path, monkeypatch) -> None:
    tiny = Image.new("RGB", (40, 40), color=(255, 0, 0))
    buf = io.BytesIO()
    tiny.save(buf, format="PNG")
    tiny_bytes = buf.getvalue()

    class _FakeResp:
        def __init__(self, content: bytes, status_code: int = 200) -> None:
            self.content = content
            self.status_code = status_code

    monkeypatch.setattr("paradox.research.images.requests.get", lambda *a, **kw: _FakeResp(tiny_bytes))
    assert _sync_download_and_validate({"url": "https://example.org/tiny.png"}, tmp_path) is None

    big_bytes, _ = _make_photo_data_uri()
    monkeypatch.setattr("paradox.research.images.requests.get", lambda *a, **kw: _FakeResp(big_bytes))
    saved = _sync_download_and_validate({"url": "https://example.org/photo.jpg", "alt": "Big Photo"}, tmp_path)
    assert saved is not None
    assert saved["width"] == 600
    assert Path(saved["path"]).exists()


def test_magazine_html_to_chrome_pdf_and_case_study_tool(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _, data_uri = _make_photo_data_uri()
    html = render_magazine_html(
        doc_kind="case study",
        title="Renewable Microgrids",
        subtitle="Phase 3A Deep Research Study",
        executive_summary="Microgrids improve resilience and integrate solar storage cleanly.",
        key_takeaways=["Higher grid resilience", "Lower peak diesel usage"],
        sections=[
            {"heading": "Architecture", "paragraphs": ["Solar PV arrays pair with battery inverters."], "bullets": ["Islanded mode", "Grid-tied mode"]},
            {"heading": "Economics", "paragraphs": ["Levelized costs dropped steadily."], "bullets": []},
        ],
        images=[{"caption": "Solar Microgrid Diagram", "data_uri": data_uri}],
        references=["National Lab Study — https://example.org/study"],
        comparison_table={"title": "Mode Comparison", "headers": ["Mode", "Latency", "Backup"], "rows": [["Grid-Tied", "Fast", "Shared"], ["Islanded", "Instant", "Local"]]},
    )
    out_pdf = tmp_path / "mag.pdf"
    ok = asyncio.run(render_pdf_from_html(html, out_pdf, title="Renewable Microgrids"))
    assert ok is True
    assert out_pdf.exists() and out_pdf.stat().st_size > 10000
    reader = PdfReader(str(out_pdf))
    assert len(reader.pages) >= 1
    extracted = " ".join(" ".join(p.extract_text() or "" for p in reader.pages).split())
    assert "Renewable Microgrids" in extracted
    assert "EXECUTIVE OVERVIEW" in extracted

    # Test CREATE_CASE_STUDY tool wired with mocked deep_research_topic
    store = MemoryStore(db_path=tmp_path / "mem.db")
    router = ModelRouter(ParadoxSettings())

    async def _fake_gen(*, system_prompt, messages, temperature=None):
        return ModelResponse(
            text='{"title": "Edge AI Systems", "subtitle": "Case Study", "executive_summary": "Running models locally reduces latency.", "key_takeaways": ["Low latency", "Offline privacy"], "sections": [{"heading": "Overview", "paragraphs": ["Edge AI runs inference directly on devices."], "bullets": ["NPUs", "Quantization"]}]}',
            provider="gemini",
            model="gemini-3.1-flash-lite",
            latency_ms=20,
        )

    async def _fake_deep(topic, max_sources=4, max_images=4):
        return {
            "ok": True,
            "topic": topic,
            "sources": [{"title": "Edge AI Guide", "url": "https://example.org/edge", "content": "Edge AI overview text."}],
            "search_hits": [],
            "images": [{"caption": "Edge NPU Chip", "path": str(tmp_path / "img.jpg"), "source_url": "https://example.org/edge", "data_uri": data_uri}],
        }

    router.generate = _fake_gen  # type: ignore[method-assign]
    monkeypatch.setattr("paradox.tools.doc_tools.deep_research_topic", _fake_deep)
    monkeypatch.setattr("paradox.tools.doc_tools.is_online", lambda: True)

    registry = build_default_registry(store, router=router)
    res = asyncio.run(
        registry.execute(
            "CREATE_CASE_STUDY",
            {"topic": "Edge AI Systems", "filename": "edge_ai.pdf", "folder": "~/Documents"},
        )
    )
    assert res.ok is True
    assert res.data["images_embedded"] == 1
    assert res.data["sources_analyzed"] == 1
    assert (tmp_path / "Documents" / "edge_ai.pdf").exists()


def test_server_phase3a_health_and_doc_view(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    docs_dir = tmp_path / "Documents"
    docs_dir.mkdir(parents=True)
    pdf_file = docs_dir / "sample.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")

    app = create_app(
        db_path=tmp_path / "srv.db",
        settings_path=tmp_path / "settings.json",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        enable_telemetry_loop=False,
    )
    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["phase"] in {"3A", "3B", "4.0", "6.0", "7.0", "8.0"}
        assert h["tools_count"] >= 38
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {"BROWSE_PAGE", "DEEP_RESEARCH"}.issubset(names)
        assert client.get("/api/docs/view", params={"path": str(pdf_file)}).status_code == 200
        assert client.get("/api/docs/view", params={"path": "/etc/passwd"}).status_code == 400
