"""Desktop Circle-to-Search: region crop + OCR, Vision Ask/Solve, Translate, Web Search, and Circle-to-3D."""

from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from PIL import Image

from paradox.config import BLENDER_DIR, SCREENSHOTS_DIR
from paradox.vision.screen import extract_ocr_text


def crop_region_from_png(
    png_bytes: bytes,
    x: int,
    y: int,
    width: int,
    height: int,
    *,
    output_dir: Path = SCREENSHOTS_DIR,
    save_to_disk: bool = True,
) -> dict[str, Any]:
    """Crop a safe clamped region from desktop PNG bytes (in RAM by default when save_to_disk=False)."""
    if not png_bytes:
        return {"ok": False, "error": "Empty screenshot bytes."}
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    except Exception as exc:
        return {"ok": False, "error": f"Invalid screenshot image: {exc}"}

    iw, ih = img.size
    x0 = max(0, min(iw - 2, int(x)))
    y0 = max(0, min(ih - 2, int(y)))
    x1 = max(x0 + 2, min(iw, x0 + max(8, int(width))))
    y1 = max(y0 + 2, min(ih, y0 + max(8, int(height))))

    cropped = img.crop((x0, y0, x1, y1))
    buf = io.BytesIO()
    cropped.save(buf, format="PNG")
    crop_bytes = buf.getvalue()

    if not save_to_disk:
        return {
            "ok": True,
            "path": None,
            "filename": "",
            "artifact_url": "",
            "png_bytes": crop_bytes,
            "width": cropped.width,
            "height": cropped.height,
            "box": [x0, y0, x1 - x0, y1 - y0],
        }

    output_dir.mkdir(parents=True, exist_ok=True)
    fname = f"circle_{time.strftime('%Y%m%d_%H%M%S')}_{int((time.time() % 1) * 1000):03d}.png"
    out_path = output_dir / fname
    out_path.write_bytes(crop_bytes)

    return {
        "ok": True,
        "path": str(out_path),
        "filename": fname,
        "artifact_url": f"/api/vision/artifact/screenshots/{fname}",
        "png_bytes": crop_bytes,
        "width": cropped.width,
        "height": cropped.height,
        "box": [x0, y0, x1 - x0, y1 - y0],
    }


async def run_circle_action(
    action: str,
    *,
    crop_bytes: bytes,
    router: Any,
    web_state: Any = None,
    prompt: str = "",
    blender_dir: Path = BLENDER_DIR,
) -> dict[str, Any]:
    """Execute a Circle-to-Search action ('ocr', 'ask', 'translate', 'search', or '3d') on a cropped image."""
    act = (action or "ask").strip().lower()
    ocr_text = await asyncio.to_thread(extract_ocr_text, crop_bytes, 3500)

    if act in {"ocr", "copy"}:
        if not ocr_text:
            resp = await router.analyze_image(
                prompt="Transcribe ONLY the exact visible text in this cropped image.",
                image_bytes=crop_bytes,
                mime_type="image/png",
            )
            ocr_text = resp.text.strip()
        copied = False
        if ocr_text:
            from paradox.tools.clipboard_tools import write_clipboard_sync

            cb = await asyncio.to_thread(write_clipboard_sync, ocr_text)
            copied = bool(cb.get("ok"))
        return {
            "ok": bool(ocr_text),
            "action": "ocr",
            "ocr_text": ocr_text,
            "copied": copied,
            "summary": (
                f"Extracted & copied {len(ocr_text)} char(s): {ocr_text[:220]}"
                if ocr_text
                else "No readable text found in the circled area."
            ),
        }

    if act == "translate":
        hint = f"\nOCR hint:\n{ocr_text}" if ocr_text else ""
        tr_prompt = (
            prompt.strip()
            or "Read the text in this cropped image. If it is English, translate it to clear natural Tamil (and Tanglish). "
            "If it is Tamil or another language, translate it to clear natural English."
        ) + hint
        resp = await router.analyze_image(prompt=tr_prompt, image_bytes=crop_bytes, mime_type="image/png")
        return {
            "ok": True,
            "action": "translate",
            "ocr_text": ocr_text,
            "answer": resp.text.strip(),
            "summary": resp.text.strip(),
        }

    if act in {"search", "web"}:
        query = ocr_text.replace("\n", " ").strip()[:120]
        if not query:
            resp = await router.analyze_image(
                prompt="Identify the object, topic, or question in this cropped image as a concise 3-7 word web search query ONLY.",
                image_bytes=crop_bytes,
                mime_type="image/png",
            )
            query = resp.text.strip().strip('"').strip("'")[:120]
        if not query:
            return {"ok": False, "action": "search", "error": "Could not extract a search query from the circled region."}

        from paradox.tools.web_tools import _open_in_browser, search_duckduckgo

        results = await search_duckduckgo(query, max_results=5)
        if web_state is not None and results:
            web_state.last_query = query
            web_state.last_results = results
        google_url = f"https://www.google.com/search?q={quote_plus(query)}"
        opened, open_msg = _open_in_browser(google_url)
        top_titles = "; ".join(r.get("title", "") for r in results[:3])
        return {
            "ok": True,
            "action": "search",
            "query": query,
            "google_url": google_url,
            "browser_opened": opened,
            "results": results,
            "summary": f"Searched '{query}' ({open_msg}). Top matches: {top_titles or google_url}",
        }

    if act in {"3d", "blender"}:
        desc_resp = await router.analyze_image(
            prompt="Describe the main object or sketch in this image concisely (shape, parts, proportions) for 3D modeling in Blender.",
            image_bytes=crop_bytes,
            mime_type="image/png",
        )
        obj_prompt = desc_resp.text.strip() or "simple 3D object"
        from paradox.blender import create_blender_model

        b_res = await create_blender_model(
            obj_prompt,
            router=router,
            open_in_blender=True,
            visual_check=True,
            output_dir=blender_dir,
        )
        return {
            "ok": bool(b_res.get("ok")),
            "action": "3d",
            "prompt": obj_prompt,
            "blender": b_res,
            "summary": b_res.get("summary") or f"Generated 3D model for '{obj_prompt}'.",
        }

    # Default: "ask" / "solve"
    q = prompt.strip() or "Explain, answer, or solve what is inside this circled screen region concisely and clearly."
    if ocr_text:
        q = f"{q}\n\nOCR extract:\n{ocr_text[:1500]}"
    resp = await router.analyze_image(prompt=q, image_bytes=crop_bytes, mime_type="image/png")
    return {
        "ok": True,
        "action": "ask",
        "ocr_text": ocr_text,
        "answer": resp.text.strip(),
        "summary": resp.text.strip(),
    }
