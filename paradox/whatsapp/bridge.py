"""Persistent Playwright Chrome bridge for WhatsApp Web contacts, reading, and gated sending."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from paradox.config import DATA_DIR, WHATSAPP_PROFILE_DIR
from paradox.research.browser import find_chrome_executable
from paradox.system.telemetry import is_online

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _normalize_digits(raw: str) -> str:
    digits = re.sub(r"\D", "", raw.strip())
    return digits if 7 <= len(digits) <= 15 else ""


class WhatsAppBridge:
    """Manages a persistent Chrome Playwright session for https://web.whatsapp.com."""

    def __init__(
        self,
        *,
        profile_dir: Path = WHATSAPP_PROFILE_DIR,
        qr_path: Path | None = None,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.qr_path = qr_path or (DATA_DIR / "artifacts" / "whatsapp_qr.png")
        self._lock = asyncio.Lock()
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None
        self._last_state: str = "disconnected"  # disconnected | qr_required | connected

    async def close(self) -> None:
        """Close the Playwright browser context cleanly while keeping saved session profile."""
        async with self._lock:
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
            self._page = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._last_state = "disconnected"

    async def _ensure_page(self) -> tuple[bool, str]:
        if not is_online():
            return False, "Internet access is required for WhatsApp Web."
        if self._page is not None:
            try:
                if not self._page.is_closed():
                    return True, ""
            except Exception:
                pass

        chrome = find_chrome_executable()
        if not chrome:
            return False, "Google Chrome / Chromium executable not found."

        from playwright.async_api import async_playwright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        self._context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            executable_path=chrome,
            headless=True,
            user_agent=_UA,
            viewport={"width": 1280, "height": 840},
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        await self._page.goto("https://web.whatsapp.com", wait_until="domcontentloaded", timeout=25000)
        return True, ""

    async def _detect_login_state(self) -> dict[str, Any]:
        if self._page is None or self._page.is_closed():
            self._last_state = "disconnected"
            return {"state": "disconnected", "connected": False, "qr_data_url": None}

        page = self._page
        # Wait briefly for either chat pane (ARIA grid or legacy #pane-side) or QR canvas to render
        for _ in range(12):
            has_aria_grid = await page.get_by_role("grid", name=re.compile("chat list", re.I)).count()
            has_pane = has_aria_grid or await page.locator("#pane-side, [aria-label='Chat list']").count()
            if has_pane > 0:
                self._last_state = "connected"
                return {"state": "connected", "connected": True, "qr_data_url": None}

            qr_loc = page.locator("canvas[aria-label*='Scan'], [data-testid='qrcode'] canvas, div[data-ref] canvas")
            if await qr_loc.count() > 0:
                try:
                    png = await qr_loc.first.screenshot()
                except Exception:
                    png = await page.screenshot()
                self.qr_path.parent.mkdir(parents=True, exist_ok=True)
                self.qr_path.write_bytes(png)
                b64 = base64.b64encode(png).decode("ascii")
                self._last_state = "qr_required"
                return {
                    "state": "qr_required",
                    "connected": False,
                    "qr_data_url": f"data:image/png;base64,{b64}",
                    "qr_path": str(self.qr_path),
                }
            await asyncio.sleep(0.5)

        return {"state": "loading", "connected": False, "qr_data_url": None}

    async def get_status(self, *, connect_if_needed: bool = False) -> dict[str, Any]:
        """Return live WhatsApp Web session status (optionally starting the bridge)."""
        async with self._lock:
            if connect_if_needed and self._page is None:
                ok, err = await self._ensure_page()
                if not ok:
                    return {"state": "error", "connected": False, "error": err, "qr_data_url": None}
            if self._page is None:
                return {"state": "disconnected", "connected": False, "qr_data_url": None}
            return await self._detect_login_state()

    async def connect(self) -> dict[str, Any]:
        """Start/attach the persistent WhatsApp Web session and return link status or QR."""
        async with self._lock:
            ok, err = await self._ensure_page()
            if not ok:
                return {"state": "error", "connected": False, "error": err, "qr_data_url": None}
            return await self._detect_login_state()

    async def _dismiss_overlays(self) -> None:
        """Dismiss WhatsApp Web welcome/changelog dialogs if present."""
        if self._page is None:
            return
        try:
            overlay = self._page.locator("[data-wds-dialog-overlay='true']")
            if await overlay.count() > 0:
                for label in ("Continue", "OK", "Got it", "Close"):
                    btn = overlay.locator("button").filter(has_text=re.compile(f"^{label}$", re.I))
                    if await btn.count() > 0:
                        await btn.first.click()
                        await asyncio.sleep(0.4)
                        return
                await self._page.keyboard.press("Escape")
                await asyncio.sleep(0.3)
        except Exception:
            pass

    async def _get_search_box(self) -> Any:
        page = self._page
        # ARIA-first lookup resilient to WhatsApp Web CSS/data-tab changes
        try:
            aria_box = page.get_by_role("textbox", name=re.compile(r"search", re.I))
            if await aria_box.count() > 0:
                return aria_box.first
        except Exception:
            pass
        for sel in (
            "#side input[data-tab='3']",
            "#side input[role='textbox']",
            "input[aria-label*='Search']",
            "#side div[contenteditable='true']",
            "div[contenteditable='true'][data-tab='3']",
            "[aria-label*='Search input']",
        ):
            loc = page.locator(sel)
            if await loc.count() > 0:
                return loc.first
        return None

    async def _set_search_query(self, box: Any, query: str) -> None:
        await self._dismiss_overlays()
        await box.click()
        tag = await box.evaluate("el => el.tagName")
        if tag == "INPUT":
            await box.fill(query)
        else:
            await self._page.keyboard.press("Control+a")
            await self._page.keyboard.press("Backspace")
            if query:
                await self._page.keyboard.type(query, delay=25)

    async def _clear_search(self) -> None:
        box = await self._get_search_box()
        if box is None:
            return
        try:
            tag = await box.evaluate("el => el.tagName")
            if tag == "INPUT":
                await box.fill("")
            else:
                await box.click()
                await self._page.keyboard.press("Control+a")
                await self._page.keyboard.press("Backspace")
            await self._page.keyboard.press("Escape")
        except Exception:
            pass

    async def search_contacts(self, query: str = "", limit: int = 10) -> dict[str, Any]:
        """Search real WhatsApp Web chats/contacts via the left pane."""
        async with self._lock:
            ok, err = await self._ensure_page()
            if not ok:
                return {"ok": False, "error": err, "contacts": []}
            status = await self._detect_login_state()
            if not status.get("connected"):
                return {
                    "ok": False,
                    "error": "WhatsApp Web is not linked yet. Open WHATSAPP in the HUD and scan the QR code once.",
                    "status": status,
                    "contacts": [],
                }

            page = self._page
            await self._dismiss_overlays()
            clean_q = query.strip()
            if clean_q:
                box = await self._get_search_box()
                if box is None:
                    return {"ok": False, "error": "Could not locate WhatsApp search input.", "contacts": []}
                await self._set_search_query(box, clean_q)
                await asyncio.sleep(0.9)

            items = await page.evaluate(
                """(maxItems) => {
                    const out = [];
                    const seen = new Set();
                    const rows = document.querySelectorAll('#pane-side [role="listitem"], #pane-side [role="row"]');
                    for (const row of rows) {
                        const titleEl = row.querySelector('span[title]');
                        const name = titleEl ? titleEl.getAttribute('title').trim() : '';
                        if (!name || seen.has(name)) continue;
                        seen.add(name);
                        const textLines = (row.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                        const preview = textLines.slice(1).join(' · ').slice(0, 140);
                        out.push({ name, preview });
                        if (out.length >= maxItems) break;
                    }
                    return out;
                }""",
                max(1, min(int(limit), 20)),
            )

            if clean_q:
                await self._clear_search()

            return {"ok": True, "contacts": items, "query": clean_q}

    async def read_chat(self, contact: str = "", limit: int = 10) -> dict[str, Any]:
        """Read recent chats list (if contact empty) or messages from a specific contact chat."""
        async with self._lock:
            ok, err = await self._ensure_page()
            if not ok:
                return {"ok": False, "error": err}
            status = await self._detect_login_state()
            if not status.get("connected"):
                return {
                    "ok": False,
                    "error": "WhatsApp Web is not linked yet. Open WHATSAPP in the HUD and scan the QR code.",
                    "status": status,
                }

            page = self._page
            await self._dismiss_overlays()
            clean_contact = contact.strip()
            if not clean_contact:
                chats = await page.evaluate(
                    """(maxItems) => {
                        const out = [];
                        const rows = document.querySelectorAll('#pane-side [role="listitem"], #pane-side [role="row"]');
                        for (const row of rows) {
                            const titleEl = row.querySelector('span[title]');
                            const name = titleEl ? titleEl.getAttribute('title').trim() : '';
                            if (!name) continue;
                            const lines = (row.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                            out.push({ name, preview: lines.slice(1).join(' · ').slice(0, 140) });
                            if (out.length >= maxItems) break;
                        }
                        return out;
                    }""",
                    max(1, min(int(limit), 15)),
                )
                return {"ok": True, "mode": "recent_chats", "chats": chats}

            # Search and open the requested contact chat
            box = await self._get_search_box()
            if box is None:
                return {"ok": False, "error": "WhatsApp search input not found."}
            await self._set_search_query(box, clean_contact)
            await asyncio.sleep(0.9)

            target_loc = page.locator("#pane-side span[title]").filter(has_text=re.compile(re.escape(clean_contact), re.I))
            if await target_loc.count() == 0:
                await self._clear_search()
                return {"ok": False, "error": f"No WhatsApp chat matched '{clean_contact}'."}

            matched_name = await target_loc.first.get_attribute("title") or clean_contact
            await target_loc.first.click()
            await asyncio.sleep(0.7)
            await self._clear_search()

            messages = await page.evaluate(
                """(maxMsgs) => {
                    const out = [];
                    const legacy = document.querySelectorAll('#main div.message-in, #main div.message-out');
                    if (legacy.length > 0) {
                        for (const b of Array.from(legacy).slice(-maxMsgs)) {
                            const direction = b.classList.contains('message-out') ? 'me' : 'them';
                            const txtEl = b.querySelector('span.selectable-text, .copyable-text');
                            const text = txtEl ? txtEl.innerText.trim() : '';
                            if (text) out.push({ from: direction, text });
                        }
                        return out;
                    }
                    const rows = document.querySelectorAll('#main [role="row"]');
                    for (const row of Array.from(rows).slice(-maxMsgs)) {
                        if (row.closest('footer')) continue;
                        const txtEl = row.querySelector('span.selectable-text');
                        const text = txtEl ? txtEl.innerText.trim() : '';
                        if (!text) continue;
                        const isOut = Boolean(row.querySelector('[data-icon*="check"], [aria-label*="Read"], [aria-label*="Delivered"], [aria-label*="Sent"]'));
                        out.push({ from: isOut ? 'me' : 'them', text });
                    }
                    return out;
                }""",
                max(1, min(int(limit), 25)),
            )
            return {
                "ok": True,
                "mode": "chat_messages",
                "contact": matched_name,
                "messages": messages,
            }

    async def send_message(
        self,
        *,
        recipient: str,
        message: str,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Validate recipient and send a WhatsApp Web message only after confirmation."""
        clean_msg = message.strip()
        clean_rec = recipient.strip()
        if not clean_rec or not clean_msg:
            return {"ok": False, "error": "Recipient and message cannot be empty."}

        async with self._lock:
            ok, err = await self._ensure_page()
            if not ok:
                return {"ok": False, "error": err}
            status = await self._detect_login_state()
            if not status.get("connected"):
                return {
                    "ok": False,
                    "error": "WhatsApp Web is not linked yet. Open WHATSAPP in the HUD and scan the QR code.",
                    "status": status,
                }

            page = self._page
            await self._dismiss_overlays()
            digits = _normalize_digits(clean_rec)
            matched_name = clean_rec

            if not digits:
                # Resolve exact contact in WhatsApp Web search
                box = await self._get_search_box()
                if box is None:
                    return {"ok": False, "error": "WhatsApp search input not found."}
                await self._set_search_query(box, clean_rec)
                await asyncio.sleep(0.9)

                candidates = await page.evaluate(
                    """() => {
                        const out = [];
                        const rows = document.querySelectorAll('#pane-side span[title]');
                        for (const el of rows) {
                            const t = (el.getAttribute('title') || '').trim();
                            if (t && !out.includes(t)) out.push(t);
                            if (out.length >= 6) break;
                        }
                        return out;
                    }"""
                )
                exact = [c for c in candidates if c.lower() == clean_rec.lower()]
                partial = [c for c in candidates if clean_rec.lower() in c.lower()]
                chosen_list = exact or partial
                if not chosen_list:
                    await self._clear_search()
                    return {"ok": False, "error": f"No WhatsApp contact matched '{clean_rec}'."}
                if len(chosen_list) > 1 and not exact:
                    await self._clear_search()
                    return {
                        "ok": False,
                        "error": f"Multiple contacts matched '{clean_rec}': {', '.join(chosen_list)}. Please be more specific.",
                    }
                matched_name = chosen_list[0]

            if not confirmed:
                if not digits:
                    await self._clear_search()
                return {
                    "ok": False,
                    "requires_confirmation": True,
                    "recipient": matched_name,
                    "confirmation_prompt": f"Send WhatsApp message to '{matched_name}': \"{clean_msg}\"?",
                }

            # Confirmed execution: open exact chat & send
            if digits:
                await page.goto(
                    f"https://web.whatsapp.com/send?phone={digits}&text={quote_plus(clean_msg)}",
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                await asyncio.sleep(2.5)
            else:
                target_loc = page.locator("#pane-side span[title]").filter(has_text=re.compile(f"^{re.escape(matched_name)}$"))
                if await target_loc.count() == 0:
                    target_loc = page.locator("#pane-side span[title]").filter(has_text=re.compile(re.escape(matched_name), re.I))
                if await target_loc.count() == 0:
                    await self._clear_search()
                    return {"ok": False, "error": f"Could not select '{matched_name}' in WhatsApp chat list."}
                await target_loc.first.click()
                await asyncio.sleep(0.6)
                await self._clear_search()

                # Verify chat header matches intended recipient
                header_text = await page.locator("#main header").inner_text()
                if matched_name.lower() not in header_text.lower():
                    return {
                        "ok": False,
                        "error": f"Safety check failed: active chat header did not match '{matched_name}'.",
                    }

            compose = page.locator("#main footer").get_by_role("textbox")
            if await compose.count() == 0:
                compose = page.locator("#main footer div[contenteditable='true']")
            if await compose.count() == 0:
                return {"ok": False, "error": "Could not find WhatsApp message compose box."}

            await compose.last.click()
            if not digits:
                await page.keyboard.type(clean_msg, delay=15)
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.8)

            # Verify outgoing message appears in chat
            sent_verified = await page.evaluate(
                """(expected) => {
                    const prefix = expected.slice(0, 30);
                    const legacy = document.querySelectorAll('#main div.message-out span.selectable-text');
                    if (legacy.length) {
                        return (legacy[legacy.length - 1].innerText || '').includes(prefix);
                    }
                    const spans = Array.from(document.querySelectorAll('#main span.selectable-text')).filter(el => !el.closest('footer'));
                    return spans.slice(-3).some(el => (el.innerText || '').includes(prefix));
                }""",
                clean_msg,
            )
            return {
                "ok": True,
                "recipient": matched_name,
                "message": clean_msg,
                "verified_in_chat": bool(sent_verified),
            }
