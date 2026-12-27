"""PARADOX Domain Craft Knowledge & Multi-Stage Document/Presentation Engine.

Gives PARADOX explicit design playbooks, per-slide image queries, layout diversity,
and exact page/slide count enforcement instead of single-shot 4-section dumps.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from pathlib import Path
from typing import Any

from paradox.ai.base import ChatMessage
from paradox.ai.router import ModelRouter
from paradox.config import RESEARCH_IMAGES_DIR
from paradox.research.browser import deep_research_topic
from paradox.research.images import (
    _sync_download_and_validate,
    gather_topic_images,
    search_wikimedia_images,
)
from paradox.system.telemetry import is_online

PPTX_CRAFT_PLAYBOOK = """PRESENTATION DESIGN PLAYBOOK (MUST FOLLOW):
1. One core idea per slide. Never dump walls of text onto a slide.
2. Mix layouts deliberately across the deck:
   - "split_visual": 3-5 crisp bullets (<=14 words each) paired with a specific visual/photo.
   - "two_column": 4-6 balanced points split into 2 clean side-by-side cards (no image needed).
   - "metrics_grid": 3-4 concrete KPI/stat cards with short label + bold value (e.g. "Latency: <200ms").
   - "comparison_table": Structured 3-4 column comparison matrix with real, accurate rows.
3. Every "split_visual" slide MUST include a specific, concrete "image_query" (3-6 descriptive words for Wikimedia/web photo search, e.g. "solar photovoltaic power plant array", NOT generic words like "technology").
4. Honor the EXACT requested slide count."""

PDF_CRAFT_PLAYBOOK = """REPORT & CASE-STUDY DESIGN PLAYBOOK (MUST FOLLOW):
1. Write deep, authoritative, fact-grounded prose—never generic filler or placeholder bullets.
2. Each section must contain 2-3 substantive paragraphs (citing concrete mechanisms, real figures, and verified facts from VERIFIED RESEARCH using [1], [2] markers) plus 3-5 crisp takeaway bullets.
3. Include a structured "comparison_table" (3-4 columns, 3-5 rows) comparing key methods, metrics, or outcomes using verified data.
4. Assign specific, concrete "image_query" strings (3-6 descriptive words for real-world photos, e.g. "six axis industrial robotic arm welding") to visual sections so photos directly match each section's subject.
5. Honor the EXACT requested section/page count and cite only verified sources."""


def extract_first_json_obj(text: str) -> dict[str, Any] | None:
    """Safely extract the first valid JSON object from LLM output."""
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


def _attach_data_uri(img_info: dict[str, Any]) -> dict[str, Any]:
    """Ensure image dict carries a base64 data_uri when a local file path exists."""
    if img_info.get("data_uri"):
        return img_info
    p_str = str(img_info.get("path") or "").strip()
    if p_str:
        p = Path(p_str)
        if p.is_file():
            import base64

            ext = p.suffix.lower().lstrip(".") or "png"
            mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            img_info = dict(img_info)
            img_info["data_uri"] = f"data:{mime};base64,{b64}"
    return img_info


async def _generate_json_with_retry(
    router: ModelRouter,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.3,
) -> dict[str, Any] | None:
    """Call the reasoning brain (120b when supported) and retry once with JSON repair if malformed."""
    try:
        sig = inspect.signature(router.generate)
        supports_reasoning = "reasoning_mode" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except Exception:
        supports_reasoning = False

    def _call_kwargs(sys_p: str, usr_p: str, temp: float) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "system_prompt": sys_p,
            "messages": [ChatMessage(role="user", content=usr_p)],
            "temperature": temp,
        }
        if supports_reasoning:
            kw["reasoning_mode"] = True
        return kw

    async def _call(sys_p: str, usr_p: str, temp: float, use_reasoning: bool = True):
        kw = _call_kwargs(sys_p, usr_p, temp)
        if not use_reasoning:
            kw.pop("reasoning_mode", None)
        try:
            return await router.generate(**kw)
        except TypeError:
            kw.pop("reasoning_mode", None)
            return await router.generate(**kw)

    for use_r in (True, False):
        try:
            resp = await _call(system_prompt, user_prompt, temperature, use_reasoning=use_r)
            parsed = extract_first_json_obj(resp.text)
            if parsed:
                return parsed
            repair_prompt = (
                "Your previous output was not valid JSON. Return ONLY a single valid JSON object "
                "(no markdown fences, no commentary) fixing this:\n\n" + resp.text[:2200]
            )
            resp2 = await _call("You repair malformed JSON. Output valid JSON only.", repair_prompt, 0.1, use_reasoning=use_r)
            parsed2 = extract_first_json_obj(resp2.text)
            if parsed2:
                return parsed2
        except Exception:
            await asyncio.sleep(0.8)
    return None


async def _fetch_query_image(
    query: str,
    output_dir: Path = RESEARCH_IMAGES_DIR,
    exclude_paths: set[str] | None = None,
    exclude_hashes: set[str] | None = None,
) -> dict[str, Any] | None:
    """Fetch and validate one crisp, non-duplicate image specifically matching an image_query."""
    q = (query or "").strip()
    if not q:
        return None
    try:
        import hashlib

        cands = await search_wikimedia_images(q, limit=6)
        for cand in cands:
            saved = await asyncio.to_thread(_sync_download_and_validate, cand, output_dir)
            if saved is not None:
                p_str = str(saved.get("path") or "")
                if exclude_paths and p_str in exclude_paths:
                    continue
                if exclude_hashes is not None and p_str and Path(p_str).is_file():
                    h = hashlib.sha256(Path(p_str).read_bytes()).hexdigest()
                    if h in exclude_hashes:
                        continue
                    saved = dict(saved)
                    saved["_sha256"] = h
                return _attach_data_uri(saved)
    except Exception:
        pass
    return None


async def craft_structured_document(
    *,
    router: ModelRouter,
    doc_kind: str,
    topic: str,
    target_count: int = 6,
    is_presentation: bool = False,
    research: bool = True,
    custom_instructions: str = "",
    deep_research_fn: Any = None,
    is_online_fn: Any = None,
) -> dict[str, Any]:
    """Multi-stage Outline -> Count Self-Check -> Batched Writing -> Per-Section Images."""
    count = max(3, min(int(target_count), 15))
    refs: list[str] = []
    fallback_images: list[dict[str, Any]] = []
    research_notes = ""
    sources_analyzed = 0

    online_check = is_online_fn or is_online
    research_fn = deep_research_fn or deep_research_topic

    if research and online_check():
        try:
            deep = await research_fn(topic, max_sources=5, max_images=min(6, count))
            fallback_images = deep.get("images") or []
            browsed = deep.get("sources") or []
            sources_analyzed = len(browsed)
            if browsed:
                refs = [f"{s['title']} — {s['url']}" for s in browsed]
                research_notes = "\n\n".join(
                    f"[{idx}] SOURCE: {s['title']} ({s['url']})\n{s['content'][:2200]}"
                    for idx, s in enumerate(browsed, start=1)
                )
            elif deep.get("search_hits"):
                hits = deep["search_hits"][:6]
                refs = [f"{h['title']} — {h['url']}" for h in hits]
                research_notes = "\n".join(
                    f"[{idx}] {h['title']}: {h['snippet']} ({h['url']})"
                    for idx, h in enumerate(hits, start=1)
                )
        except Exception:
            pass

    playbook = PPTX_CRAFT_PLAYBOOK if is_presentation else PDF_CRAFT_PLAYBOOK
    item_word = "slides" if is_presentation else "sections"
    custom_note = f"\nUSER CUSTOM REQUIREMENTS: {custom_instructions.strip()}" if custom_instructions.strip() else ""

    # --- STAGE 1: ARCHITECTURAL OUTLINE ---
    outline_prompt = (
        f"Plan a {count}-item outline for a {doc_kind} on: '{topic}'.{custom_note}\n\n"
        f"{playbook}\n\n"
        + (f"VERIFIED RESEARCH CONTEXT:\n{research_notes[:3200]}\n\n" if research_notes else "")
        + f"Return ONLY valid JSON with EXACTLY {count} items in '{item_word}':\n"
        "{"
        '"title": "...", "subtitle": "...", '
        '"theme": "ocean_navy|emerald_eco|slate_tech|crimson_exec|royal_violet|amber_gold", '
        '"theme_colors": {"hero_hex": "#RRGGBB", "accent_hex": "#RRGGBB"}, '
        '"executive_summary": "2-4 sentence overview", '
        '"key_takeaways": ["...", "..."], '
        f'"{item_word}": ['
        '{"heading": "...", "layout": "split_visual|two_column|metrics_grid", "focus": "what this item covers", "image_query": "specific 3-6 word photo query or empty"}'
        "]}"
    )

    title = f"{topic} — {doc_kind.title()}"
    subtitle = "Prepared by PARADOX"
    theme = "ocean_navy"
    theme_colors: dict[str, str] = {}
    exec_summary = f"Comprehensive {doc_kind} exploring {topic}."
    key_takeaways: list[str] = []
    outline_items: list[dict[str, Any]] = []

    p1 = await _generate_json_with_retry(
        router,
        "You are a world-class information architect and presentation designer. Output valid JSON only.",
        outline_prompt,
        temperature=0.3,
    )
    if p1:
        title = str(p1.get("title") or title)
        subtitle = str(p1.get("subtitle") or subtitle)
        cand_theme = str(p1.get("theme") or "").strip().lower()
        if cand_theme in {"ocean_navy", "emerald_eco", "slate_tech", "crimson_exec", "royal_violet", "amber_gold"}:
            theme = cand_theme
        if isinstance(p1.get("theme_colors"), dict):
            theme_colors = {str(k): str(v) for k, v in p1["theme_colors"].items() if v}
        exec_summary = str(p1.get("executive_summary") or exec_summary)
        key_takeaways = [str(k) for k in (p1.get("key_takeaways") or []) if str(k).strip()]
        raw_list = p1.get(item_word) or p1.get("sections") or p1.get("slides") or []
        if isinstance(raw_list, list):
            outline_items = [x for x in raw_list if isinstance(x, dict)]

    # --- STAGE 2: COUNT ENFORCEMENT SELF-CHECK & TOP-UP ---
    if len(outline_items) < count:
        missing = count - len(outline_items)
        existing_headings = [str(it.get("heading") or "") for it in outline_items]
        topup_prompt = (
            f"The outline for '{topic}' currently has {len(outline_items)} {item_word} ({existing_headings}), "
            f"but the user requested {count}.{custom_note}\n"
            f"Generate EXACTLY {missing} MORE distinct, non-overlapping {item_word}.\n"
            f'Return ONLY valid JSON: {{"{item_word}": [{{"heading": "...", "layout": "split_visual|two_column|metrics_grid", "focus": "...", "image_query": "..."}}]}}'
        )
        p_top = await _generate_json_with_retry(
            router,
            "You are an expert editor completing a missing outline count. Output valid JSON only.",
            topup_prompt,
            temperature=0.35,
        )
        if p_top:
            extra = p_top.get(item_word) or p_top.get("sections") or p_top.get("slides") or []
            if isinstance(extra, list):
                outline_items.extend([x for x in extra if isinstance(x, dict)])

    if not outline_items:
        outline_items = [
            {"heading": f"{topic}: Part {i + 1}", "layout": "split_visual" if i % 2 == 0 else "two_column", "focus": topic, "image_query": topic}
            for i in range(count)
        ]
    outline_items = outline_items[:count]

    # --- STAGE 3: BATCHED DEEP WRITING + TABLE GENERATION ---
    written_sections: list[dict[str, Any]] = []
    comparison_table: dict[str, Any] | None = None
    batch_size = 5

    for start in range(0, len(outline_items), batch_size):
        if start > 0:
            await asyncio.sleep(0.6)
        batch = outline_items[start : start + batch_size]
        want_table = (comparison_table is None)
        batch_prompt = (
            f"Write detailed content for {item_word} {start + 1}..{start + len(batch)} of '{title}' ({topic}).{custom_note}\n"
            f"{playbook}\n\n"
            + (f"VERIFIED RESEARCH:\n{research_notes[:2400]}\n\n" if research_notes else "")
            + f"OUTLINE ITEMS TO WRITE:\n{json.dumps(batch, ensure_ascii=False)}\n\n"
            + (
                'Return ONLY valid JSON: {"items": [{"heading": "...", "layout": "...", "image_query": "...", '
                '"paragraphs": ["..."], "bullets": ["..."], "metrics": [{"label": "short 2-3 words", "value": "compact <=12 chars like 94%"}], '
                '"chart_spec": null or {"type": "bar|line", "title": "...", "labels": [...], "values": [...], "unit": "%"}}]'
                + (', "comparison_table": {"title": "...", "headers": ["Col1", "Col2", "Col3"], "rows": [["...", "...", "..."]]}' if want_table else "")
                + "}\n"
                "IMPORTANT: Keep KPI 'value' concise (<=12 chars) and ALWAYS include 1-2 takeaway 'bullets' even on 'metrics_grid' slides. "
                "Keep all numbers (costs, ranges, percentages, dates) consistent across slides, include brief context for policy/regional metrics (e.g. 'US IRA $7.5k credit'), "
                "and use specific descriptive headers in 'comparison_table' (never generic 'Option A'/'Option B'). "
                "Only include 'chart_spec' when you have real quantitative numbers—never invent placeholders."
            )
        )
        batch_written: list[dict[str, Any]] = []
        pb = await _generate_json_with_retry(
            router,
            "You are a senior domain expert and visual designer. Write accurate, crisp, well-structured JSON only.",
            batch_prompt,
            temperature=0.35,
        )
        if pb:
            if want_table and isinstance(pb.get("comparison_table"), dict):
                comparison_table = pb["comparison_table"]
            raw_items = pb.get("items") or pb.get("sections") or pb.get("slides") or []
            if isinstance(raw_items, list):
                batch_written = [x for x in raw_items if isinstance(x, dict)]

        for idx_in_b, o_item in enumerate(batch):
            if idx_in_b < len(batch_written):
                merged = dict(o_item)
                merged.update(batch_written[idx_in_b])
                written_sections.append(merged)
            else:
                written_sections.append(
                    {
                        "heading": str(o_item.get("heading") or f"Section {start + idx_in_b + 1}"),
                        "layout": str(o_item.get("layout") or "two_column"),
                        "image_query": str(o_item.get("image_query") or ""),
                        "focus": str(o_item.get("focus") or topic),
                        "paragraphs": [str(o_item.get("focus") or f"Detailed analysis of {topic}.")],
                        "bullets": [str(o_item.get("focus") or topic)],
                        "_needs_repair": True,
                    }
                )

    # --- STAGE 3.5: COMPLETENESS GATE (REPAIR ANY EMPTY/THIN SLIDE OR SECTION) ---
    thin_indices = [
        i for i, s in enumerate(written_sections)
        if s.get("_needs_repair")
        or (len(s.get("bullets") or []) < 2 and not (s.get("metrics") and len(s.get("metrics") or []) >= 2))
    ]
    if thin_indices:
        # Repair in small chunks of 3 so we never hit output/TPM limits
        for t_start in range(0, len(thin_indices), 3):
            chunk_idx = thin_indices[t_start : t_start + 3]
            thin_items = [
                {
                    "index": i,
                    "heading": written_sections[i].get("heading"),
                    "focus": written_sections[i].get("focus", topic),
                }
                for i in chunk_idx
            ]
            repair_res = await _generate_json_with_retry(
                router,
                "You complete missing slide/section content. Output valid JSON only.",
                (
                    f"For '{title}' ({topic}), write full content for these items (3-4 crisp bullets + 1-2 paragraphs each):\n"
                    f"{json.dumps(thin_items, ensure_ascii=False)}\n"
                    'Return ONLY valid JSON: {"repairs": [{"index": 0, "paragraphs": ["..."], "bullets": ["...", "...", "..."]}]}'
                ),
                temperature=0.3,
            )
            if repair_res and isinstance(repair_res.get("repairs"), list):
                for rep in repair_res["repairs"]:
                    if isinstance(rep, dict) and isinstance(rep.get("index"), int):
                        ri = rep["index"]
                        if 0 <= ri < len(written_sections):
                            if rep.get("bullets"):
                                written_sections[ri]["bullets"] = rep["bullets"]
                            if rep.get("paragraphs"):
                                written_sections[ri]["paragraphs"] = rep["paragraphs"]
                            written_sections[ri].pop("_needs_repair", None)

    for sec in written_sections:
        if sec.get("layout") == "metrics_grid" and not (sec.get("bullets") or []):
            focus_txt = str(sec.get("focus") or "").strip()
            if focus_txt:
                sec["bullets"] = [focus_txt]

    # --- STAGE 4: PER-ITEM RELEVANT PHOTOS & SEPARATE DATA CHARTS ---
    from paradox.research.visual_gen import generate_ai_image, render_data_chart

    collected_images: list[dict[str, Any]] = []
    used_img_paths: set[str] = set()
    used_img_hashes: set[str] = set()
    charts_rendered = 0
    for idx, sec in enumerate(written_sections):
        # 1. Fetch a real topic-matched photo first (never let a chart replace a section's photo)
        if research and online_check() and not sec.get("image_path"):
            iq = str(sec.get("image_query") or "").strip()
            layout = str(sec.get("layout") or "")
            if iq and (layout == "split_visual" or not is_presentation or idx % 2 == 0):
                img_info = await _fetch_query_image(iq, exclude_paths=used_img_paths, exclude_hashes=used_img_hashes)
                if img_info is None:
                    ai_res = await generate_ai_image(f"Clean modern editorial illustration for: {iq}")
                    if ai_res.get("ok"):
                        img_info = _attach_data_uri(ai_res)
                if img_info is not None:
                    sec["image_path"] = img_info["path"]
                    sec["image_data_uri"] = img_info.get("data_uri", "")
                    used_img_paths.add(str(img_info["path"]))
                    if img_info.get("_sha256"):
                        used_img_hashes.add(str(img_info["_sha256"]))
                    collected_images.append(img_info)

    # Ensure a dedicated unique Cover/Hero image exists for presentations
    if is_presentation and research and online_check():
        clean_cover_topic = re.sub(r"\([^)]*\)", "", topic).strip() or topic
        cover_img = await _fetch_query_image(
            f"{clean_cover_topic} photo",
            exclude_paths=used_img_paths,
            exclude_hashes=used_img_hashes,
        )
        if cover_img is not None:
            used_img_paths.add(str(cover_img["path"]))
            if cover_img.get("_sha256"):
                used_img_hashes.add(str(cover_img["_sha256"]))
            collected_images.insert(0, cover_img)

    # Guarantee an executive comparison_table when Stage 3 batches omitted it
    if comparison_table is None:
        tbl_prompt = (
            f"Create a concise 3-column, 4-row comparison table for '{title}' ({topic}). "
            "Use specific, descriptive column headers for the actual technologies/categories being compared (NEVER use generic 'Option A' or 'Option B').\n"
            'Return ONLY valid JSON: {"comparison_table": {"title": "...", "headers": ["Dimension", "<Specific Item 1>", "<Specific Item 2>"], "rows": [["...", "...", "..."]]}}'
        )
        tbl_res = await _generate_json_with_retry(
            router,
            "You output a single valid JSON object with a comparison_table.",
            tbl_prompt,
            temperature=0.25,
        )
        if tbl_res and isinstance(tbl_res.get("comparison_table"), dict):
            comparison_table = tbl_res["comparison_table"]

        # 2. Render at most 2 data charts separately (and NEVER on section 0/hero)
        cspec = sec.get("chart_spec")
        if charts_rendered < 2 and idx > 0 and isinstance(cspec, dict) and cspec.get("labels") and cspec.get("values"):
            ch_res = await render_data_chart(cspec)
            if ch_res and ch_res.get("ok"):
                ch_res = _attach_data_uri(ch_res)
                sec["chart_path"] = ch_res["path"]
                sec["chart_data_uri"] = ch_res.get("data_uri", "")
                sec["chart_title"] = str(cspec.get("title") or "Performance Metrics")
                charts_rendered += 1

    if not collected_images and fallback_images:
        collected_images = [_attach_data_uri(im) for im in fallback_images]
    if research and online_check() and not collected_images:
        collected_images = [_attach_data_uri(im) for im in await gather_topic_images(topic=topic, max_images=min(4, count))]

    # Pair fallback images cleanly onto split_visual items that still lack one
    fb_pool = [_attach_data_uri(im) for im in (fallback_images or collected_images)]
    fb_idx = 0
    for sec in written_sections:
        if not sec.get("image_path") and fb_idx < len(fb_pool) and sec.get("layout") == "split_visual":
            sec["image_path"] = fb_pool[fb_idx].get("path")
            sec["image_data_uri"] = fb_pool[fb_idx].get("data_uri", "")
            fb_idx += 1

    return {
        "title": title,
        "subtitle": subtitle,
        "theme": theme,
        "theme_colors": theme_colors,
        "executive_summary": exec_summary,
        "key_takeaways": key_takeaways or ["Structured research synthesis", "Verified visual alignment"],
        "sections": written_sections,
        "comparison_table": comparison_table,
        "references": refs,
        "images": collected_images,
        "sources_analyzed": sources_analyzed,
    }
