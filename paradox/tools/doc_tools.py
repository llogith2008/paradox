"""Phase 2C PDF reader and formatted Assignment / Case-Study / Report generator."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from docx import Document
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from paradox.ai.base import ChatMessage
from paradox.ai.router import ModelRouter
from paradox.research.browser import deep_research_topic
from paradox.research.pdf_designer import render_magazine_html, render_pdf_from_html, render_reference_sheet_html
from paradox.research.pptx_designer import create_pptx_deck
from paradox.system.telemetry import is_online
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.file_tools import _resolve_safe_path

_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")


def _write_formatted_pdf(path: Path, title: str, subtitle: str, sections: list[dict[str, Any]], references: list[str]) -> None:
    """Render a cleanly aligned, readable A4 PDF document."""
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ParadoxTitle",
        parent=styles["Title"],
        fontSize=20,
        leading=25,
        spaceAfter=6,
    )
    sub_style = ParagraphStyle(
        "ParadoxSub",
        parent=styles["Normal"],
        fontSize=10.5,
        leading=14,
        textColor="#4a5568",
        spaceAfter=16,
    )
    h_style = ParagraphStyle(
        "ParadoxHeading",
        parent=styles["Heading2"],
        fontSize=13,
        leading=17,
        spaceBefore=10,
        spaceAfter=5,
    )
    body_style = ParagraphStyle(
        "ParadoxBody",
        parent=styles["Normal"],
        fontSize=10.5,
        leading=15,
        spaceAfter=6,
    )
    bullet_style = ParagraphStyle(
        "ParadoxBullet",
        parent=body_style,
        leftIndent=16,
        spaceAfter=4,
    )

    story: list[Any] = [
        Paragraph(xml_escape(title), title_style),
        Paragraph(xml_escape(subtitle), sub_style),
    ]
    for sec in sections:
        heading = str(sec.get("heading") or "Section")
        story.append(Paragraph(xml_escape(heading), h_style))
        for para in sec.get("paragraphs", []):
            if str(para).strip():
                story.append(Paragraph(xml_escape(str(para).strip()), body_style))
        for bullet in sec.get("bullets", []):
            if str(bullet).strip():
                story.append(Paragraph(f"• {xml_escape(str(bullet).strip())}", bullet_style))
        story.append(Spacer(1, 0.2 * cm))

    if references:
        story.append(Paragraph("References", h_style))
        for ref in references:
            story.append(Paragraph(f"• {xml_escape(str(ref))}", bullet_style))

    def _add_page_number(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 8.5)
        canvas.drawRightString(A4[0] - 2 * cm, 1.2 * cm, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=2.0 * cm,
        rightMargin=2.0 * cm,
        topMargin=2.0 * cm,
        bottomMargin=2.0 * cm,
        title=title,
    )
    doc.build(story, onFirstPage=_add_page_number, onLaterPages=_add_page_number)


def _write_formatted_docx(path: Path, title: str, subtitle: str, sections: list[dict[str, Any]], references: list[str]) -> None:
    """Render a cleanly styled Word (.docx) document."""
    doc = Document()
    doc.add_heading(title, level=0)
    if subtitle:
        p = doc.add_paragraph(subtitle)
        p.italic = True

    for sec in sections:
        doc.add_heading(str(sec.get("heading") or "Section"), level=1)
        for para in sec.get("paragraphs", []):
            if str(para).strip():
                doc.add_paragraph(str(para).strip())
        for bullet in sec.get("bullets", []):
            if str(bullet).strip():
                doc.add_paragraph(str(bullet).strip(), style="List Bullet")

    if references:
        doc.add_heading("References", level=1)
        for ref in references:
            doc.add_paragraph(str(ref), style="List Bullet")

    doc.save(str(path))


def _write_formatted_markdown(path: Path, title: str, subtitle: str, sections: list[dict[str, Any]], references: list[str]) -> None:
    lines = [f"# {title}", f"*{subtitle}*", ""]
    for sec in sections:
        lines.append(f"## {sec.get('heading', 'Section')}")
        for para in sec.get("paragraphs", []):
            if str(para).strip():
                lines.append(str(para).strip())
                lines.append("")
        for bullet in sec.get("bullets", []):
            if str(bullet).strip():
                lines.append(f"- {str(bullet).strip()}")
        lines.append("")
    if references:
        lines.append("## References")
        for ref in references:
            lines.append(f"- {ref}")
    path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")


def _extract_first_json_obj(text: str) -> dict[str, Any] | None:
    """Safely extract the first valid JSON object from LLM text without greedy brace spans."""
    dec = json.JSONDecoder()
    idx = text.find("{")
    while idx >= 0:
        try:
            obj, _ = dec.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return None


async def _generate_structured_doc(
    *,
    router: ModelRouter,
    doc_kind: str,
    topic: str,
    research: bool = True,
    target_count: int = 6,
    is_presentation: bool = False,
    custom_instructions: str = "",
) -> dict[str, Any]:
    """Delegate to PARADOX's Multi-Stage Craft Knowledge Engine."""
    from paradox.research.craft_knowledge import craft_structured_document

    return await craft_structured_document(
        router=router,
        doc_kind=doc_kind,
        topic=topic,
        target_count=target_count,
        is_presentation=is_presentation,
        research=research,
        custom_instructions=custom_instructions,
        deep_research_fn=deep_research_topic,
        is_online_fn=is_online,
    )


def register_doc_tools(registry: ToolRegistry, router: ModelRouter) -> None:
    """Register PDF reading, file renaming, and formatted Assignment/Case Study tools."""

    def read_pdf(path: str, max_pages: int = 12, max_chars: int = 8000) -> ToolResult:
        try:
            target = _resolve_safe_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="READ_PDF", summary=str(exc), error=str(exc))

        if not target.is_file():
            return ToolResult(ok=False, tool="READ_PDF", summary=f"PDF not found: {target}", error="File not found.")
        try:
            reader = PdfReader(str(target))
            total_pages = len(reader.pages)
            chunks: list[str] = []
            for idx, page in enumerate(reader.pages[:max(1, min(int(max_pages), 40))], start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    chunks.append(f"[Page {idx}]\n{txt}")
            joined = "\n\n".join(chunks)[:max(500, min(int(max_chars), 15000))]
            return ToolResult(
                ok=True,
                tool="READ_PDF",
                summary=f"Extracted text from {min(total_pages, int(max_pages))}/{total_pages} page(s) of {target.name}.",
                data={"path": str(target), "total_pages": total_pages, "content": joined},
            )
        except Exception as exc:
            return ToolResult(ok=False, tool="READ_PDF", summary=f"Failed reading PDF: {exc}", error=str(exc))

    def rename_file(source: str, new_name: str, _confirmed: bool = False) -> ToolResult:
        try:
            src = _resolve_safe_path(source)
            clean_name = Path(new_name.strip()).name
            if not clean_name:
                raise ValueError("New filename cannot be empty.")
            dst = _resolve_safe_path(str(src.parent / clean_name))
        except ValueError as exc:
            return ToolResult(ok=False, tool="RENAME_FILE", summary=str(exc), error=str(exc))

        if not src.exists():
            return ToolResult(ok=False, tool="RENAME_FILE", summary=f"Source not found: {src}", error="Source missing.")
        if dst.exists() and not _confirmed:
            return ToolResult(
                ok=False,
                tool="RENAME_FILE",
                summary=f"Target '{dst.name}' already exists. Confirmation required.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing '{dst}' when renaming '{src.name}'?",
                data={"source": str(src), "destination": str(dst)},
            )
        src.rename(dst)
        return ToolResult(ok=True, tool="RENAME_FILE", summary=f"Renamed '{src.name}' to '{dst.name}'.", data={"path": str(dst)})

    async def _build_formatted_doc(
        *,
        tool_name: str,
        doc_kind: str,
        topic: str,
        filename: str = "",
        folder: str = "~/Documents",
        fmt: str = "pdf",
        pages: int = 6,
        custom_instructions: str = "",
        research: bool = True,
        confirmed: bool = False,
    ) -> ToolResult:
        ext = fmt.strip().lower().lstrip(".")
        if ext not in {"pdf", "docx", "md"}:
            ext = "pdf"

        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", topic.strip()).strip("_").lower()[:45] or doc_kind.replace(" ", "_")
        chosen_name = Path(filename.strip()).name if filename.strip() else f"{slug}.{ext}"
        if "." not in chosen_name:
            chosen_name += f".{ext}"
        else:
            ext = Path(chosen_name).suffix.lower().lstrip(".") or ext

        try:
            base = _resolve_safe_path(folder, default_base=Path.home() / "Documents")
            target = _resolve_safe_path(str(base / chosen_name))
        except ValueError as exc:
            return ToolResult(ok=False, tool=tool_name, summary=str(exc), error=str(exc))

        if target.exists() and not confirmed:
            return ToolResult(
                ok=False,
                tool=tool_name,
                summary=f"File '{target}' already exists. Confirmation required to overwrite.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing document '{target}'?",
                data={"path": str(target)},
            )

        doc_data = await _generate_structured_doc(
            router=router,
            doc_kind=doc_kind,
            topic=topic,
            research=research,
            target_count=max(3, min(int(pages), 15)),
            is_presentation=False,
            custom_instructions=custom_instructions,
        )
        title = doc_data["title"]
        subtitle = doc_data["subtitle"]
        sections = doc_data["sections"]
        refs = doc_data["references"]
        images = doc_data["images"]

        target.parent.mkdir(parents=True, exist_ok=True)
        if ext == "pdf":
            use_ref_style = any(
                k in f"{doc_kind} {custom_instructions}".lower()
                for k in ("reference", "cheatsheet", "cheat sheet", "formula", "quick guide")
            )
            if use_ref_style:
                html_doc = render_reference_sheet_html(
                    title=title,
                    subtitle=subtitle,
                    sections=sections,
                    comparison_table=doc_data["comparison_table"],
                    references=refs,
                )
            else:
                html_doc = render_magazine_html(
                    doc_kind=doc_kind,
                    title=title,
                    subtitle=subtitle,
                    executive_summary=doc_data["executive_summary"],
                    key_takeaways=doc_data["key_takeaways"],
                    sections=sections,
                    images=images,
                    references=refs,
                    comparison_table=doc_data["comparison_table"],
                    theme=doc_data.get("theme", "ocean_navy"),
                )
            rendered = await render_pdf_from_html(html_doc, target, title=title)
            if not rendered:
                _write_formatted_pdf(target, title, subtitle, sections, refs)
        elif ext == "docx":
            _write_formatted_docx(target, title, subtitle, sections, refs)
        else:
            _write_formatted_markdown(target, title, subtitle, sections, refs)

        if not target.exists() or target.stat().st_size == 0:
            return ToolResult(ok=False, tool=tool_name, summary=f"Verification failed: {target} was not written properly.", error="Write verification failed.")

        pages = 0
        if ext == "pdf":
            try:
                pages = len(PdfReader(str(target)).pages)
            except Exception:
                pages = 1

        return ToolResult(
            ok=True,
            tool=tool_name,
            summary=(
                f"Created and verified {ext.upper()} {doc_kind}: '{target}' "
                f"({pages} page(s), {len(images)} photo(s), {doc_data['sources_analyzed']} website(s) analyzed)."
                if ext == "pdf"
                else f"Created and verified formatted {ext.upper()} {doc_kind}: '{target}' ({target.stat().st_size} bytes)."
            ),
            data={
                "path": str(target),
                "filename": target.name,
                "format": ext,
                "bytes": target.stat().st_size,
                "pages": pages,
                "sections": len(sections),
                "images_embedded": len(images),
                "sources_analyzed": doc_data["sources_analyzed"],
                "references_count": len(refs),
            },
        )

    async def create_assignment(
        topic: str,
        filename: str = "",
        folder: str = "~/Documents",
        format: str = "pdf",
        pages: int = 6,
        custom_instructions: str = "",
        research: bool = True,
        _confirmed: bool = False,
    ) -> ToolResult:
        return await _build_formatted_doc(
            tool_name="CREATE_ASSIGNMENT",
            doc_kind="assignment",
            topic=topic,
            filename=filename,
            folder=folder,
            fmt=format,
            pages=pages,
            custom_instructions=custom_instructions,
            research=research,
            confirmed=_confirmed,
        )

    async def create_case_study(
        topic: str,
        filename: str = "",
        folder: str = "~/Documents",
        format: str = "pdf",
        pages: int = 6,
        custom_instructions: str = "",
        research: bool = True,
        _confirmed: bool = False,
    ) -> ToolResult:
        return await _build_formatted_doc(
            tool_name="CREATE_CASE_STUDY",
            doc_kind="case study",
            topic=topic,
            filename=filename,
            folder=folder,
            fmt=format,
            pages=pages,
            custom_instructions=custom_instructions,
            research=research,
            confirmed=_confirmed,
        )

    async def create_presentation(
        topic: str,
        filename: str = "",
        folder: str = "~/Documents",
        slides: int = 6,
        custom_instructions: str = "",
        research: bool = True,
        _confirmed: bool = False,
    ) -> ToolResult:
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", topic.strip())[:40].strip("_").lower() or "deck"
        raw_name = (filename or f"{slug}_presentation.pptx").strip()
        if not raw_name.lower().endswith(".pptx"):
            raw_name = f"{raw_name}.pptx"
        try:
            target = _resolve_safe_path(str(Path(folder) / raw_name))
        except ValueError as exc:
            return ToolResult(ok=False, tool="CREATE_PRESENTATION", summary=str(exc), error=str(exc))

        if target.exists() and not _confirmed:
            return ToolResult(
                ok=False,
                tool="CREATE_PRESENTATION",
                summary=f"Confirmation required before overwriting '{target.name}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing presentation '{target}'?",
            )

        slide_target = max(3, min(int(slides), 15))
        doc_data = await _generate_structured_doc(
            router=router,
            doc_kind=f"{slide_target}-slide presentation",
            topic=topic,
            research=research,
            target_count=slide_target,
            is_presentation=True,
            custom_instructions=custom_instructions,
        )
        slides_data = []
        for sec in doc_data["sections"][:slide_target]:
            bullets = list(sec.get("bullets") or [])
            if not bullets:
                body_text = " ".join(str(p) for p in (sec.get("paragraphs") or []))
                bullets = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body_text) if s.strip()][:5]
            slides_data.append(
                {
                    "heading": sec.get("heading", "Topic"),
                    "bullets": bullets,
                    "layout": sec.get("layout", ""),
                    "metrics": sec.get("metrics") or [],
                    "image_path": sec.get("image_path") or "",
                    "chart_path": sec.get("chart_path") or "",
                }
            )
        img_paths = [str(im.get("path")) for im in doc_data.get("images", []) if im.get("path")]

        out_path = await create_pptx_deck(
            output_path=target,
            title=doc_data["title"],
            subtitle=doc_data["subtitle"],
            slides_data=slides_data,
            image_paths=img_paths,
            comparison_table=doc_data.get("comparison_table"),
            key_takeaways=doc_data.get("key_takeaways"),
            theme=doc_data.get("theme", "ocean_navy"),
            theme_colors=doc_data.get("theme_colors"),
        )
        if out_path.exists() and out_path.stat().st_size == 0:
            return ToolResult(ok=False, tool="CREATE_PRESENTATION", summary="PPTX file verification failed (empty output).", error="Empty PPTX output")
        from paradox.research.visual_audit import audit_visual_document

        audit = await audit_visual_document(out_path, run_vision=False)
        actual_slides = int(audit.get("slides") or (len(slides_data) + 1))
        return ToolResult(
            ok=True,
            tool="CREATE_PRESENTATION",
            summary=f"Created and verified PPTX presentation '{out_path}' ({actual_slides} slides, {len(img_paths)} photo(s)).",
            data={
                "path": str(out_path),
                "filename": out_path.name,
                "format": "pptx",
                "slides": actual_slides,
                "images_embedded": len(img_paths),
                "visual_audit": audit,
            },
        )

    async def audit_document_tool(path: str, visual_check: bool = True) -> ToolResult:
        try:
            target = _resolve_safe_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="AUDIT_DOCUMENT", summary=str(exc), error=str(exc))
        from paradox.research.visual_audit import audit_visual_document

        res = await audit_visual_document(target, run_vision=bool(visual_check))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="AUDIT_DOCUMENT", summary=str(res.get("error")), error=str(res.get("error")))
        crit = res.get("visual_critique") or "Structural check passed."
        return ToolResult(
            ok=True,
            tool="AUDIT_DOCUMENT",
            summary=f"Audited '{target.name}': {crit[:260]}",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="AUDIT_DOCUMENT",
            category="document",
            description="Render and visually/structurally audit a generated PDF or PPTX file to catch layout or content flaws",
            parameters={"path": "path to PDF or PPTX file", "visual_check": "true/false to run Gemini Vision critique (default true)"},
            required_params=("path",),
            handler=audit_document_tool,
        )
    )

    async def create_website_tool(
        topic: str,
        filename: str = "",
        folder: str = "~/Downloads",
        custom_instructions: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", topic.strip())[:40].strip("_").lower() or "website"
        raw_name = (filename or f"{slug}.html").strip()
        if not raw_name.lower().endswith((".html", ".htm")):
            raw_name = f"{raw_name}.html"
        try:
            target = _resolve_safe_path(str(Path(folder) / raw_name))
        except ValueError as exc:
            return ToolResult(ok=False, tool="CREATE_WEBSITE", summary=str(exc), error=str(exc))

        if target.exists() and not _confirmed:
            return ToolResult(
                ok=False,
                tool="CREATE_WEBSITE",
                summary=f"Confirmation required before overwriting '{target.name}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing website '{target}'?",
            )

        from paradox.research.web_builder import build_modern_website

        res = await build_modern_website(
            router=router,
            topic=topic,
            custom_instructions=custom_instructions,
            output_path=target,
        )
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CREATE_WEBSITE", summary=str(res.get("error")), error=str(res.get("error")))
        return ToolResult(
            ok=True,
            tool="CREATE_WEBSITE",
            summary=f"Created responsive website '{target}' ({res['lines']} lines, {res['photos_embedded']} photo(s), {res['bytes']} bytes).",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="CREATE_WEBSITE",
            category="document",
            description="Design and build a complete, modern responsive HTML/CSS/JS website with Google Fonts, CSS tokens, interactive JS, and real topic photos",
            parameters={"topic": "website topic or business name", "filename": "output .html filename", "folder": "target folder (default ~/Downloads)", "custom_instructions": "optional style/theme/section requirements"},
            required_params=("topic",),
            handler=create_website_tool,
        )
    )

    async def media_analyze_tool(path: str, question: str = "") -> ToolResult:
        try:
            target = _resolve_safe_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="MEDIA_ANALYZE", summary=str(exc), error=str(exc))
        from paradox.research.visual_audit import analyze_local_media

        res = await analyze_local_media(target, question=question)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="MEDIA_ANALYZE", summary=str(res.get("error")), error=str(res.get("error")))
        body = str(res.get("analysis") or res.get("transcript") or res.get("visual_notes") or "Analyzed media.")
        return ToolResult(ok=True, tool="MEDIA_ANALYZE", summary=f"Analyzed '{target.name}': {body[:260]}", data=res)

    registry.register(
        ToolSpec(
            name="MEDIA_ANALYZE",
            category="document",
            description="Inspect and summarize a local audio (.wav, .mp3, .m4a) or video (.mp4, .webm, .mov) file",
            parameters={"path": "path to local audio or video file", "question": "optional question about the media"},
            required_params=("path",),
            handler=media_analyze_tool,
        )
    )

    registry.register(
        ToolSpec(
            name="READ_PDF",
            category="document",
            description="Read and extract text from a PDF document inside user home",
            parameters={"path": "path to PDF file", "max_pages": "max pages to read (default 12)"},
            required_params=("path",),
            handler=read_pdf,
        )
    )
    registry.register(
        ToolSpec(
            name="RENAME_FILE",
            category="file",
            description="Rename a file or folder inside user home (confirmation-gated if target exists)",
            parameters={"source": "current file path", "new_name": "new filename"},
            required_params=("source", "new_name"),
            handler=rename_file,
        )
    )
    registry.register(
        ToolSpec(
            name="CREATE_ASSIGNMENT",
            category="document",
            description="Research a topic and generate a cleanly formatted PDF, DOCX, or Markdown assignment",
            parameters={"topic": "assignment topic", "filename": "optional file name", "folder": "target folder (default ~/Documents)", "format": "'pdf', 'docx', or 'md' (default pdf)"},
            required_params=("topic",),
            handler=create_assignment,
        )
    )
    registry.register(
        ToolSpec(
            name="CREATE_CASE_STUDY",
            category="document",
            description="Research a topic and generate a cleanly formatted PDF, DOCX, or Markdown case study",
            parameters={"topic": "case study topic", "filename": "optional file name", "folder": "target folder (default ~/Documents)", "format": "'pdf', 'docx', or 'md' (default pdf)"},
            required_params=("topic",),
            handler=create_case_study,
        )
    )
    async def youtube_to_pdf(
        video: str,
        filename: str = "",
        folder: str = "~/Documents",
        max_frames: int = 5,
    ) -> ToolResult:
        """Search/resolve a YouTube video, extract transcript + keyframes, and create a Study PDF."""
        from paradox.research.youtube import extract_youtube_keyframes, fetch_youtube_transcript

        t_res = await fetch_youtube_transcript(video)
        if not t_res.get("ok"):
            return ToolResult(
                ok=False,
                tool="YOUTUBE_TO_PDF",
                summary=str(t_res.get("error") or "Could not extract YouTube transcript."),
                error=str(t_res.get("error") or "Transcript error"),
            )

        vid = str(t_res["video_id"])
        vid_title = str(t_res.get("title") or f"YouTube Study Notes ({vid})")
        transcript_text = str(t_res.get("transcript") or "")
        frames = await extract_youtube_keyframes(vid, max_frames=max(1, min(int(max_frames), 8)))

        # Attach base64 data_uri for HTML magazine PDF embedding
        import base64
        for fr in frames:
            p = Path(fr["path"])
            if p.is_file():
                fr["data_uri"] = "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode("ascii")

        prompt = (
            f"Create a structured YouTube Video Study Guide for '{vid_title}' ({t_res['url']}).\n"
            f"TRANSCRIPT:\n{transcript_text[:9000]}\n\n"
            "Return ONLY valid JSON:\n"
            '{"title": "...", "subtitle": "...", "executive_summary": "2-4 sentence summary", '
            '"key_takeaways": ["...", "..."], '
            '"sections": [{"heading": "...", "paragraphs": ["..."], "bullets": ["..."]}]}'
        )
        doc_data: dict[str, Any] | None = None
        try:
            resp = await router.generate(
                system_prompt="You are a senior study assistant. Summarize the video transcript accurately in valid JSON only.",
                messages=[ChatMessage(role="user", content=prompt)],
                temperature=0.25,
            )
            parsed = _extract_first_json_obj(resp.text)
            if parsed and isinstance(parsed.get("sections"), list) and parsed["sections"]:
                doc_data = {
                    "title": str(parsed.get("title") or vid_title),
                    "subtitle": str(parsed.get("subtitle") or f"YouTube Study Notes · {t_res['url']}"),
                    "executive_summary": str(parsed.get("executive_summary") or ""),
                    "key_takeaways": list(parsed.get("key_takeaways") or []),
                    "sections": parsed["sections"],
                    "comparison_table": None,
                    "references": [f"{vid_title} — {t_res['url']}"],
                    "images": frames,
                    "sources_analyzed": 1,
                }
        except Exception:
            doc_data = None

        if doc_data is None:
            doc_data = {
                "title": vid_title,
                "subtitle": f"YouTube Study Notes · {t_res['url']}",
                "executive_summary": transcript_text[:400],
                "key_takeaways": ["Video transcript extracted cleanly."],
                "sections": [{"heading": "Transcript Summary", "paragraphs": [transcript_text[:3000]], "bullets": []}],
                "comparison_table": None,
                "references": [f"{vid_title} — {t_res['url']}"],
                "images": frames,
                "sources_analyzed": 1,
            }

        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", (filename.strip() or f"youtube_{vid}")).strip("_")
        if not safe_name.lower().endswith(".pdf"):
            safe_name += ".pdf"
        target_dir = _resolve_safe_path(folder)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / safe_name

        html = render_magazine_html(
            doc_kind="YouTube Study Guide",
            title=doc_data["title"],
            subtitle=doc_data["subtitle"],
            executive_summary=doc_data.get("executive_summary", ""),
            key_takeaways=doc_data.get("key_takeaways", []),
            sections=doc_data.get("sections", []),
            references=doc_data.get("references", []),
            images=doc_data.get("images", []),
        )
        rendered = await render_pdf_from_html(html, target, title=doc_data["title"])
        if not rendered:
            _write_formatted_pdf(
                target,
                title=doc_data["title"],
                subtitle=doc_data["subtitle"],
                sections=doc_data["sections"],
                references=doc_data["references"],
            )
        if not target.exists() or target.stat().st_size == 0:
            return ToolResult(ok=False, tool="YOUTUBE_TO_PDF", summary="PDF creation failed.", error="Empty PDF")

        return ToolResult(
            ok=True,
            tool="YOUTUBE_TO_PDF",
            summary=f"Created YouTube Study PDF '{target}' with {len(frames)} keyframe(s).",
            data={
                "path": str(target),
                "filename": target.name,
                "format": "pdf",
                "video_id": vid,
                "frames_captured": len(frames),
            },
        )

    registry.register(
        ToolSpec(
            name="CREATE_PRESENTATION",
            category="document",
            description="Research a topic and generate a formatted 16:9 PowerPoint (.pptx) presentation deck with optional topic photos",
            parameters={"topic": "presentation topic", "filename": "optional .pptx filename", "folder": "target folder (default ~/Documents)", "slides": "approx slide count (default 6)"},
            required_params=("topic",),
            handler=create_presentation,
        )
    )
    async def generate_image_tool(prompt: str, filename: str = "", folder: str = "~/Pictures") -> ToolResult:
        """Generate a bespoke AI image via FLUX/Imagen and save it cleanly."""
        from paradox.research.visual_gen import generate_ai_image

        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", prompt.strip())[:40].strip("_").lower() or "paradox_art"
        raw_name = (filename.strip() or f"{slug}.jpg")
        if not raw_name.lower().endswith((".jpg", ".jpeg", ".png")):
            raw_name += ".jpg"
        try:
            target = _resolve_safe_path(str(Path(folder) / raw_name))
        except ValueError as exc:
            return ToolResult(ok=False, tool="GENERATE_IMAGE", summary=str(exc), error=str(exc))

        res = await generate_ai_image(prompt, output_path=target)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="GENERATE_IMAGE", summary=str(res.get("error")), error=str(res.get("error")))
        return ToolResult(
            ok=True,
            tool="GENERATE_IMAGE",
            summary=f"Generated AI image '{target}' via {res.get('provider')}.",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="YOUTUBE_TO_PDF",
            category="document",
            description="Search or open a YouTube video, extract transcript + visual keyframes, and generate a formatted Study PDF",
            parameters={"video": "YouTube URL, video ID, or search query", "filename": "optional .pdf filename", "folder": "target folder (default ~/Documents)", "max_frames": "max keyframes to capture (default 5)"},
            required_params=("video",),
            handler=youtube_to_pdf,
        )
    )
    registry.register(
        ToolSpec(
            name="GENERATE_IMAGE",
            category="document",
            description="Generate a custom AI illustration or artwork from a text prompt (FLUX / Imagen)",
            parameters={"prompt": "detailed visual description", "filename": "optional image filename", "folder": "target folder (default ~/Pictures)"},
            required_params=("prompt",),
            handler=generate_image_tool,
        )
    )
