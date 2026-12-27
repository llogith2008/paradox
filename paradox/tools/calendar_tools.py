"""Calendar sync (.ics local file + optional Google Calendar read-only ICS feed)."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from icalendar import Calendar, Event

from paradox.config import CALENDAR_ICS_PATH
from paradox.system.reminders import parse_due_time, send_desktop_notification
from paradox.system.telemetry import is_online
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_ALERTED_EVENTS: set[str] = set()


def _parse_ics_events(raw_bytes: bytes, source_label: str) -> list[dict[str, Any]]:
    cal = Calendar.from_ical(raw_bytes)
    events: list[dict[str, Any]] = []
    for comp in cal.walk("VEVENT"):
        summary = str(comp.get("SUMMARY") or "(Untitled event)")
        dtstart = comp.get("DTSTART")
        dtend = comp.get("DTEND")
        if dtstart is None:
            continue
        start_val = dtstart.dt
        if not isinstance(start_val, datetime):
            start_dt = datetime(start_val.year, start_val.month, start_val.day, tzinfo=timezone.utc)
        else:
            start_dt = start_val if start_val.tzinfo else start_val.replace(tzinfo=timezone.utc)
        if dtend is not None:
            end_val = dtend.dt
            end_dt = (
                datetime(end_val.year, end_val.month, end_val.day, tzinfo=timezone.utc)
                if not isinstance(end_val, datetime)
                else (end_val if end_val.tzinfo else end_val.replace(tzinfo=timezone.utc))
            )
        else:
            end_dt = start_dt + timedelta(hours=1)
        events.append(
            {
                "uid": str(comp.get("UID") or f"{summary}-{start_dt.isoformat()}"),
                "title": summary,
                "start": start_dt.astimezone(timezone.utc).isoformat(),
                "end": end_dt.astimezone(timezone.utc).isoformat(),
                "location": str(comp.get("LOCATION") or ""),
                "source": source_label,
            }
        )
    return events


def _load_or_init_local_cal(ics_path: Path) -> Calendar:
    if ics_path.is_file():
        return Calendar.from_ical(ics_path.read_bytes())
    cal = Calendar()
    cal.add("prodid", "-//PARADOX Linux Assistant//EN")
    cal.add("version", "2.0")
    return cal


async def get_all_events(ics_path: Path = CALENDAR_ICS_PATH, *, days: int = 7) -> list[dict[str, Any]]:
    """Collect events within the next N days from local calendar.ics and optional CALENDAR_ICS_URL."""
    events: list[dict[str, Any]] = []
    if ics_path.is_file():
        try:
            events.extend(_parse_ics_events(ics_path.read_bytes(), "local"))
        except Exception:
            pass

    feed_url = os.environ.get("CALENDAR_ICS_URL", "").strip()
    if feed_url and is_online():
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(feed_url)
                if resp.status_code == 200:
                    events.extend(_parse_ics_events(resp.content, "remote"))
        except Exception:
            pass

    now = datetime.now(timezone.utc) - timedelta(hours=1)
    cutoff = now + timedelta(days=max(1, min(int(days), 60)))
    filtered = [
        ev for ev in events
        if now <= datetime.fromisoformat(ev["start"]) <= cutoff
    ]
    filtered.sort(key=lambda e: e["start"])
    return filtered


def get_upcoming_calendar_alerts_sync(ics_path: Path = CALENDAR_ICS_PATH) -> list[dict[str, Any]]:
    """Check local calendar.ics for events starting within the next 10 minutes."""
    if not ics_path.is_file():
        return []
    try:
        events = _parse_ics_events(ics_path.read_bytes(), "local")
    except Exception:
        return []
    now = datetime.now(timezone.utc)
    alerts: list[dict[str, Any]] = []
    for ev in events:
        uid = ev["uid"]
        if uid in _ALERTED_EVENTS:
            continue
        start_dt = datetime.fromisoformat(ev["start"])
        delta_sec = (start_dt - now).total_seconds()
        if 0 <= delta_sec <= 600:
            _ALERTED_EVENTS.add(uid)
            send_desktop_notification("PARADOX Calendar Alert", f"Starting soon: {ev['title']}")
            alerts.append(ev)
    return alerts


def register_calendar_tools(registry: ToolRegistry, ics_path: Path = CALENDAR_ICS_PATH) -> None:
    """Register CALENDAR_LIST and confirmation-gated CALENDAR_ADD."""

    async def calendar_list(days: int = 7) -> ToolResult:
        events = await get_all_events(ics_path, days=int(days))
        lines = [f"{e['title']} ({e['start'][:16]})" for e in events[:10]]
        return ToolResult(
            ok=True,
            tool="CALENDAR_LIST",
            summary=f"Found {len(events)} upcoming event(s) in next {days} day(s)" + (f": {', '.join(lines)}." if lines else "."),
            data={"events": events},
        )

    async def calendar_add(
        title: str,
        start_time: str,
        duration_minutes: int = 60,
        location: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        due_iso, human_label = parse_due_time(start_time)
        try:
            start_dt = datetime.fromisoformat(due_iso)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return ToolResult(
                ok=False,
                tool="CALENDAR_ADD",
                summary=f"Could not parse start time '{start_time}'. Use e.g. '2026-12-13 14:00' or 'tomorrow at 10 am'.",
                error="Invalid start_time.",
            )
        end_dt = start_dt + timedelta(minutes=max(5, int(duration_minutes)))

        # Overlap check
        existing = await get_all_events(ics_path, days=30)
        overlaps = [
            e["title"]
            for e in existing
            if datetime.fromisoformat(e["start"]) < end_dt and datetime.fromisoformat(e["end"]) > start_dt
        ]

        if not _confirmed:
            clash_note = f" (NOTE: overlaps with {', '.join(overlaps)})" if overlaps else ""
            return ToolResult(
                ok=False,
                tool="CALENDAR_ADD",
                summary=f"Confirmation required to add calendar event '{title}' at {human_label}{clash_note}.",
                requires_confirmation=True,
                confirmation_prompt=f"Add calendar event '{title}' at {human_label} ({duration_minutes} min){clash_note}?",
                data={"title": title, "start": start_dt.isoformat(), "overlaps": overlaps},
            )

        def _write() -> dict[str, Any]:
            cal = _load_or_init_local_cal(ics_path)
            ev = Event()
            uid = f"{uuid.uuid4().hex}@paradox.local"
            ev.add("uid", uid)
            ev.add("summary", title.strip())
            ev.add("dtstart", start_dt)
            ev.add("dtend", end_dt)
            if location.strip():
                ev.add("location", location.strip())
            cal.add_component(ev)
            ics_path.parent.mkdir(parents=True, exist_ok=True)
            ics_path.write_bytes(cal.to_ical())
            return {"uid": uid, "title": title.strip(), "start": start_dt.isoformat(), "end": end_dt.isoformat()}

        saved = await asyncio.to_thread(_write)
        return ToolResult(
            ok=True,
            tool="CALENDAR_ADD",
            summary=f"Added calendar event '{saved['title']}' at {human_label}.",
            data={"event": saved, "overlaps": overlaps},
        )

    registry.register(
        ToolSpec(
            name="CALENDAR_LIST",
            category="calendar",
            description="List upcoming events from local calendar.ics and optional Google Calendar ICS feed",
            parameters={"days": "number of upcoming days to inspect (default 7)"},
            handler=calendar_list,
        )
    )
    registry.register(
        ToolSpec(
            name="CALENDAR_ADD",
            category="calendar",
            description="Add an event to PARADOX calendar with overlap detection (confirmation-gated)",
            parameters={
                "title": "event title",
                "start_time": "date/time description (e.g. 'tomorrow at 10 am' or '2026-12-13 14:00')",
                "duration_minutes": "duration in minutes (default 60)",
                "location": "optional location",
            },
            required_params=("title", "start_time"),
            requires_confirmation=True,
            handler=calendar_add,
        )
    )
