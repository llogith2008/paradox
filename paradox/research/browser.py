"""Playwright + Google Chrome headless browsing and multi-source deep research."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from paradox.research.images import gather_topic_images
from paradox.research.url_safety import is_safe_public_url as _is_safe_public_url
from paradox.system.telemetry import is_online

logger = logging.getLogger(__name__)


def find_chrome_executable() -> str | None:
    """Locate an installed Chrome/Chromium binary on Linux."""
    for candidate in ("/usr/bin/google-chrome", "google-chrome", "chromium", "chromium-browser"):
        resolved = shutil.which(candidate) if not candidate.startswith("/") else (candidate if shutil.which(candidate) else None)
        if resolved:
            return resolved
    return None


def _extract_html_content(html: str, base_url: str, max_chars: int = 7000) -> dict[str, Any]:
    """Parse title, readable text, and candidate image URLs from rendered HTML."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else base_url

    candidates: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for img in soup.select("article img, main img, figure img, img"):
        raw_src = (img.get("src") or img.get("data-src") or "").strip()
        if not raw_src or raw_src.startswith("data:") or raw_src.lower().endswith((".svg", ".gif", ".ico")):
            continue
        abs_url = urljoin(base_url, raw_src)
        lower_u = abs_url.lower()
        if any(skip in lower_u for skip in ("logo", "avatar", "icon", "sprite", "ads", "doubleclick", "pixel", "badge", "banner", "promo", "thumb-up")):
            continue
        if abs_url.startswith(("http://", "https://")) and abs_url not in seen_urls:
            seen_urls.add(abs_url)
            alt = (img.get("alt") or "").strip()[:140]
            candidates.append({"url": abs_url, "alt": alt, "source_url": base_url})
        if len(candidates) >= 12:
            break

    og_img = soup.find("meta", attrs={"property": "og:image"})
    if og_img and og_img.get("content"):
        abs_og = urljoin(base_url, str(og_img["content"]).strip())
        if abs_og.startswith(("http://", "https://")) and abs_og not in seen_urls:
            seen_urls.add(abs_og)
            candidates.append({"url": abs_og, "alt": title[:140], "source_url": base_url})

    for sel in (
        "script", "style", "noscript", "svg", "nav", "footer", "header", "aside",
        "[class*='cookie']", "[id*='cookie']", "[class*='banner']", "[class*='comment']",
    ):
        for tag in soup.select(sel):
            tag.decompose()
    main_el = soup.select_one("article, main") or soup
    raw_text = main_el.get_text("\n", strip=True)
    clean_text = re.sub(r"\n{3,}", "\n\n", raw_text)[:max(500, min(int(max_chars), 14000))]

    return {
        "title": title,
        "content": clean_text,
        "chars": len(clean_text),
        "images": candidates,
    }


async def browse_page(url: str, *, max_chars: int = 7000) -> dict[str, Any]:
    """Render a webpage in headless Chrome via Playwright, falling back to requests."""
    safe, err = _is_safe_public_url(url)
    if not safe:
        return {"ok": False, "url": url, "error": err}

    chrome = find_chrome_executable()
    if chrome:
        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    executable_path=chrome,
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                try:
                    context = await browser.new_context(
                        user_agent=(
                            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                        ),
                        viewport={"width": 1280, "height": 800},
                    )
                    page = await context.new_page()
                    await page.goto(url, wait_until="domcontentloaded", timeout=14000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=3500)
                    except Exception:
                        pass
                    html = await page.content()
                    extracted = _extract_html_content(html, page.url or url, max_chars=max_chars)
                    if extracted["chars"] >= 120:
                        return {
                            "ok": True,
                            "url": page.url or url,
                            "method": "playwright_chrome",
                            **extracted,
                        }
                finally:
                    await browser.close()
        except Exception as exc:
            logger.debug("Playwright browse failed for %s: %s", url, exc)

    # Fallback to lightweight requests reader
    from paradox.tools.web_tools import fetch_webpage_text

    fallback = await fetch_webpage_text(url, max_chars=max_chars)
    if not fallback.get("ok"):
        return fallback
    return {
        "ok": True,
        "url": fallback["url"],
        "title": fallback["title"],
        "content": fallback["content"],
        "chars": fallback["chars"],
        "images": [],
        "method": "requests_fallback",
    }


async def deep_research_topic(
    topic: str,
    *,
    max_sources: int = 4,
    max_images: int = 4,
) -> dict[str, Any]:
    """Search Google/Web, browse top websites, and gather validated topic photos."""
    if not is_online():
        return {"ok": False, "error": "Internet connection is required for deep web research.", "sources": [], "images": []}

    from paradox.tools.web_tools import search_duckduckgo

    queries = [topic.strip(), f"{topic.strip()} overview analysis examples"]
    seen_urls: set[str] = set()
    search_hits: list[dict[str, str]] = []
    for q in queries:
        hits = await search_duckduckgo(q, max_results=5)
        for h in hits:
            u = h.get("url", "")
            if u and u not in seen_urls and "youtube.com" not in u.lower():
                seen_urls.add(u)
                search_hits.append(h)

    selected = search_hits[:max(1, min(int(max_sources), 6))]
    sem = asyncio.Semaphore(3)

    async def _fetch_one(hit: dict[str, str]) -> dict[str, Any] | None:
        async with sem:
            res = await browse_page(hit["url"], max_chars=5000)
            if not res.get("ok") or res.get("chars", 0) < 150:
                return None
            return {
                "title": res.get("title") or hit.get("title", ""),
                "url": res.get("url") or hit["url"],
                "snippet": hit.get("snippet", ""),
                "content": res.get("content", ""),
                "images": res.get("images", []),
                "method": res.get("method", ""),
            }

    browsed_raw = await asyncio.gather(*(_fetch_one(h) for h in selected))
    sources = [s for s in browsed_raw if s is not None]

    # Collect image candidates from browsed pages + Wikimedia Commons
    page_img_candidates: list[dict[str, str]] = []
    for src in sources:
        page_img_candidates.extend(src.get("images", [])[:4])

    images = await gather_topic_images(
        topic=topic,
        page_candidates=page_img_candidates,
        max_images=max_images,
    )

    return {
        "ok": bool(sources or search_hits),
        "topic": topic,
        "sources": sources,
        "search_hits": search_hits[:8],
        "images": images,
    }
