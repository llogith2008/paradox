"""Interactive Playwright browser copilot with SSRF validation and visual capture."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from paradox.config import SCREENSHOTS_DIR
from paradox.research.url_safety import is_safe_public_url as validate_public_url

_SENSITIVE_INTERACT_RE = re.compile(
    r"\b(submit|pay|purchase|checkout|buy|order|delete|remove|send|post|confirm|login|sign\s*in)\b",
    re.IGNORECASE,
)


def parse_browser_actions(raw_actions: Any) -> list[dict[str, Any]]:
    if not raw_actions:
        return []
    if isinstance(raw_actions, str):
        try:
            raw_actions = json.loads(raw_actions)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw_actions, list):
        return []
    return [dict(a) for a in raw_actions if isinstance(a, dict) and a.get("action")][:10]


def actions_require_confirmation(actions: list[dict[str, Any]], submit: bool = False) -> bool:
    if submit:
        return True
    for step in actions:
        act = str(step.get("action") or "").lower()
        target = f"{step.get('selector', '')} {step.get('text', '')} {step.get('name', '')} {step.get('value', '')}"
        if act in {"submit"} or _SENSITIVE_INTERACT_RE.search(target):
            return True
    return False


async def inspect_page_elements(page: Any, max_elements: int = 80) -> list[dict[str, Any]]:
    """Assign stable data-paradox-id markers to visible interactive DOM elements and return compact metadata."""
    try:
        elems = await page.evaluate(
            """(cap) => {
                const sel = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="textbox"], [role="menuitem"], [role="tab"], [contenteditable="true"]';
                const nodes = Array.from(document.querySelectorAll(sel));
                const out = [];
                let idx = 0;
                for (const el of nodes) {
                    if (out.length >= cap) break;
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    idx += 1;
                    const jid = 'j' + idx;
                    el.setAttribute('data-paradox-id', jid);
                    const role = el.getAttribute('role') || el.tagName.toLowerCase();
                    const label = (
                        el.getAttribute('aria-label') ||
                        el.getAttribute('placeholder') ||
                        el.innerText ||
                        el.getAttribute('name') ||
                        ''
                    ).trim().replace(/\\s+/g, ' ').slice(0, 70);
                    out.push({
                        id: jid,
                        role,
                        name: label,
                        type: el.getAttribute('type') || '',
                    });
                }
                return out;
            }""",
            max_elements,
        )
        return list(elems or [])
    except Exception:
        return []


async def interact_browser_page(
    url: str,
    *,
    actions: list[dict[str, Any]] | None = None,
    screenshots_dir: Path = SCREENSHOTS_DIR,
    max_chars: int = 5000,
    cdp_url: str = "",
    persistent: bool = False,
    headful: bool = False,
    profile_dir: Path | None = None,
) -> dict[str, Any]:
    """Open a validated public webpage in Playwright Chromium (or live Chrome CDP), execute grounded actions & screenshot."""
    ok_url, err = validate_public_url(url)
    if not ok_url:
        return {"ok": False, "error": err or "Invalid URL"}

    try:
        from playwright.async_api import async_playwright
    except Exception as exc:
        return {"ok": False, "error": f"Playwright is unavailable: {exc}"}

    executed: list[str] = []
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    shot_name = f"browser_{time.strftime('%Y%m%d_%H%M%S')}.png"
    shot_path = screenshots_dir / shot_name

    from paradox.research.browser import find_chrome_executable
    chrome_exe = find_chrome_executable()
    launch_kw: dict[str, Any] = {"headless": not headful, "args": ["--no-sandbox", "--disable-gpu"]}
    if chrome_exe:
        launch_kw["executable_path"] = chrome_exe

    async with async_playwright() as p:
        attached_cdp = False
        persistent_ctx = None
        browser = None
        if persistent:
            prof = profile_dir or (Path.home() / ".paradox" / "browser_profile")
            prof.mkdir(parents=True, exist_ok=True)
            persistent_ctx = await p.chromium.launch_persistent_context(
                str(prof),
                viewport={"width": 1280, "height": 820},
                **launch_kw,
            )
            page = persistent_ctx.pages[0] if persistent_ctx.pages else await persistent_ctx.new_page()
        elif cdp_url:
            try:
                browser = await p.chromium.connect_over_cdp(cdp_url)
                attached_cdp = True
            except Exception:
                browser = await p.chromium.launch(**launch_kw)
        else:
            browser = await p.chromium.launch(**launch_kw)
        try:
            if not persistent:
                if attached_cdp and browser is not None and browser.contexts:
                    page = await browser.contexts[0].new_page()
                elif browser is not None:
                    page = await browser.new_page(viewport={"width": 1280, "height": 820})
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_timeout(700)
            await inspect_page_elements(page)

            for step in actions or []:
                act = str(step.get("action") or "").strip().lower()
                tid = str(step.get("target_id") or "").strip()
                role = str(step.get("role") or "").strip()
                rname = str(step.get("name") or "").strip()
                sel = f'[data-paradox-id="{tid}"]' if tid else str(step.get("selector") or "").strip()
                txt = str(step.get("text") or "").strip()
                val = str(step.get("value") or "")
                loc = (
                    page.locator(sel).first
                    if sel
                    else (page.get_by_role(role, name=re.compile(re.escape(rname), re.I)).first if role and rname else None)
                )
                if act == "fill" and loc is not None:
                    await loc.fill(val, timeout=6000)
                    executed.append(f"fill({tid or sel or rname})")
                elif act == "click":
                    if loc is not None:
                        await loc.click(timeout=6000)
                        executed.append(f"click({tid or sel or rname})")
                    elif txt:
                        await page.get_by_text(txt, exact=False).first.click(timeout=6000)
                        executed.append(f"click_text({txt})")
                elif act == "hover" and loc is not None:
                    await loc.hover(timeout=6000)
                    executed.append(f"hover({tid or sel or rname})")
                elif act == "select" and loc is not None:
                    await loc.select_option(val, timeout=6000)
                    executed.append(f"select({tid or sel or rname}, {val})")
                elif act == "press" and loc is not None:
                    await loc.press(val or "Enter", timeout=6000)
                    executed.append(f"press({tid or sel or rname}, {val or 'Enter'})")
                elif act == "back":
                    await page.go_back(timeout=8000)
                    executed.append("back()")
                elif act == "scroll":
                    px = int(step.get("pixels") or 600)
                    await page.evaluate(f"window.scrollBy(0, {px})")
                    executed.append(f"scroll({px})")
                elif act == "wait":
                    ms = max(100, min(int(step.get("ms") or 600), 4000))
                    await page.wait_for_timeout(ms)
                    executed.append(f"wait({ms}ms)")

            await page.wait_for_timeout(450)
            elements = await inspect_page_elements(page)
            title = (await page.title()) or url
            body_text = await page.evaluate("() => (document.body ? document.body.innerText : '')")
            links = await page.evaluate(
                """() => Array.from(document.querySelectorAll('a[href]')).slice(0, 12).map(a => ({
                    text: (a.innerText || '').trim().slice(0, 80),
                    href: a.href
                })).filter(x => x.text && x.href.startsWith('http'))"""
            )
            await page.screenshot(path=str(shot_path), full_page=False)
            return {
                "ok": True,
                "url": page.url,
                "title": title,
                "actions_executed": executed,
                "elements": elements[:40],
                "content": (body_text or "").strip()[:max_chars],
                "links": links,
                "screenshot_path": str(shot_path),
                "artifact_url": f"/api/vision/artifact/screenshots/{shot_name}",
            }
        except Exception as exc:
            return {"ok": False, "error": f"Browser interaction failed: {exc}"}
        finally:
            if attached_cdp:
                try:
                    await page.close()
                except Exception:
                    pass
            if persistent_ctx is not None:
                await persistent_ctx.close()
            elif browser is not None:
                await browser.close()
