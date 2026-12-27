"""Topic-matched photo gathering and Pillow validation for Phase 3A documents."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from paradox.config import RESEARCH_IMAGES_DIR
from paradox.research.url_safety import is_safe_public_url as _is_safe_public_url

_HEADERS = {
    "User-Agent": "PARADOX-Research-Assistant/1.0 (Linux; personal-study-tool)"
}
_HTML_TAG_RE = re.compile(r"<[^>]+>")


_BLOCKED_IMAGE_DOMAINS = (
    "alicdn.com",
    "aliexpress.com",
    "shutterstock.com",
    "istockphoto.com",
    "alamy.com",
    "123rf.com",
    "dreamstime.com",
    "depositphotos.com",
    "gettyimages.com",
    "vecteezy.com",
    "temu.com",
)


def _score_image_candidate(cand: dict[str, str], query: str) -> float:
    url_l = (cand.get("url") or "").lower()
    src_l = (cand.get("source_url") or "").lower()
    alt_l = (cand.get("alt") or "").lower()
    if any(bad in url_l or bad in src_l for bad in _BLOCKED_IMAGE_DOMAINS):
        return -100.0
    q_words = [w for w in re.findall(r"[a-z0-9]{3,}", query.lower())]
    overlap = sum(1 for w in q_words if w in alt_l or w in url_l)
    score = overlap * 2.5
    if any(good in url_l or good in src_l for good in ("wikimedia.org", "wikipedia.org", ".edu", ".gov", "nasa.gov", "ieee.org")):
        score += 3.0
    if url_l.endswith((".jpg", ".jpeg", ".png")):
        score += 0.5
    return score


def _sync_search_tavily_images(query: str, limit: int = 5) -> list[dict[str, str]]:
    import os

    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not api_key:
        return []
    try:
        resp = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": 3,
                "include_images": True,
                "include_image_descriptions": True,
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        out: list[dict[str, str]] = []
        for item in data.get("images") or []:
            if isinstance(item, dict):
                u = str(item.get("url") or "").strip()
                desc = str(item.get("description") or query).strip()
            else:
                u = str(item).strip()
                desc = query
            if u.startswith(("http://", "https://")):
                out.append({"url": u, "alt": desc[:140], "source_url": u})
        return out[:limit]
    except Exception:
        return []


def _sync_search_wikimedia(query: str, limit: int = 8) -> list[dict[str, str]]:
    """Search Wikimedia Commons, Tavily Images, and DuckDuckGo, ranked by relevance & quality."""
    candidates: list[dict[str, str]] = []
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrnamespace": "6",  # File: namespace
        "gsrsearch": query,
        "gsrlimit": str(max(2, min(limit, 12))),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
    }
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params=params,
            headers=_HEADERS,
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            pages = (data.get("query") or {}).get("pages", {})
            for page in pages.values():
                infos = page.get("imageinfo") or []
                if not infos:
                    continue
                info = infos[0]
                mime = str(info.get("mime") or "")
                url = str(info.get("url") or "")
                w = int(info.get("width") or 0)
                h = int(info.get("height") or 0)
                if mime not in {"image/jpeg", "image/png", "image/webp"}:
                    continue
                if w < 320 or h < 200:
                    continue
                meta = info.get("extmetadata") or {}
                raw_desc = (
                    meta.get("ImageDescription", {}).get("value")
                    or meta.get("ObjectName", {}).get("value")
                    or page.get("title", "")
                )
                caption = _HTML_TAG_RE.sub("", str(raw_desc)).strip().removeprefix("File:")[:140]
                candidates.append(
                    {
                        "url": url,
                        "alt": caption or query,
                        "source_url": str(info.get("descriptionurl") or url),
                    }
                )
    except Exception:
        pass

    if len(candidates) < 2:
        candidates.extend(_sync_search_tavily_images(query, limit=max(3, min(limit, 6))))

    if len(candidates) < 3:
        try:
            from ddgs import DDGS

            ddg_hits = list(DDGS().images(f"{query} photo", max_results=max(4, min(limit, 8))))
            for item in ddg_hits:
                img_u = str(item.get("image") or "").strip()
                if not img_u.startswith(("http://", "https://")):
                    continue
                candidates.append(
                    {
                        "url": img_u,
                        "alt": str(item.get("title") or query)[:140],
                        "source_url": str(item.get("url") or img_u),
                    }
                )
        except Exception:
            pass

    filtered = [c for c in candidates if _score_image_candidate(c, query) > -50.0]
    filtered.sort(key=lambda c: _score_image_candidate(c, query), reverse=True)
    return filtered[: max(1, limit)]


async def search_wikimedia_images(query: str, limit: int = 8) -> list[dict[str, str]]:
    return await asyncio.to_thread(_sync_search_wikimedia, query, limit)


def _sync_download_and_validate(
    candidate: dict[str, str],
    output_dir: Path,
) -> dict[str, Any] | None:
    """Download an image safely, validate dimensions/format with Pillow, and save."""
    url = (candidate.get("url") or "").strip()
    safe, _err = _is_safe_public_url(url)
    if not safe:
        return None
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=10, stream=True)
        if resp.status_code != 200:
            return None
        content = resp.content
        if not content or len(content) > 6 * 1024 * 1024:
            return None

        img = Image.open(io.BytesIO(content))
        img.verify()
        img = Image.open(io.BytesIO(content)).convert("RGB")
        w, h = img.size
        if w < 260 or h < 160:
            return None
        ratio = max(w / h, h / w)
        if ratio > 4.0:
            return None

        # Resize overly huge images so PDF stays fast and crisp
        if w > 1200:
            new_h = round((1200 / w) * h)
            img = img.resize((1200, new_h), Image.Resampling.LANCZOS)
            w, h = img.size

        output_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        out_path = output_dir / f"img_{digest}.jpg"
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=88)
        jpg_bytes = buf.getvalue()
        out_path.write_bytes(jpg_bytes)

        data_uri = "data:image/jpeg;base64," + base64.b64encode(jpg_bytes).decode("ascii")
        return {
            "path": str(out_path),
            "filename": out_path.name,
            "url": url,
            "source_url": candidate.get("source_url") or url,
            "caption": (candidate.get("alt") or "Topic illustration").strip()[:140],
            "width": w,
            "height": h,
            "data_uri": data_uri,
        }
    except Exception:
        return None


def _relevance_score(candidate: dict[str, str], topic_tokens: set[str]) -> int:
    """Score candidate image relevance against topic keywords."""
    if not topic_tokens:
        return 0
    hay = f"{candidate.get('alt', '')} {candidate.get('url', '')}".lower()
    score = sum(2 for tok in topic_tokens if tok in hay)
    if candidate.get("alt"):
        score += 1
    if any(bad in hay for bad in ("logo", "avatar", "banner", "placeholder", "default-share")):
        score -= 4
    return score


async def gather_topic_images(
    *,
    topic: str,
    page_candidates: list[dict[str, str]] | None = None,
    max_images: int = 4,
    output_dir: Path = RESEARCH_IMAGES_DIR,
) -> list[dict[str, Any]]:
    """Gather, score for relevance, download, and validate crisp photos for the topic."""
    wiki = await search_wikimedia_images(topic, limit=max_images * 2)
    pages = list(page_candidates or [])
    interleaved: list[dict[str, str]] = []
    for i in range(max(len(pages), len(wiki))):
        if i < len(wiki):
            interleaved.append(wiki[i])
        if i < len(pages):
            interleaved.append(pages[i])

    topic_tokens = {w.lower() for w in re.findall(r"[a-zA-Z0-9]{3,}", topic)}
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in interleaved:
        u = item.get("url", "")
        if u and u not in seen:
            seen.add(u)
            merged.append(item)

    merged.sort(key=lambda c: _relevance_score(c, topic_tokens), reverse=True)

    results: list[dict[str, Any]] = []
    for cand in merged[:14]:
        saved = await asyncio.to_thread(_sync_download_and_validate, cand, output_dir)
        if saved is not None:
            results.append(saved)
        if len(results) >= max_images:
            break
    return results
