"""Phase 4 Email integration (IMAP read/search + confirmation-gated SMTP send)."""

from __future__ import annotations

import asyncio
import email
import imaplib
import os
import re
import smtplib
import ssl
from email.header import decode_header
from email.message import EmailMessage
from typing import Any

from paradox.system.telemetry import is_online
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _decode_mime(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    out: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


def _extract_plain_body(msg: email.message.Message, max_chars: int = 500) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or ""):
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace").strip()[:max_chars]
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", errors="replace").strip()[:max_chars]


def _get_email_config() -> dict[str, str]:
    return {
        "address": os.environ.get("EMAIL_ADDRESS", "").strip(),
        "password": os.environ.get("EMAIL_APP_PASSWORD", "").strip(),
        "imap_host": os.environ.get("EMAIL_IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com",
        "smtp_host": os.environ.get("EMAIL_SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com",
    }


def _fetch_emails_sync(*, limit: int = 5, unread_only: bool = False, query: str = "") -> dict[str, Any]:
    cfg = _get_email_config()
    if not cfg["address"] or not cfg["password"]:
        return {
            "ok": False,
            "error": "Email credentials not configured. Add EMAIL_ADDRESS and EMAIL_APP_PASSWORD to ~/.paradox/.env.",
        }

    ctx = ssl.create_default_context()
    with imaplib.IMAP4_SSL(cfg["imap_host"], 993, ssl_context=ctx) as imap:
        imap.login(cfg["address"], cfg["password"])
        imap.select("INBOX", readonly=True)
        criteria = "UNSEEN" if unread_only else "ALL"
        if query.strip():
            safe_q = query.replace('"', "")
            criteria = f'(OR SUBJECT "{safe_q}" FROM "{safe_q}")'
        status, data = imap.search(None, criteria)
        if status != "OK":
            return {"ok": False, "error": "IMAP search failed."}
        ids = data[0].split()
        selected = ids[-max(1, min(int(limit), 15)):]
        items: list[dict[str, str]] = []
        for msg_id in reversed(selected):
            st, msg_data = imap.fetch(msg_id, "(RFC822)")
            if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            items.append(
                {
                    "from": _decode_mime(msg.get("From")),
                    "subject": _decode_mime(msg.get("Subject")) or "(No subject)",
                    "date": _decode_mime(msg.get("Date")),
                    "snippet": _extract_plain_body(msg, max_chars=400),
                }
            )
        return {"ok": True, "emails": items, "total_matched": len(ids)}


def _send_email_sync(*, to_addr: str, subject: str, body: str) -> dict[str, Any]:
    cfg = _get_email_config()
    if not cfg["address"] or not cfg["password"]:
        return {"ok": False, "error": "Email credentials not configured in ~/.paradox/.env."}

    msg = EmailMessage()
    msg["From"] = cfg["address"]
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)

    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(cfg["smtp_host"], 465, context=ctx, timeout=15) as smtp:
        smtp.login(cfg["address"], cfg["password"])
        smtp.send_message(msg)
    return {"ok": True, "to": to_addr, "subject": subject}


def _verify_email_connection_sync() -> dict[str, Any]:
    """Verify live IMAP login using the currently configured credentials."""
    cfg = _get_email_config()
    if not cfg["address"] or not cfg["password"]:
        return {
            "ok": False,
            "error": "Both EMAIL_ADDRESS and EMAIL_APP_PASSWORD are required to verify IMAP login.",
        }
    ctx = ssl.create_default_context()
    try:
        with imaplib.IMAP4_SSL(cfg["imap_host"], 993, ssl_context=ctx, timeout=12) as imap:
            imap.login(cfg["address"], cfg["password"])
            imap.select("INBOX", readonly=True)
        return {"ok": True, "address": cfg["address"], "imap_host": cfg["imap_host"]}
    except Exception as exc:
        return {"ok": False, "address": cfg["address"], "imap_host": cfg["imap_host"], "error": str(exc)}


def register_email_tools(registry: ToolRegistry) -> None:
    """Register EMAIL_READ, EMAIL_SEARCH, and confirmation-gated EMAIL_SEND."""

    async def email_read(limit: int = 5, unread_only: bool = False) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="EMAIL_READ", summary="Internet access is required to read emails.", error="Offline mode.")
        res = await asyncio.to_thread(_fetch_emails_sync, limit=int(limit), unread_only=bool(unread_only))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="EMAIL_READ", summary=str(res.get("error")), error=res.get("error"))
        emails = res.get("emails") or []
        return ToolResult(
            ok=True,
            tool="EMAIL_READ",
            summary=f"Retrieved {len(emails)} email(s) from INBOX.",
            data=res,
        )

    async def email_search(query: str, limit: int = 5) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="EMAIL_SEARCH", summary="Internet access is required to search emails.", error="Offline mode.")
        res = await asyncio.to_thread(_fetch_emails_sync, limit=int(limit), query=query)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="EMAIL_SEARCH", summary=str(res.get("error")), error=res.get("error"))
        emails = res.get("emails") or []
        return ToolResult(
            ok=True,
            tool="EMAIL_SEARCH",
            summary=f"Found {len(emails)} email(s) matching '{query}'.",
            data=res,
        )

    async def email_send(to: str, subject: str, body: str, _confirmed: bool = False) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="EMAIL_SEND", summary="Internet access is required to send emails.", error="Offline mode.")
        clean_to = to.strip()
        if not _EMAIL_RE.match(clean_to):
            return ToolResult(ok=False, tool="EMAIL_SEND", summary=f"Invalid recipient email address: '{to}'.", error="Invalid email.")
        if not subject.strip() or not body.strip():
            return ToolResult(ok=False, tool="EMAIL_SEND", summary="Subject and body cannot be empty.", error="Empty content.")

        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="EMAIL_SEND",
                summary=f"Confirmation required before sending email to {clean_to}.",
                requires_confirmation=True,
                confirmation_prompt=f"Send email to {clean_to} | Subject: \"{subject.strip()}\" | Body: \"{body.strip()[:120]}\"?",
                data={"to": clean_to, "subject": subject.strip()},
            )

        res = await asyncio.to_thread(_send_email_sync, to_addr=clean_to, subject=subject.strip(), body=body.strip())
        if not res.get("ok"):
            return ToolResult(ok=False, tool="EMAIL_SEND", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(ok=True, tool="EMAIL_SEND", summary=f"Sent email to {clean_to} ('{subject.strip()}').", data=res)

    async def email_digest(limit: int = 8) -> ToolResult:
        if not is_online():
            return ToolResult(ok=False, tool="EMAIL_DIGEST", summary="Internet access is required to read emails.", error="Offline mode.")
        res = await asyncio.to_thread(_fetch_emails_sync, limit=max(1, min(int(limit), 20)), unread_only=True)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="EMAIL_DIGEST", summary=str(res.get("error")), error=res.get("error"))
        emails = res.get("emails") or []
        urgent_kw = ("urgent", "deadline", "otp", "interview", "exam", "invoice", "alert", "action required")
        urgent = [e for e in emails if any(k in (str(e.get("subject", "")) + " " + str(e.get("snippet", ""))).lower() for k in urgent_kw)]
        general = [e for e in emails if e not in urgent]
        return ToolResult(
            ok=True,
            tool="EMAIL_DIGEST",
            summary=f"Unread digest: {len(urgent)} urgent/priority, {len(general)} general ({len(emails)} total).",
            data={"urgent": urgent, "general": general},
        )

    registry.register(
        ToolSpec(
            name="EMAIL_DIGEST",
            category="communication",
            description="Summarize unread inbox emails grouped into urgent/priority vs. general",
            parameters={"limit": "max unread emails to scan (default 8)"},
            handler=email_digest,
        )
    )

    registry.register(
        ToolSpec(
            name="EMAIL_READ",
            category="communication",
            description="Read recent or unread inbox email summaries via configured IMAP",
            parameters={"limit": "number of emails (default 5)", "unread_only": "true/false"},
            handler=email_read,
        )
    )
    registry.register(
        ToolSpec(
            name="EMAIL_SEARCH",
            category="communication",
            description="Search inbox emails by sender or subject keyword",
            parameters={"query": "search keyword", "limit": "max results (default 5)"},
            required_params=("query",),
            handler=email_search,
        )
    )
    registry.register(
        ToolSpec(
            name="EMAIL_SEND",
            category="communication",
            description="Send an email via configured SMTP (strictly confirmation-gated)",
            parameters={"to": "recipient email address", "subject": "email subject", "body": "plain-text body"},
            required_params=("to", "subject", "body"),
            requires_confirmation=True,
            handler=email_send,
        )
    )
