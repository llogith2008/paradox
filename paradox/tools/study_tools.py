"""Study, Pomodoro timer, lecture notes, flashcards, YouTube chapters, and OCR translate tools."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from paradox.ai.base import ChatMessage
from paradox.config import DATA_DIR
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_POMODORO_PATH = DATA_DIR / "pomodoro_state.json"


def register_study_tools(registry: ToolRegistry, *, router: Any = None, screen_mgr: Any = None) -> None:
    """Register POMODORO_TIMER, LECTURE_NOTES, QUIZ_FLASHCARDS, YOUTUBE_CHAPTERS, and OCR_TRANSLATE."""

    # #6 Smart Pomodoro & Study Timer
    async def pomodoro_timer(action: str = "status", focus_minutes: int = 25, break_minutes: int = 5, label: str = "Study") -> ToolResult:
        act = (action or "status").strip().lower()
        if act in {"start", "on"}:
            state = {
                "running": True,
                "phase": "focus",
                "focus_minutes": max(5, min(int(focus_minutes), 120)),
                "break_minutes": max(1, min(int(break_minutes), 30)),
                "label": label.strip() or "Study",
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            _POMODORO_PATH.parent.mkdir(parents=True, exist_ok=True)
            _POMODORO_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="POMODORO_TIMER", summary=f"Pomodoro '{state['label']}' started ({state['focus_minutes']}m focus / {state['break_minutes']}m break).", data=state)
        if act in {"stop", "pause", "off", "reset"}:
            state = {"running": False, "phase": "idle", "stopped_at": datetime.now(timezone.utc).isoformat()}
            _POMODORO_PATH.parent.mkdir(parents=True, exist_ok=True)
            _POMODORO_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="POMODORO_TIMER", summary="Pomodoro timer stopped.", data=state)
        cur = json.loads(_POMODORO_PATH.read_text(encoding="utf-8")) if _POMODORO_PATH.is_file() else {"running": False, "phase": "idle"}
        return ToolResult(ok=True, tool="POMODORO_TIMER", summary=f"Pomodoro is {'running' if cur.get('running') else 'idle'}.", data=cur)

    # #7 Live Lecture / Meeting Note-Taker
    async def lecture_notes(source_text_or_path: str, title: str = "Lecture_Notes", save_markdown: bool = True) -> ToolResult:
        if router is None:
            return ToolResult(ok=False, tool="LECTURE_NOTES", summary="AI router unavailable.", error="No router.")
        raw = (source_text_or_path or "").strip()
        if not raw:
            return ToolResult(ok=False, tool="LECTURE_NOTES", summary="Provide transcript text or an audio/text file path.", error="Empty input.")

        p = Path(raw).expanduser()
        transcript = raw
        if p.is_file():
            ext = p.suffix.lower()
            if ext in {".wav", ".mp3", ".m4a", ".ogg", ".flac"}:
                from paradox.research.visual_audit import analyze_local_media
                media = await analyze_local_media(p, "Transcribe this lecture/meeting cleanly.")
                if not media.get("ok"):
                    return ToolResult(ok=False, tool="LECTURE_NOTES", summary=str(media.get("error")), error=str(media.get("error")))
                transcript = str(media.get("transcript") or media.get("analysis") or "")
            else:
                transcript = p.read_text(encoding="utf-8", errors="replace")[:14000]

        prompt = (
            f"Turn this lecture/meeting transcript into clean structured notes titled '{title}':\n"
            "1. Executive Summary\n2. Key Concepts & Formulas\n3. Action Items / Deadlines\n4. Quick Revision Questions\n\n"
            f"TRANSCRIPT:\n{transcript[:10000]}"
        )
        resp = await router.generate(
            system_prompt="You are an expert academic & meeting note-taker. Format cleanly in Markdown.",
            messages=[ChatMessage(role="user", content=prompt)],
            temperature=0.3,
        )
        out_path = ""
        if save_markdown:
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", title.strip())[:50].strip("_") or "lecture_notes"
            dest = Path.home() / "Downloads" / f"{slug}.md"
            dest.write_text(resp.text, encoding="utf-8")
            out_path = str(dest)
        return ToolResult(
            ok=True,
            tool="LECTURE_NOTES",
            summary=f"Generated structured notes" + (f" at {out_path}." if out_path else "."),
            data={"path": out_path, "notes": resp.text},
        )

    # #8 Flashcards & Quiz Generator
    async def quiz_flashcards(topic_or_text: str, count: int = 6, mode: str = "flashcards") -> ToolResult:
        if router is None:
            return ToolResult(ok=False, tool="QUIZ_FLASHCARDS", summary="AI router unavailable.", error="No router.")
        n = max(3, min(int(count), 15))
        prompt = (
            f"Create {n} {mode} items for: {topic_or_text[:5000]}\n"
            "Return ONLY valid JSON array of objects with keys: 'question', 'answer', 'hint'."
        )
        resp = await router.generate(
            system_prompt="Return ONLY a JSON array of study cards.",
            messages=[ChatMessage(role="user", content=prompt)],
            temperature=0.3,
        )
        raw = resp.text.strip()
        m = re.search(r"\[[\s\S]*\]", raw)
        cards: list[dict[str, Any]] = []
        if m:
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, list):
                    cards = [c for c in parsed if isinstance(c, dict) and "question" in c and "answer" in c]
            except json.JSONDecodeError:
                pass
        if not cards:
            return ToolResult(ok=True, tool="QUIZ_FLASHCARDS", summary=resp.text[:800], data={"cards": []})
        return ToolResult(
            ok=True,
            tool="QUIZ_FLASHCARDS",
            summary=f"Generated {len(cards)} interactive {mode} card(s).",
            data={"cards": cards, "mode": mode},
        )

    # #17 YouTube Timestamped Chapters & Clip Notes
    async def youtube_chapters(url_or_id: str, topic_query: str = "") -> ToolResult:
        from paradox.research.youtube import fetch_youtube_transcript
        res = await fetch_youtube_transcript(url_or_id, max_chars=12000)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="YOUTUBE_CHAPTERS", summary=str(res.get("error")), error=str(res.get("error")))
        vid = res.get("video_id") or ""
        text = str(res.get("transcript") or "")
        segs = res.get("segments") or []
        hits: list[dict[str, Any]] = []
        q = (topic_query or "").strip().lower()
        for seg in segs:
            stxt = str(seg.get("text") or "")
            sec = int(float(seg.get("start") or 0))
            if not q or q in stxt.lower():
                mm, ss = divmod(sec, 60)
                hits.append({"time": f"{mm:02d}:{ss:02d}", "seconds": sec, "url": f"https://youtu.be/{vid}?t={sec}", "text": stxt[:120]})
                if len(hits) >= 12:
                    break
        return ToolResult(
            ok=True,
            tool="YOUTUBE_CHAPTERS",
            summary=f"Found {len(hits)} timestamped moment(s) in video {vid}.",
            data={"video_id": vid, "chapters": hits, "excerpt": text[:800]},
        )

    # #18 OCR & Translate Selection
    async def ocr_translate(target_language: str = "Tamil", image_path: str = "") -> ToolResult:
        if router is None:
            return ToolResult(ok=False, tool="OCR_TRANSLATE", summary="AI router unavailable.", error="No router.")
        from paradox.vision.screen import extract_ocr_text
        if image_path.strip():
            fp = Path(image_path).expanduser().resolve()
            if not fp.is_file():
                return ToolResult(ok=False, tool="OCR_TRANSLATE", summary=f"Image not found: {fp}", error="Not found.")
            png_bytes = fp.read_bytes()
        elif screen_mgr is not None:
            shot = await asyncio.to_thread(screen_mgr.capture_screen)
            if not shot.ok:
                return ToolResult(ok=False, tool="OCR_TRANSLATE", summary=shot.error or "Screen capture failed.", error=shot.error)
            png_bytes = shot.png_bytes
        else:
            return ToolResult(ok=False, tool="OCR_TRANSLATE", summary="No image_path or screen manager available.", error="Missing source.")

        ocr_txt = await asyncio.to_thread(extract_ocr_text, png_bytes, 3000)
        if not ocr_txt.strip():
            return ToolResult(ok=False, tool="OCR_TRANSLATE", summary="No readable text detected.", error="Empty OCR.")
        resp = await router.generate(
            system_prompt=f"Translate the extracted text accurately into {target_language}. Preserve structure cleanly.",
            messages=[ChatMessage(role="user", content=ocr_txt)],
            temperature=0.2,
        )
        return ToolResult(
            ok=True,
            tool="OCR_TRANSLATE",
            summary=f"Translated {len(ocr_txt)} chars to {target_language}: {resp.text[:240]}",
            data={"original": ocr_txt, "translation": resp.text, "target_language": target_language},
        )

    registry.register(ToolSpec(name="POMODORO_TIMER", category="reminder", description="Start, stop, or check a Pomodoro focus/study timer", parameters={"action": "'start', 'stop', or 'status'", "focus_minutes": "focus duration (default 25)", "break_minutes": "break duration (default 5)", "label": "session label"}, handler=pomodoro_timer))
    registry.register(ToolSpec(name="LECTURE_NOTES", category="document", description="Turn a lecture/meeting audio file or transcript into structured Markdown notes + action items", parameters={"source_text_or_path": "transcript text or audio/text file path", "title": "note title", "save_markdown": "true/false"}, required_params=("source_text_or_path",), handler=lecture_notes))
    registry.register(ToolSpec(name="QUIZ_FLASHCARDS", category="document", description="Generate interactive study flashcards or practice quiz questions from a topic or text", parameters={"topic_or_text": "topic or study text", "count": "number of cards (default 6)", "mode": "'flashcards' or 'quiz'"}, required_params=("topic_or_text",), handler=quiz_flashcards))
    registry.register(ToolSpec(name="YOUTUBE_CHAPTERS", category="web", description="Find timestamped moments/chapters in a YouTube video with clickable ?t= links", parameters={"url_or_id": "YouTube URL or video ID", "topic_query": "optional keyword to jump to"}, required_params=("url_or_id",), handler=youtube_chapters))
    registry.register(ToolSpec(name="OCR_TRANSLATE", category="vision", description="Extract text from screen or an image and translate it to the requested language", parameters={"target_language": "e.g. Tamil, English, Hindi", "image_path": "optional image path (defaults to current screen)"}, handler=ocr_translate))
