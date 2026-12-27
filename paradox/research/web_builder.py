"""Multi-stage modern responsive Website Builder with real topic photography."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from typing import Any

from paradox.ai.base import ChatMessage
from paradox.ai.router import ModelRouter
from paradox.config import RESEARCH_IMAGES_DIR
from paradox.research.images import _sync_download_and_validate, search_wikimedia_images
from paradox.system.telemetry import is_online

_HTML_FENCE_RE = re.compile(r"```(?:html)?\s*(<!DOCTYPE html[\s\S]*?</html>)\s*```", re.IGNORECASE)


async def _fetch_web_photos(topic: str, count: int = 3) -> list[dict[str, str]]:
    """Fetch up to `count` distinct, validated photos as base64 data URIs."""
    if not is_online():
        return []
    photos: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    try:
        cands = await search_wikimedia_images(topic, limit=max(6, count * 2))
        for cand in cands:
            u = str(cand.get("url") or "")
            if u in seen_urls:
                continue
            saved = await asyncio.to_thread(_sync_download_and_validate, cand, RESEARCH_IMAGES_DIR)
            if saved is None:
                continue
            p = Path(str(saved.get("path") or ""))
            if not p.is_file():
                continue
            ext = p.suffix.lower().lstrip(".") or "jpg"
            mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            photos.append({
                "caption": str(saved.get("caption") or topic)[:120],
                "data_uri": f"data:{mime};base64,{b64}",
                "path": str(p),
            })
            seen_urls.add(u)
            if len(photos) >= count:
                break
    except Exception:
        pass
    return photos


def _extract_html(raw: str) -> str:
    txt = (raw or "").strip()
    m = _HTML_FENCE_RE.search(txt)
    if m:
        return m.group(1).strip()
    idx = txt.lower().find("<!doctype html")
    if idx >= 0:
        end = txt.lower().rfind("</html>")
        if end > idx:
            return txt[idx : end + 7].strip()
        return txt[idx:].strip()
    return txt


def _strip_code_fences(raw: str) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"^```(?:html|css|js|javascript)?\s*\n?", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\n?```\s*$", "", txt)
    return txt


async def _call_router_patient(
    router: ModelRouter,
    *,
    system_prompt: str,
    prompt: str,
    temperature: float,
) -> Any:
    """Invoke router.generate with reasoning_mode + patience_mode, degrading gracefully for test mocks."""
    msgs = [ChatMessage(role="user", content=prompt)]
    try:
        return await router.generate(
            system_prompt=system_prompt,
            messages=msgs,
            temperature=temperature,
            reasoning_mode=True,
            patience_mode=True,
        )
    except TypeError:
        try:
            return await router.generate(
                system_prompt=system_prompt,
                messages=msgs,
                temperature=temperature,
                reasoning_mode=True,
            )
        except TypeError:
            return await router.generate(
                system_prompt=system_prompt,
                messages=msgs,
                temperature=temperature,
            )


async def generate_complete_html(
    *,
    router: ModelRouter,
    system_prompt: str,
    prompt: str,
    temperature: float = 0.35,
    max_continuations: int = 3,
) -> str:
    """Generate a full <!DOCTYPE html>...</html> document, continuing across token/rate limits until complete."""
    resp = await _call_router_patient(
        router,
        system_prompt=system_prompt,
        prompt=prompt,
        temperature=temperature,
    )
    html_out = _extract_html(getattr(resp, "text", ""))
    if not html_out:
        return ""

    for _ in range(max_continuations):
        if "</html>" in html_out.lower():
            break
        if "<html" not in html_out.lower() and "<!doctype" not in html_out.lower():
            break
        tail = html_out[-2400:]
        cont_prompt = (
            "Your previous HTML output was cut off before </html>. "
            "Continue outputting the EXACT remaining HTML/CSS/JS starting immediately after the tail below "
            "(do NOT repeat anything already written, do NOT restart from <!DOCTYPE html>, stop after </html>):\n\n"
            f"--- TAIL ---\n{tail}\n--- CONTINUE IMMEDIATELY ---"
        )
        cont_resp = await _call_router_patient(
            router,
            system_prompt=system_prompt,
            prompt=cont_prompt,
            temperature=max(0.15, temperature - 0.1),
        )
        chunk = _strip_code_fences(getattr(cont_resp, "text", ""))
        if not chunk or chunk.lstrip().lower().startswith("<!doctype"):
            break
        html_out = html_out + chunk
        end_idx = html_out.lower().rfind("</html>")
        if end_idx >= 0:
            html_out = html_out[: end_idx + 7].strip()
            break

    return html_out


async def build_modern_website(
    *,
    router: ModelRouter,
    topic: str,
    custom_instructions: str = "",
    output_path: Path,
) -> dict[str, Any]:
    """Plan, fetch real photography, and generate a complete responsive HTML/CSS/JS website."""
    photos = await _fetch_web_photos(topic, count=3)
    photo_tokens = [
        f"PHOTO_{i + 1}: {ph['caption']}"
        for i, ph in enumerate(photos)
    ]
    photo_guide = (
        "EMBED THESE REAL PHOTO PLACEHOLDERS IN <img src=\"...\"> TAGS:\n"
        + "\n".join(f"- Use exact src=\"{{{{PHOTO_{i + 1}}}}}\" for: {ph['caption']}" for i, ph in enumerate(photos))
        if photos
        else "Use clean CSS gradients and inline SVG illustrations for visuals."
    )
    custom_note = f"\nCUSTOM REQUIREMENTS: {custom_instructions.strip()}" if custom_instructions.strip() else ""

    prompt = (
        f"Design and build a distinctive, agency-grade single-file responsive website (HTML5 + CSS3 + vanilla JS) for: '{topic}'.{custom_note}\n\n"
        "PHASE 1 — ART DIRECTION & DESIGN SPEC (apply Taste Skill 2.6 + spec-first design):\n"
        "- Pick the best layout archetype (editorial, product, portfolio, software, or dashboard) — never a generic AI template.\n"
        "- 3-Second Hero Clarity: name the subject clearly, keep one dominant visual/typographic idea, and write at most 1 short, plain-language paragraph.\n"
        "- Copywriting: use concrete 2–4 word CTA/button labels (e.g. 'Book a table', 'Explore menu', 'Start free trial') — cut vague filler slogans.\n"
        "- Typography & Tokens: import a crisp Google Font pair in <head> and define CSS :root tokens (--bg, --surface, --text, --muted, --accent, --radius, --shadow) with high WCAG contrast.\n\n"
        "PHASE 2 — STRUCTURE, MOTION & RESPONSIVE BUILD:\n"
        "1. Sticky glassmorphic navbar with brand name outside the menu, navigation links, mobile menu toggle, and primary CTA.\n"
        "2. Hero section + Highlights/Stats strip + Interactive 6-card Showcase/Features grid with JS category filter tabs.\n"
        "3. About/Story + Testimonials/Gallery + Interactive Contact/Booking form with JS validation + clean multi-column Footer.\n"
        "4. Smooth subtle IntersectionObserver scroll-reveal transitions (respecting prefers-reduced-motion) and hover states.\n"
        "5. Mobile recomposition (@media max-width: 768px) with zero horizontal overflow and zero empty placeholder slots.\n"
        f"6. {photo_guide}\n\n"
        "Return ONLY the complete <!DOCTYPE html>...</html> document (no explanation)."
    )

    html_out = await generate_complete_html(
        router=router,
        system_prompt="You are a senior frontend UI/UX architect. Output a complete, production-quality <!DOCTYPE html> document only.",
        prompt=prompt,
        temperature=0.35,
    )
    if "<html" not in html_out.lower() or len(html_out) < 500:
        return {"ok": False, "error": "Website generation returned incomplete HTML."}

    # Self-check & polish pass if critical responsive/HTML/anchor pieces are missing
    ids = set(re.findall(r'\bid=["\']([^"\']+)["\']', html_out))
    hrefs = set(re.findall(r'href=["\']#([^"\']+)["\']', html_out))
    missing_anchors = sorted(h for h in hrefs if h and h not in ids)
    unclosed_main = len(re.findall(r"<main\b", html_out, re.I)) != len(re.findall(r"</main>", html_out, re.I))
    needs_polish = (
        "@media" not in html_out
        or "<script" not in html_out.lower()
        or "</html>" not in html_out.lower()
        or not html_out.lstrip().lower().startswith("<!doctype html")
        or bool(missing_anchors)
        or unclosed_main
    )
    if needs_polish:
        defect_notes = []
        if missing_anchors:
            defect_notes.append(f"Add missing section/element id attributes for anchor links: {', '.join('#' + a for a in missing_anchors)} (or remove dead #links).")
        if unclosed_main:
            defect_notes.append("Ensure <main> is properly closed with </main> before <footer>.")
        polish_prompt = (
            f"Audit and upgrade this HTML5 website for '{topic}'. Fix any missing <!DOCTYPE html>, "
            "add mobile @media (max-width: 768px) responsiveness, ensure interactive JS filters/forms work, "
            + (" ".join(defect_notes) + " " if defect_notes else "")
            + "and preserve any {{PHOTO_...}} placeholders. Return ONLY the complete upgraded <!DOCTYPE html>...</html>.\n\n"
            + html_out[:40000]
        )
        try:
            polished = await generate_complete_html(
                router=router,
                system_prompt="You are a senior frontend UI/UX reviewer. Return a complete, polished <!DOCTYPE html> document only.",
                prompt=polish_prompt,
                temperature=0.25,
                max_continuations=3,
            )
            if "<html" in polished.lower() and "</html>" in polished.lower() and len(polished) >= len(html_out) * 0.8:
                html_out = polished
        except Exception:
            pass

    # Deterministic final safety net for </main> before <footer if still unclosed
    if len(re.findall(r"<main\b", html_out, re.I)) > len(re.findall(r"</main>", html_out, re.I)):
        html_out = re.sub(r"(<footer\b)", r"</main>\n\1", html_out, count=1, flags=re.I)

    for i, ph in enumerate(photos):
        html_out = html_out.replace(f"{{{{PHOTO_{i + 1}}}}}", ph["data_uri"])

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_out, encoding="utf-8")

    return {
        "ok": True,
        "path": str(output_path),
        "bytes": output_path.stat().st_size,
        "photos_embedded": len(photos),
        "lines": len(html_out.splitlines()),
    }
