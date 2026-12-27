"""Automatic visual & structural self-check for generated PPTX and PDF files."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont


def _render_pptx_previews_sync(pptx_path: Path, max_slides: int = 4) -> tuple[dict[str, Any], list[bytes]]:
    from pptx import Presentation

    prs = Presentation(str(pptx_path))
    w_in = prs.slide_width / 914400.0
    h_in = prs.slide_height / 914400.0
    scale = 72
    cw, ch = int(w_in * scale), int(h_in * scale)

    unique_imgs: set[str] = set()
    thin_slides: list[int] = []
    tables = 0
    previews: list[bytes] = []

    for idx, sl in enumerate(prs.slides, 1):
        bg_col = (248, 250, 252)
        img = Image.new("RGB", (cw, ch), bg_col)
        draw = ImageDraw.Draw(img)
        text_items = 0
        has_tbl = False
        for sh in sl.shapes:
            x = int((sh.left / 914400.0) * scale)
            y = int((sh.top / 914400.0) * scale)
            w = int((sh.width / 914400.0) * scale)
            h = int((sh.height / 914400.0) * scale)
            if sh.shape_type == 13:
                unique_imgs.add(hashlib.sha256(sh.image.blob).hexdigest()[:10])
                try:
                    im = Image.open(io.BytesIO(sh.image.blob)).convert("RGB").resize((max(1, w), max(1, h)))
                    img.paste(im, (x, y))
                except Exception:
                    pass
            elif sh.has_table:
                has_tbl = True
                tables += 1
                draw.rectangle([x, y, x + w, y + h], fill=(241, 245, 249), outline=(148, 163, 184))
            elif sh.has_text_frame:
                ty = y + 4
                for p in sh.text_frame.paragraphs:
                    txt = p.text.strip()
                    if not txt:
                        continue
                    text_items += 1
                    for line in textwrap.wrap(txt, width=42)[:2]:
                        draw.text((x + 6, ty), line, fill=(15, 23, 42))
                        ty += 12
        if idx > 1 and not has_tbl and text_items < 4:
            thin_slides.append(idx)
        if len(previews) < max_slides:
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            previews.append(buf.getvalue())

    stats = {
        "format": "pptx",
        "slides": len(prs.slides),
        "unique_images": len(unique_imgs),
        "tables": tables,
        "thin_slides": thin_slides,
    }
    return stats, previews


def _render_pdf_previews_sync(pdf_path: Path, max_pages: int = 2) -> tuple[dict[str, Any], list[bytes]]:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    img_count = sum(len(p.images) for p in reader.pages)
    previews: list[bytes] = []
    try:
        with tempfile.TemporaryDirectory() as td:
            out_prefix = str(Path(td) / "page")
            subprocess.run(
                ["pdftoppm", "-png", "-r", "100", "-f", "1", "-l", str(max_pages), str(pdf_path), out_prefix],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            for png in sorted(Path(td).glob("page-*.png"))[:max_slides_or_pages(max_pages)]:
                previews.append(png.read_bytes())
    except Exception:
        pass
    stats = {
        "format": "pdf",
        "pages": len(reader.pages),
        "embedded_images": img_count,
    }
    return stats, previews


def max_slides_or_pages(n: int) -> int:
    return max(1, min(int(n), 4))


def _gemini_visual_critique_sync(previews: list[bytes], doc_type: str) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not previews:
        return ""
    model = os.environ.get("PARADOX_GEMINI_VISION_MODEL", "gemini-3.1-flash-lite").strip() or "gemini-3.1-flash-lite"
    parts: list[dict[str, Any]] = [
        {"inline_data": {"mime_type": "image/png", "data": base64.b64encode(b).decode("ascii")}}
        for b in previews[:2]
    ]
    parts.append({
        "text": (
            f"Inspect these rendered {doc_type} preview pages. Check for overlapping text, clipped text, "
            "blank regions, or bad contrast. Reply in 2 concise sentences: either 'PASS' with a brief note or list the exact visual issues."
        )
    })
    try:
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
            json={"contents": [{"parts": parts}]},
            timeout=25.0,
        )
        if resp.status_code == 200:
            cands = resp.json().get("candidates") or []
            if cands:
                txt_parts = (cands[0].get("content") or {}).get("parts") or []
                return " ".join(str(p.get("text") or "") for p in txt_parts if isinstance(p, dict)).strip()
    except Exception:
        pass
    return ""


async def audit_visual_document(path: Path, *, run_vision: bool = True) -> dict[str, Any]:
    """Run structural + optional Gemini Vision audit on a generated PPTX or PDF."""
    if not path.is_file():
        return {"ok": False, "error": f"File not found: {path}"}
    ext = path.suffix.lower()
    if ext == ".pptx":
        stats, previews = await asyncio.to_thread(_render_pptx_previews_sync, path)
    elif ext == ".pdf":
        stats, previews = await asyncio.to_thread(_render_pdf_previews_sync, path)
    else:
        return {"ok": False, "error": f"Unsupported visual audit format: {ext}"}

    critique = ""
    if run_vision and previews:
        critique = await asyncio.to_thread(_gemini_visual_critique_sync, previews, ext.lstrip("."))

    return {"ok": True, "path": str(path), **stats, "visual_critique": critique}


def _analyze_audio_sync(path: Path, question: str = "") -> dict[str, Any]:
    from paradox.research.youtube import _groq_whisper_transcribe_sync

    w_res = _groq_whisper_transcribe_sync(path)
    if not w_res.get("ok"):
        return {"ok": False, "error": w_res.get("error") or "Audio transcription failed."}
    transcript = str(w_res.get("text") or "").strip()
    return {
        "ok": True,
        "format": path.suffix.lstrip("."),
        "source": "groq_whisper",
        "transcript": transcript[:18000],
        "question": question,
    }


def _analyze_video_sync(path: Path, question: str = "") -> dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    size_bytes = path.stat().st_size
    if api_key and size_bytes <= 18 * 1024 * 1024:
        ext = path.suffix.lower().lstrip(".")
        mime = {"mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "mkv": "video/x-matroska"}.get(ext, "video/mp4")
        model = os.environ.get("PARADOX_GEMINI_VIDEO_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        prompt = (question or "").strip() or "Watch and listen to this video carefully and summarize its visual and spoken content."
        try:
            resp = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
                json={
                    "contents": [{
                        "parts": [
                            {"inline_data": {"mime_type": mime, "data": base64.b64encode(path.read_bytes()).decode("ascii")}},
                            {"text": prompt},
                        ]
                    }]
                },
                timeout=60.0,
            )
            if resp.status_code == 200:
                cands = resp.json().get("candidates") or []
                if cands:
                    parts = (cands[0].get("content") or {}).get("parts") or []
                    txt = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")).strip()
                    if txt:
                        return {"ok": True, "format": ext, "source": f"gemini_video:{model}", "analysis": txt[:18000]}
        except Exception:
            pass

    # Fallback: extract audio + 2 keyframes with ffmpeg
    audio_txt = ""
    frames: list[bytes] = []
    with tempfile.TemporaryDirectory() as td:
        wav_out = Path(td) / "audio.mp3"
        subprocess.run(["ffmpeg", "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(wav_out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if wav_out.is_file() and wav_out.stat().st_size > 0:
            a_res = _analyze_audio_sync(wav_out, question)
            if a_res.get("ok"):
                audio_txt = str(a_res.get("transcript") or "")
        for idx, ts in enumerate(("00:00:01", "00:00:05"), 1):
            fp = Path(td) / f"f{idx}.png"
            subprocess.run(["ffmpeg", "-y", "-ss", ts, "-i", str(path), "-vframes", "1", str(fp)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            if fp.is_file() and fp.stat().st_size > 0:
                frames.append(fp.read_bytes())

    vis_txt = _gemini_visual_critique_sync(frames, "video keyframes") if frames else ""
    if audio_txt or vis_txt:
        return {"ok": True, "format": path.suffix.lstrip("."), "source": "ffmpeg_hybrid", "transcript": audio_txt, "visual_notes": vis_txt}
    return {"ok": False, "error": "Could not analyze video (check GEMINI_API_KEY / GROQ_API_KEY / ffmpeg)."}


def _analyze_image_sync(path: Path, question: str = "") -> dict[str, Any]:
    raw_bytes = path.read_bytes()
    ext = path.suffix.lower().lstrip(".")
    mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext or 'png'}"
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    prompt = question.strip() or "Analyze this image clearly and describe everything important in it."
    if gemini_key:
        for model in ("gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash"):
            try:
                resp = httpx.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}",
                    json={
                        "contents": [{
                            "parts": [
                                {"inline_data": {"mime_type": mime, "data": base64.b64encode(raw_bytes).decode("ascii")}},
                                {"text": prompt},
                            ]
                        }]
                    },
                    timeout=30.0,
                )
                if resp.status_code == 200:
                    cands = resp.json().get("candidates") or []
                    if cands:
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        txt = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")).strip()
                        if txt:
                            return {"ok": True, "format": ext, "source": f"gemini_vision:{model}", "analysis": txt[:18000]}
            except Exception:
                continue
    try:
        from paradox.vision.screen import extract_ocr_text
        ocr = extract_ocr_text(raw_bytes, 4000)
        if ocr.strip():
            return {"ok": True, "format": ext, "source": "ocr_fallback", "analysis": ocr}
    except Exception:
        pass
    return {"ok": False, "error": "Could not analyze image (vision API unavailable and no OCR text found)."}


async def analyze_local_media(path: Path, question: str = "") -> dict[str, Any]:
    """Inspect a local image, audio, or video file using Whisper + Gemini multimodal."""
    if not path.is_file():
        return {"ok": False, "error": f"Media file not found: {path}"}
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}:
        return await asyncio.to_thread(_analyze_image_sync, path, question)
    if ext in {".wav", ".mp3", ".m4a", ".ogg", ".flac"}:
        return await asyncio.to_thread(_analyze_audio_sync, path, question)
    if ext in {".mp4", ".mkv", ".webm", ".mov", ".avi"}:
        return await asyncio.to_thread(_analyze_video_sync, path, question)
    return {"ok": False, "error": f"Unsupported media format: {ext}"}
