"""Phase 2C Web & Browser Intelligence tools with SSRF protection and search memory."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup
from ddgs import DDGS

from paradox.config import SCREENSHOTS_DIR
from paradox.research.url_safety import is_safe_public_url as _is_safe_public_url
from paradox.system.telemetry import is_online
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class WebSessionState:
    """Short-term memory of the latest web search results for follow-up references."""

    last_query: str = ""
    last_results: list[dict[str, str]] = field(default_factory=list)


def _open_in_browser(url: str) -> tuple[bool, str]:
    """Open a validated URL in Google Chrome or the default Linux browser."""
    browser = shutil.which("google-chrome") or shutil.which("firefox") or shutil.which("xdg-open")
    if not browser:
        return False, "No supported browser (google-chrome, firefox, xdg-open) found."
    subprocess.Popen(
        [browser, url],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True, f"Opened {url} in {browser.rsplit('/', 1)[-1]}."


def _unwrap_ddg_href(href: str) -> str:
    """Unwrap DuckDuckGo /l/?uddg=... redirect links to direct target URLs."""
    from urllib.parse import parse_qs, unquote, urlparse

    raw = (href or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/l/?"):
        raw = "https://duckduckgo.com" + raw
    if "duckduckgo.com/l/?" in raw:
        qs = parse_qs(urlparse(raw).query)
        uddg = qs.get("uddg")
        if uddg and uddg[0]:
            return unquote(uddg[0]).strip()
    return raw


def _sync_search_web(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """Query Tavily AI Search first when configured, falling back to DuckDuckGo HTML/Lite/DDGS."""
    import os

    headers = {"User-Agent": _USER_AGENT}
    cap = max(1, min(int(max_results), 10))

    # 0) Tavily AI-native Search (clean snippets + verified URLs)
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if tavily_key:
        try:
            t_resp = requests.post(
                "https://api.tavily.com/search",
                json={"api_key": tavily_key, "query": query, "max_results": cap, "search_depth": "basic"},
                headers={"Content-Type": "application/json", "User-Agent": _USER_AGENT},
                timeout=10,
            )
            if t_resp.status_code == 200:
                t_results = t_resp.json().get("results") or []
                items0 = [
                    {
                        "index": str(idx),
                        "title": str(r.get("title") or "").strip(),
                        "url": str(r.get("url") or "").strip(),
                        "snippet": str(r.get("content") or "").strip()[:360],
                    }
                    for idx, r in enumerate(t_results, start=1)
                    if str(r.get("url") or "").startswith(("http://", "https://"))
                ]
                if items0:
                    return items0[:cap]
        except Exception:
            pass

    # 1) DuckDuckGo HTML endpoint
    try:
        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers=headers,
            timeout=12,
        )
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            items: list[dict[str, str]] = []
            for idx, res in enumerate(soup.select(".result"), start=1):
                link = res.select_one("a.result__a")
                snip = res.select_one(".result__snippet")
                if not link:
                    continue
                href = _unwrap_ddg_href(link.get("href") or "")
                title = link.get_text(" ", strip=True)
                if href.startswith(("http://", "https://")) and title:
                    items.append(
                        {
                            "index": str(idx),
                            "title": title,
                            "url": href,
                            "snippet": snip.get_text(" ", strip=True) if snip else "",
                        }
                    )
                if len(items) >= cap:
                    return items
            if items:
                return items
    except Exception:
        pass

    # 2) DuckDuckGo Lite fallback
    try:
        resp2 = requests.post(
            "https://lite.duckduckgo.com/lite/",
            data={"q": query},
            headers=headers,
            timeout=12,
        )
        if resp2.status_code == 200:
            soup2 = BeautifulSoup(resp2.text, "html.parser")
            items2: list[dict[str, str]] = []
            for idx, link in enumerate(soup2.select("a.result-link"), start=1):
                href = _unwrap_ddg_href(link.get("href") or "")
                title = link.get_text(" ", strip=True)
                if href.startswith(("http://", "https://")) and title:
                    items2.append({"index": str(idx), "title": title, "url": href, "snippet": ""})
                if len(items2) >= cap:
                    return items2
            if items2:
                return items2
    except Exception:
        pass

    # 3) DDGS multi-backend fallback (bing, yahoo)
    for backend in ("bing", "yahoo"):
        try:
            raw = list(DDGS().text(query, max_results=cap, backend=backend))
            items3 = [
                {
                    "index": str(idx),
                    "title": str(r.get("title") or "").strip(),
                    "url": str(r.get("href") or "").strip(),
                    "snippet": str(r.get("body") or "").strip(),
                }
                for idx, r in enumerate(raw, start=1)
                if str(r.get("href") or "").startswith(("http://", "https://"))
            ]
            if items3:
                return items3[:cap]
        except Exception:
            continue
    return []


async def search_duckduckgo(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """Run web search asynchronously via thread executor."""
    return await asyncio.to_thread(_sync_search_web, query, max_results)


def _sync_fetch_webpage(url: str, max_chars: int = 5000) -> dict[str, Any]:
    from urllib.parse import urljoin

    headers = {"User-Agent": _USER_AGENT}
    cur_url = url
    resp = None
    for _ in range(6):
        safe, err = _is_safe_public_url(cur_url)
        if not safe:
            return {"ok": False, "error": f"Blocked unsafe redirect target: {err}"}
        resp = requests.get(cur_url, headers=headers, timeout=15, allow_redirects=False)
        if resp.is_redirect or resp.is_permanent_redirect or (300 <= resp.status_code < 400 and resp.headers.get("location")):
            loc = resp.headers.get("location", "").strip()
            if not loc:
                break
            cur_url = urljoin(cur_url, loc)
            continue
        break
    assert resp is not None
    if resp.status_code >= 400:
        return {"ok": False, "error": f"HTTP {resp.status_code} while fetching {cur_url}"}

    soup = BeautifulSoup(resp.text, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else url
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
        tag.decompose()
    raw_text = soup.get_text("\n", strip=True)
    clean_text = re.sub(r"\n{3,}", "\n\n", raw_text)[:max(500, min(int(max_chars), 12000))]
    return {
        "ok": True,
        "title": title,
        "url": cur_url,
        "content": clean_text,
        "chars": len(clean_text),
    }


async def fetch_webpage_text(url: str, max_chars: int = 5000) -> dict[str, Any]:
    """Fetch and extract readable text from a public webpage."""
    safe, err = _is_safe_public_url(url)
    if not safe:
        return {"ok": False, "error": err}
    return await asyncio.to_thread(_sync_fetch_webpage, url, max_chars)


def register_web_tools(
    registry: ToolRegistry,
    web_state: WebSessionState,
    *,
    screenshots_dir: Path = SCREENSHOTS_DIR,
    node_bridge: Any = None,
) -> None:
    """Register online search, browser navigation, webpage reading, and interactive Playwright tools."""

    def _use_laptop() -> bool:
        if node_bridge is None:
            return False
        if hasattr(node_bridge, "should_use_laptop"):
            return bool(node_bridge.should_use_laptop())
        return bool(node_bridge.is_remote_target_active())

    async def _open_url_target(url: str) -> tuple[bool, str]:
        if _use_laptop():
            if not node_bridge.is_remote_target_active():
                msg = node_bridge.laptop_unavailable_error() if hasattr(node_bridge, "laptop_unavailable_error") else "Paired laptop is not connected."
                return False, msg
            res = await node_bridge.open_target_on_node(url)
            if not res.get("ok"):
                return False, str(res.get("error") or f"Failed to open {url} on paired laptop.")
            return True, f"Opened {url} on paired laptop '{res.get('device_id', node_bridge.default_target)}'."
        return await asyncio.to_thread(_open_in_browser, url)

    def _resolve_target_url(url: str = "", result_index: int | None = None) -> tuple[str | None, str]:
        if result_index is not None:
            idx = int(result_index) - 1
            if 0 <= idx < len(web_state.last_results):
                return web_state.last_results[idx]["url"], ""
            return None, f"Search result #{result_index} is not available in recent search results."
        cleaned = url.strip()
        if not cleaned:
            return None, "Provide either a URL or a result_index from the last search."
        if not cleaned.startswith(("http://", "https://", "file://")):
            cleaned = "https://" + cleaned
        safe, err = _is_safe_public_url(cleaned)
        if not safe:
            return None, err
        return cleaned, ""

    async def web_search(query: str, max_results: int = 5) -> ToolResult:
        if not is_online():
            return ToolResult(
                ok=False,
                tool="WEB_SEARCH",
                summary="Internet access is required for live web search, and the laptop is currently offline.",
                error="Offline mode.",
            )
        results = await search_duckduckgo(query, max_results=max_results)
        if not results:
            return ToolResult(
                ok=False,
                tool="WEB_SEARCH",
                summary=f"No live web search results were retrieved for '{query}'.",
                error="Empty search results.",
            )
        web_state.last_query = query
        web_state.last_results = results
        titles = "; ".join(f"{r['index']}. {r['title']}" for r in results[:5])
        return ToolResult(
            ok=True,
            tool="WEB_SEARCH",
            summary=f"Found {len(results)} result(s) for '{query}': {titles}",
            data={"query": query, "results": results},
        )

    async def google_search(query: str, open_browser: bool = True) -> ToolResult:
        if not is_online():
            return ToolResult(
                ok=False,
                tool="GOOGLE_SEARCH",
                summary="Internet access is required for Google Search.",
                error="Offline mode.",
            )
        google_url = f"https://www.google.com/search?q={quote_plus(query.strip())}"
        browser_msg = ""
        if open_browser:
            ok, msg = await _open_url_target(google_url)
            if not ok:
                return ToolResult(ok=False, tool="GOOGLE_SEARCH", summary=msg, error=msg)
            browser_msg = msg

        results = await search_duckduckgo(query, max_results=5)
        if results:
            web_state.last_query = query
            web_state.last_results = results
        return ToolResult(
            ok=True,
            tool="GOOGLE_SEARCH",
            summary=f"{browser_msg} Retrieved {len(results)} indexed web results for '{query}'.".strip(),
            data={"google_url": google_url, "query": query, "results": results},
        )

    async def youtube_search(query: str, open_browser: bool = True) -> ToolResult:
        if not is_online():
            return ToolResult(
                ok=False,
                tool="YOUTUBE_SEARCH",
                summary="Internet access is required for YouTube Search.",
                error="Offline mode.",
            )
        yt_url = f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}"
        browser_msg = ""
        if open_browser:
            ok, msg = await _open_url_target(yt_url)
            if not ok:
                return ToolResult(ok=False, tool="YOUTUBE_SEARCH", summary=msg, error=msg)
            browser_msg = msg

        from paradox.research.youtube import search_youtube_videos

        results = await search_youtube_videos(query, max_results=5)
        if not results:
            results = await search_duckduckgo(f"site:youtube.com {query}", max_results=5)
        if results:
            web_state.last_query = f"youtube {query}"
            web_state.last_results = results
        return ToolResult(
            ok=True,
            tool="YOUTUBE_SEARCH",
            summary=f"{browser_msg} Found {len(results)} YouTube video(s) for '{query}'.".strip(),
            data={"youtube_url": yt_url, "query": query, "results": results},
        )

    async def youtube_play(query: str) -> ToolResult:
        """Resolve the top YouTube video for a query and open it directly in the browser."""
        q = query.strip()
        if not q:
            return ToolResult(ok=False, tool="YOUTUBE_PLAY", summary="Provide a video or song name to play on YouTube.", error="Empty query.")
        if not is_online():
            return ToolResult(ok=False, tool="YOUTUBE_PLAY", summary="Internet access is required to play YouTube.", error="Offline mode.")

        if q.startswith(("http://", "https://")) and ("youtube.com" in q or "youtu.be" in q):
            ok, msg = await _open_url_target(q)
            if not ok:
                return ToolResult(ok=False, tool="YOUTUBE_PLAY", summary=msg, error=msg)
            web_state.last_query = f"youtube {q}"
            web_state.last_results = [{"index": "1", "title": q, "url": q}]
            return ToolResult(ok=True, tool="YOUTUBE_PLAY", summary=f"Playing YouTube video: {q}", data={"url": q, "query": q})

        results = await search_duckduckgo(f"site:youtube.com/watch {q}", max_results=5)
        watch_hit = next((r for r in results if "youtube.com/watch" in r.get("url", "") or "youtu.be/" in r.get("url", "")), None)
        if watch_hit:
            target_url = watch_hit["url"]
            web_state.last_query = f"youtube {q}"
            web_state.last_results = results
            ok, msg = await _open_url_target(target_url)
            if not ok:
                return ToolResult(ok=False, tool="YOUTUBE_PLAY", summary=msg, error=msg)
            return ToolResult(
                ok=True,
                tool="YOUTUBE_PLAY",
                summary=f"Opened '{watch_hit.get('title', q)}' on YouTube ({target_url}).",
                data={"url": target_url, "title": watch_hit.get("title", q), "query": q},
            )

        yt_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
        ok, msg = await _open_url_target(yt_url)
        if not ok:
            return ToolResult(ok=False, tool="YOUTUBE_PLAY", summary=msg, error=msg)
        return ToolResult(ok=True, tool="YOUTUBE_PLAY", summary=f"Opened YouTube search for '{q}'.", data={"url": yt_url, "query": q})

    async def open_url(url: str = "", result_index: int | None = None) -> ToolResult:
        target, err = _resolve_target_url(url=url, result_index=result_index)
        if not target:
            return ToolResult(ok=False, tool="OPEN_URL", summary=err, error=err)
        ok, msg = await _open_url_target(target)
        if not ok:
            return ToolResult(ok=False, tool="OPEN_URL", summary=msg, error=msg)
        return ToolResult(ok=True, tool="OPEN_URL", summary=msg, data={"url": target})

    async def read_webpage(
        url: str = "",
        result_index: int | None = None,
        max_chars: int = 5000,
        start_offset: int = 0,
    ) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="READ_WEBPAGE", summary="Internet access is required to read webpages.", error="Offline mode.")
        target, err = _resolve_target_url(url=url, result_index=result_index)
        if not target:
            return ToolResult(ok=False, tool="READ_WEBPAGE", summary=err, error=err)
        off = max(0, int(start_offset))
        cap = max(500, min(int(max_chars), 12000))
        info = await fetch_webpage_text(target, max_chars=off + cap)
        if not info.get("ok"):
            return ToolResult(ok=False, tool="READ_WEBPAGE", summary=str(info.get("error")), error=info.get("error"))
        full_txt = str(info.get("content") or info.get("text") or "")
        if off > 0 and full_txt:
            sliced = full_txt[off : off + cap]
            info = dict(info)
            if "content" in info:
                info["content"] = sliced
            if "text" in info:
                info["text"] = sliced
            info["start_offset"] = off
            info["chars"] = len(sliced)
        return ToolResult(
            ok=True,
            tool="READ_WEBPAGE",
            summary=f"Read '{info['title']}' ({info['chars']} chars, offset={off}).",
            data=info,
        )

    async def browse_page_tool(url: str = "", result_index: int | None = None, max_chars: int = 7000) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="BROWSE_PAGE", summary="Internet access is required to browse webpages.", error="Offline mode.")
        target, err = _resolve_target_url(url=url, result_index=result_index)
        if not target:
            return ToolResult(ok=False, tool="BROWSE_PAGE", summary=err, error=err)
        from paradox.research.browser import browse_page
        info = await browse_page(target, max_chars=max_chars)
        if not info.get("ok"):
            return ToolResult(ok=False, tool="BROWSE_PAGE", summary=str(info.get("error")), error=info.get("error"))
        return ToolResult(
            ok=True,
            tool="BROWSE_PAGE",
            summary=f"Browsed '{info['title']}' via {info.get('method')} ({info['chars']} chars, {len(info.get('images', []))} image candidate(s)).",
            data=info,
        )

    async def deep_research_tool(topic: str, max_sources: int = 4, max_images: int = 4) -> ToolResult:
        from paradox.research.browser import deep_research_topic
        res = await deep_research_topic(topic, max_sources=int(max_sources), max_images=int(max_images))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="DEEP_RESEARCH", summary=str(res.get("error") or "Research returned no sources."), error=res.get("error"))
        sources = res.get("sources") or []
        imgs = res.get("images") or []
        return ToolResult(
            ok=True,
            tool="DEEP_RESEARCH",
            summary=f"Researched '{topic}' across {len(sources)} website(s) and collected {len(imgs)} validated photo(s).",
            data={
                "topic": topic,
                "sources": [
                    {"title": s["title"], "url": s["url"], "excerpt": s["content"][:900]}
                    for s in sources
                ],
                "images": [{"caption": i["caption"], "path": i["path"], "source_url": i["source_url"]} for i in imgs],
            },
        )

    def _resolve_yt_target(raw_target: str, result_index: int | None = None) -> str:
        cand = (raw_target or "").strip()
        vague = {"", "that", "this", "it", "last", "video", "the video", "this video", "that video"}
        if result_index is not None:
            resolved, _ = _resolve_target_url(url="", result_index=result_index)
            if resolved:
                return resolved
        if cand.lower() in vague and web_state.last_results:
            for item in web_state.last_results:
                u = str(item.get("url") or "")
                if "youtube.com" in u or "youtu.be" in u:
                    return u
            return str(web_state.last_results[0].get("url") or "")
        return cand

    async def youtube_transcript_tool(url_or_id: str = "", video: str = "", language: str = "en") -> ToolResult:
        target_vid = _resolve_yt_target(url_or_id or video)
        if not target_vid:
            return ToolResult(ok=False, tool="YOUTUBE_TRANSCRIPT", summary="Provide a YouTube URL, video ID, or video title.", error="Missing url_or_id/video")
        if not is_online():
            return ToolResult(ok=False, tool="YOUTUBE_TRANSCRIPT", summary="Internet access is required to fetch YouTube transcripts.", error="Offline mode.")
        from paradox.research.youtube import fetch_youtube_transcript
        langs = tuple(dict.fromkeys([language.strip() or "en", "en", "en-IN", "ta"]))
        res = await fetch_youtube_transcript(target_vid, languages=langs)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="YOUTUBE_TRANSCRIPT", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="YOUTUBE_TRANSCRIPT",
            summary=f"Fetched YouTube transcript ({res['segments_count']} segments, {res['char_count']} chars): {res['transcript'][:240]}...",
            data=res,
        )

    async def youtube_watch_tool(
        url_or_id: str = "",
        video: str = "",
        question: str = "",
        result_index: int | None = None,
    ) -> ToolResult:
        target_vid = _resolve_yt_target(url_or_id or video, result_index=result_index)
        if not target_vid:
            return ToolResult(ok=False, tool="YOUTUBE_WATCH", summary="Provide a YouTube URL, video ID, or search first.", error="Missing url_or_id")
        if not is_online():
            return ToolResult(ok=False, tool="YOUTUBE_WATCH", summary="Internet access is required to watch YouTube videos.", error="Offline mode.")
        from paradox.research.youtube import watch_youtube_video

        res = await watch_youtube_video(target_vid, question=question)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="YOUTUBE_WATCH", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="YOUTUBE_WATCH",
            summary=f"Analyzed YouTube video ({res.get('source', 'video')}, {res['char_count']} chars): {res['transcript'][:320]}...",
            data=res,
        )

    async def browser_interact(
        url: str = "",
        result_index: int | None = None,
        actions: Any = None,
        submit: bool = False,
        persistent: bool = False,
        _confirmed: bool = False,
    ) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="BROWSER_INTERACT", summary="Internet access is required for interactive browsing.", error="Offline mode.")
        target, err = _resolve_target_url(url=url, result_index=result_index)
        if not target:
            return ToolResult(ok=False, tool="BROWSER_INTERACT", summary=err, error=err)

        from paradox.research.interactive_browser import (
            actions_require_confirmation,
            interact_browser_page,
            parse_browser_actions,
        )

        parsed_actions = parse_browser_actions(actions)
        if actions_require_confirmation(parsed_actions, submit=bool(submit)) and not _confirmed:
            return ToolResult(
                ok=False,
                tool="BROWSER_INTERACT",
                summary=f"Confirmation required before submitting/clicking sensitive action on {target}.",
                requires_confirmation=True,
                confirmation_prompt=f"Execute interactive browser actions on {target}?",
                data={"url": target, "actions": parsed_actions},
            )

        res = await interact_browser_page(target, actions=parsed_actions, screenshots_dir=screenshots_dir, persistent=bool(persistent))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BROWSER_INTERACT", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="BROWSER_INTERACT",
            summary=f"Interacted with '{res['title']}' ({len(res['actions_executed'])} action(s), {len(res['links'])} link(s) extracted).",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="WEB_SEARCH",
            category="web",
            description="Search the web for current information, tutorials, or articles (requires internet)",
            parameters={"query": "search query", "max_results": "number of results (default 5)"},
            required_params=("query",),
            handler=web_search,
        )
    )
    registry.register(
        ToolSpec(
            name="GOOGLE_SEARCH",
            category="web",
            description="Open a Google search in Chrome and gather top matching links",
            parameters={"query": "search query", "open_browser": "true/false to open Chrome tab (default true)"},
            required_params=("query",),
            handler=google_search,
        )
    )
    registry.register(
        ToolSpec(
            name="YOUTUBE_SEARCH",
            category="web",
            description="Search YouTube in Chrome and list matching video results",
            parameters={"query": "video or tutorial topic", "open_browser": "true/false to open Chrome tab (default true)"},
            required_params=("query",),
            handler=youtube_search,
        )
    )
    registry.register(
        ToolSpec(
            name="OPEN_URL",
            category="web",
            description="Open a website URL or a numbered result from the previous web search (e.g. result_index=2)",
            parameters={"url": "http/https URL", "result_index": "optional 1-based index from recent search results"},
            handler=open_url,
        )
    )
    registry.register(
        ToolSpec(
            name="READ_WEBPAGE",
            category="web",
            description="Fetch and extract readable article text from a URL or previous search result index",
            parameters={"url": "http/https URL", "result_index": "optional 1-based index from recent search results", "max_chars": "max text length"},
            handler=read_webpage,
        )
    )
    registry.register(
        ToolSpec(
            name="BROWSE_PAGE",
            category="web",
            description="Render a JavaScript or static website in headless Chrome and extract full text and images",
            parameters={"url": "http/https URL", "result_index": "optional 1-based index from recent search results", "max_chars": "max text length"},
            handler=browse_page_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="DEEP_RESEARCH",
            category="web",
            description="Search Google/Web, browse multiple websites in headless Chrome, and gather verified topic photos",
            parameters={"topic": "topic to research", "max_sources": "number of websites to browse (default 4)", "max_images": "number of photos to gather (default 4)"},
            required_params=("topic",),
            handler=deep_research_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="YOUTUBE_TRANSCRIPT",
            category="web",
            description="Fetch captions/transcript (with Whisper & Gemini fallback) from a YouTube video URL, ID, or title",
            parameters={"url_or_id": "YouTube video URL, 11-char ID, or title", "video": "alias for url_or_id", "language": "preferred caption language code (default 'en')"},
            required_params=(),
            handler=youtube_transcript_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="YOUTUBE_WATCH",
            category="web",
            description="Watch and understand a YouTube video's actual spoken/visual content (works even without captions, e.g. Tamil/regional videos)",
            parameters={"url_or_id": "YouTube video URL, 11-char ID, or 'that' for the last video", "question": "what to extract or summarize from the video", "result_index": "optional 1-based index from recent search"},
            required_params=(),
            handler=youtube_watch_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="YOUTUBE_PLAY",
            category="web",
            description="Play a song or video directly on YouTube by resolving the top watch URL and opening it in Chrome",
            parameters={"query": "song, video name, or YouTube URL"},
            required_params=("query",),
            handler=youtube_play,
        )
    )
    async def browser_login_session(url: str) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="BROWSER_LOGIN_SESSION", summary="Internet access is required.", error="Offline mode.")
        target, err = _resolve_target_url(url=url)
        if not target:
            return ToolResult(ok=False, tool="BROWSER_LOGIN_SESSION", summary=err, error=err)
        from paradox.research.interactive_browser import interact_browser_page

        res = await interact_browser_page(
            target,
            actions=[{"action": "wait", "ms": 4000}],
            screenshots_dir=screenshots_dir,
            persistent=True,
            headful=True,
        )
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BROWSER_LOGIN_SESSION", summary=str(res.get("error")), error=str(res.get("error")))
        return ToolResult(
            ok=True,
            tool="BROWSER_LOGIN_SESSION",
            summary=f"Opened persistent browser profile on '{res.get('title') or target}'. Subsequent BROWSER_INTERACT(persistent=true) calls will reuse this session.",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="BROWSER_INTERACT",
            category="web",
            description="Open a webpage in Playwright Chromium, perform fill/click/scroll/press actions, extract text/links, and capture a screenshot",
            parameters={
                "url": "http/https URL (or use result_index)",
                "result_index": "optional 1-based index from last search",
                "actions": "optional list of {'action':'fill'|'click'|'press'|'scroll'|'wait', 'selector':'...', 'value':'...', 'text':'...'}",
                "submit": "true/false confirmation flag for form submissions",
                "persistent": "true/false to reuse ~/.paradox/browser_profile logged-in session",
            },
            handler=browser_interact,
        )
    )
    registry.register(
        ToolSpec(
            name="BROWSER_LOGIN_SESSION",
            category="web",
            description="Open a visible persistent Chromium profile (~/.paradox/browser_profile) for login/authenticated workflows, reusable with BROWSER_INTERACT(persistent=true)",
            parameters={"url": "http/https URL to open in persistent session"},
            required_params=("url",),
            handler=browser_login_session,
        )
    )
