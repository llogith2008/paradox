"""Phase 3B WhatsApp integration (persistent WhatsApp Web bridge + confirmation gate)."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any
from urllib.parse import quote_plus

from paradox.system.telemetry import is_online
from paradox.tools.app_control import AppDiscovery, _launch_desktop_app
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.web_tools import _open_in_browser

_PHONE_CLEAN_RE = re.compile(r"[^\d+]")


def _normalize_phone(raw: str) -> str:
    cleaned = _PHONE_CLEAN_RE.sub("", raw.strip())
    digits = re.sub(r"\D", "", cleaned)
    if 7 <= len(digits) <= 15:
        return digits
    return ""


def register_whatsapp_tools(registry: ToolRegistry, store: Any, wa_bridge: Any = None) -> None:
    """Register WHATSAPP_STATUS, WHATSAPP_OPEN, WHATSAPP_FIND, WHATSAPP_READ, WHATSAPP_SEND."""
    discovery = AppDiscovery()

    def _lookup_memory_contact(query: str) -> list[dict[str, str]]:
        if store is None or not hasattr(store, "list_memories"):
            return []
        q = query.strip().lower()
        contacts = store.list_memories(category="whatsapp_contacts")
        matches: list[dict[str, str]] = []
        for c in contacts:
            if not q or q in c["key"].lower() or q in c["value"].lower():
                matches.append({"name": c["key"], "phone": c["value"]})
        return matches

    async def whatsapp_status() -> ToolResult:
        if wa_bridge is None:
            return ToolResult(ok=False, tool="WHATSAPP_STATUS", summary="WhatsApp Web bridge is not initialized.", error="No bridge.")
        status = await wa_bridge.get_status(connect_if_needed=True)
        st = status.get("state")
        if st == "connected":
            return ToolResult(ok=True, tool="WHATSAPP_STATUS", summary="WhatsApp Web bridge is linked and ready.", data=status)
        if st == "qr_required":
            return ToolResult(
                ok=False,
                tool="WHATSAPP_STATUS",
                summary="WhatsApp Web requires QR code linking. Click WHATSAPP in the HUD top bar and scan the QR code once.",
                error="QR scan required.",
                data=status,
            )
        return ToolResult(
            ok=False,
            tool="WHATSAPP_STATUS",
            summary=f"WhatsApp status: {st} ({status.get('error', '')}).",
            error=status.get("error") or st,
            data=status,
        )

    async def whatsapp_open() -> ToolResult:
        if wa_bridge is not None and is_online():
            st = await wa_bridge.connect()
            if st.get("connected"):
                return ToolResult(ok=True, tool="WHATSAPP_OPEN", summary="WhatsApp Web bridge is connected and ready.", data=st)
            if st.get("state") == "qr_required":
                return ToolResult(
                    ok=True,
                    tool="WHATSAPP_OPEN",
                    summary="WhatsApp Web bridge started — open WHATSAPP in the HUD top bar to scan the QR code.",
                    data=st,
                )

        matches = discovery.find_best("whatsapp")
        if matches:
            ok, detail = _launch_desktop_app(matches[0])
            if ok:
                if store is not None and hasattr(store, "record_app_launch"):
                    store.record_app_launch(matches[0].name)
                return ToolResult(
                    ok=True,
                    tool="WHATSAPP_OPEN",
                    summary=f"Opened WhatsApp Desktop ({matches[0].name}).",
                    data={"app_name": matches[0].name, "detail": detail},
                )
        if not is_online():
            return ToolResult(
                ok=False,
                tool="WHATSAPP_OPEN",
                summary="WhatsApp Desktop could not be launched and internet is offline for WhatsApp Web.",
                error="WhatsApp unavailable offline.",
            )
        ok, msg = _open_in_browser("https://web.whatsapp.com")
        return ToolResult(
            ok=ok,
            tool="WHATSAPP_OPEN",
            summary="Opened WhatsApp Web in browser." if ok else msg,
            error=None if ok else msg,
        )

    async def whatsapp_find(contact: str = "") -> ToolResult:
        if wa_bridge is not None and is_online():
            st = await wa_bridge.get_status(connect_if_needed=True)
            if st.get("connected"):
                res = await wa_bridge.search_contacts(contact, limit=10)
                if res.get("ok"):
                    contacts = res.get("contacts") or []
                    if not contacts:
                        return ToolResult(
                            ok=False,
                            tool="WHATSAPP_FIND",
                            summary=f"No WhatsApp contacts/chats matched '{contact}'.",
                            error="No matching contacts.",
                        )
                    names = ", ".join(c["name"] for c in contacts[:6])
                    return ToolResult(
                        ok=True,
                        tool="WHATSAPP_FIND",
                        summary=f"Found {len(contacts)} WhatsApp contact(s): {names}",
                        data={"contacts": contacts, "source": "whatsapp_web"},
                    )

        saved = _lookup_memory_contact(contact)
        if saved:
            names = ", ".join(f"{c['name']} ({c['phone']})" for c in saved[:5])
            return ToolResult(
                ok=True,
                tool="WHATSAPP_FIND",
                summary=f"Found saved WhatsApp contact(s): {names}",
                data={"contacts": saved, "verified_in_memory": True, "source": "memory"},
            )
        phone = _normalize_phone(contact)
        if phone:
            return ToolResult(
                ok=True,
                tool="WHATSAPP_FIND",
                summary=f"Validated phone number +{phone} for WhatsApp.",
                data={"contacts": [{"name": contact, "phone": phone}], "verified_in_memory": False},
            )
        return ToolResult(
            ok=False,
            tool="WHATSAPP_FIND",
            summary=(
                f"WhatsApp Web is not linked and no saved number matched '{contact}'. "
                "Click WHATSAPP in the HUD top bar to link your WhatsApp once via QR code, or provide a phone number."
            ),
            error="WhatsApp Web not linked / contact unknown.",
        )

    async def whatsapp_read(contact: str = "", limit: int = 10) -> ToolResult:
        if wa_bridge is None:
            return ToolResult(ok=False, tool="WHATSAPP_READ", summary="WhatsApp Web bridge unavailable.", error="No bridge.")
        res = await wa_bridge.read_chat(contact=contact, limit=int(limit))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="WHATSAPP_READ", summary=str(res.get("error")), error=res.get("error"), data=res)
        if res.get("mode") == "recent_chats":
            chats = res.get("chats") or []
            names = ", ".join(c["name"] for c in chats[:6])
            return ToolResult(
                ok=True,
                tool="WHATSAPP_READ",
                summary=f"Retrieved {len(chats)} recent WhatsApp chat(s): {names}",
                data=res,
            )
        msgs = res.get("messages") or []
        return ToolResult(
            ok=True,
            tool="WHATSAPP_READ",
            summary=f"Read {len(msgs)} recent message(s) from '{res.get('contact')}'.",
            data=res,
        )

    async def whatsapp_send(recipient: str, message: str, _confirmed: bool = False) -> ToolResult:
        if not is_online():
            return ToolResult(
                ok=False,
                tool="WHATSAPP_SEND",
                summary="Internet access is required to send WhatsApp messages.",
                error="Offline mode.",
            )

        clean_msg = message.strip()
        if not clean_msg:
            return ToolResult(ok=False, tool="WHATSAPP_SEND", summary="Message text cannot be empty.", error="Empty message.")

        # 1) Try full end-to-end WhatsApp Web bridge if linked
        if wa_bridge is not None:
            st = await wa_bridge.get_status(connect_if_needed=True)
            if st.get("connected"):
                res = await wa_bridge.send_message(
                    recipient=recipient,
                    message=clean_msg,
                    confirmed=_confirmed,
                )
                if res.get("requires_confirmation"):
                    return ToolResult(
                        ok=False,
                        tool="WHATSAPP_SEND",
                        summary=f"Confirmation required before sending WhatsApp message to {res.get('recipient')}.",
                        requires_confirmation=True,
                        confirmation_prompt=res.get("confirmation_prompt"),
                        data=res,
                    )
                if not res.get("ok"):
                    return ToolResult(ok=False, tool="WHATSAPP_SEND", summary=str(res.get("error")), error=res.get("error"))
                return ToolResult(
                    ok=True,
                    tool="WHATSAPP_SEND",
                    summary=f"Sent WhatsApp message to '{res['recipient']}'"
                    + (" and verified it appeared in chat." if res.get("verified_in_chat") else "."),
                    data=res,
                )

        # 2) Fallback when WhatsApp Web bridge isn't linked: use memory/phone + pre-filled URL (still gated!)
        resolved_name = recipient.strip()
        phone = _normalize_phone(resolved_name)
        if not phone:
            saved = _lookup_memory_contact(resolved_name)
            if len(saved) == 1:
                resolved_name = saved[0]["name"]
                phone = _normalize_phone(saved[0]["phone"])
            elif len(saved) > 1:
                options = ", ".join(f"{c['name']} ({c['phone']})" for c in saved[:4])
                return ToolResult(
                    ok=False,
                    tool="WHATSAPP_SEND",
                    summary=f"Multiple saved contacts matched '{recipient}': {options}. Please specify which one.",
                    error="Ambiguous recipient.",
                )

        if not phone:
            return ToolResult(
                ok=False,
                tool="WHATSAPP_SEND",
                summary=(
                    f"WhatsApp Web is not linked yet and '{recipient}' has no saved phone number. "
                    "Click WHATSAPP in the HUD top bar to link via QR code, or provide a phone number."
                ),
                error="Unverified recipient.",
            )

        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="WHATSAPP_SEND",
                summary=f"Confirmation required before preparing WhatsApp message to {resolved_name} (+{phone}).",
                requires_confirmation=True,
                confirmation_prompt=f"Send WhatsApp message to {resolved_name} (+{phone}): \"{clean_msg}\"?",
                data={"recipient": resolved_name, "phone": phone, "message": clean_msg},
            )

        wa_web_url = f"https://web.whatsapp.com/send?phone={phone}&text={quote_plus(clean_msg)}"
        matches = discovery.find_best("whatsapp")
        if matches:
            _launch_desktop_app(matches[0])

        opener = shutil.which("xdg-open") or shutil.which("google-chrome")
        if opener:
            subprocess.Popen(
                [opener, wa_web_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        return ToolResult(
            ok=True,
            tool="WHATSAPP_SEND",
            summary=f"Opened pre-filled WhatsApp chat for {resolved_name} (+{phone}). Link WhatsApp in the HUD for direct sending.",
            data={"recipient": resolved_name, "phone": phone, "message": clean_msg, "url": wa_web_url},
        )

    registry.register(
        ToolSpec(
            name="WHATSAPP_STATUS",
            category="communication",
            description="Check whether the persistent WhatsApp Web bridge is linked or awaiting QR scan",
            parameters={},
            handler=whatsapp_status,
        )
    )
    registry.register(
        ToolSpec(
            name="WHATSAPP_OPEN",
            category="communication",
            description="Connect the WhatsApp Web bridge or open WhatsApp Desktop",
            parameters={},
            handler=whatsapp_open,
        )
    )
    registry.register(
        ToolSpec(
            name="WHATSAPP_FIND",
            category="communication",
            description="Search real WhatsApp contacts/chats (when linked) or saved memory contacts",
            parameters={"contact": "contact name or partial name (leave empty to list top contacts)"},
            handler=whatsapp_find,
        )
    )
    registry.register(
        ToolSpec(
            name="WHATSAPP_READ",
            category="communication",
            description="Read recent WhatsApp chats or recent messages inside a specific contact's chat",
            parameters={"contact": "optional contact name (omit to list recent chats)", "limit": "max chats or messages (default 10)"},
            handler=whatsapp_read,
        )
    )
    async def whatsapp_digest(limit: int = 10) -> ToolResult:
        res = await whatsapp_read(contact="", limit=limit)
        if not res.ok:
            return res
        chats = (res.data or {}).get("chats") or []
        urgent_kw = ("urgent", "call", "asap", "exam", "meeting", "deadline", "otp", "important")
        urgent = [c for c in chats if any(k in str(c).lower() for k in urgent_kw)]
        return ToolResult(
            ok=True,
            tool="WHATSAPP_DIGEST",
            summary=f"WhatsApp digest: {len(urgent)} priority chat(s), {len(chats)} recent chat(s) total.",
            data={"urgent": urgent, "chats": chats},
        )

    registry.register(
        ToolSpec(
            name="WHATSAPP_DIGEST",
            category="communication",
            description="Summarize recent/unread WhatsApp chats grouped by priority",
            parameters={"limit": "max recent chats (default 10)"},
            handler=whatsapp_digest,
        )
    )

    async def whatsapp_monitor_start(interval_minutes: int = 5) -> ToolResult:
        mins = max(1, min(int(interval_minutes or 5), 120))
        if wa_bridge is None:
            return ToolResult(ok=False, tool="WHATSAPP_MONITOR_START", summary="WhatsApp Web bridge is not initialized.", error="No bridge.")
        st = await wa_bridge.get_status(connect_if_needed=True)
        if not st.get("connected"):
            return ToolResult(
                ok=False,
                tool="WHATSAPP_MONITOR_START",
                summary="WhatsApp Web is not linked yet. Click WHATSAPP in the HUD top bar and scan the QR code first.",
                error="Not linked.",
            )
        store.upsert_memory("preferences", "wa_monitor_enabled", "true")
        store.upsert_memory("preferences", "wa_monitor_interval_min", str(mins))
        return ToolResult(
            ok=True,
            tool="WHATSAPP_MONITOR_START",
            summary=f"WhatsApp background monitoring is now ACTIVE (checking every {mins} minute(s) for new messages).",
            data={"enabled": True, "interval_minutes": mins, "whatsapp_connected": True},
        )

    async def whatsapp_monitor_stop() -> ToolResult:
        store.upsert_memory("preferences", "wa_monitor_enabled", "false")
        return ToolResult(
            ok=True,
            tool="WHATSAPP_MONITOR_STOP",
            summary="WhatsApp background monitoring paused.",
            data={"enabled": False},
        )

    registry.register(
        ToolSpec(
            name="WHATSAPP_MONITOR_START",
            category="communication",
            description="Start automatic background monitoring of linked WhatsApp chats every N minutes and notify on new messages",
            parameters={"interval_minutes": "check interval in minutes (default 5)"},
            handler=whatsapp_monitor_start,
        )
    )
    registry.register(
        ToolSpec(
            name="WHATSAPP_MONITOR_STOP",
            category="communication",
            description="Pause automatic background WhatsApp monitoring",
            parameters={},
            handler=whatsapp_monitor_stop,
        )
    )

    registry.register(
        ToolSpec(
            name="WHATSAPP_SEND",
            category="communication",
            description="Validate recipient and send a WhatsApp message (strictly confirmation-gated)",
            parameters={"recipient": "contact name or phone number with country code", "message": "message text"},
            required_params=("recipient", "message"),
            requires_confirmation=True,
            handler=whatsapp_send,
        )
    )
