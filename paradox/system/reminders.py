"""Natural reminder time parsing and Linux desktop notification scheduler."""

from __future__ import annotations

import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any

_RELATIVE_RE = re.compile(
    r"\b(?:in|after)\s+(\d+(?:\.\d+)?)\s*(sec(?:ond)?s?|min(?:ute)?s?|hours?|hrs?|days?)\b",
    re.IGNORECASE,
)
_CLOCK_RE = re.compile(
    r"\b(?:(today|tomorrow)\s+(?:at\s+)?)?(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.IGNORECASE,
)


def parse_due_time(raw_due: str, now_local: datetime | None = None) -> tuple[str, str]:
    """Parse natural due descriptions into (utc_iso_or_raw, human_label)."""
    text = (raw_due or "").strip()
    if not text:
        return "today", "today"

    local_now = now_local or datetime.now().astimezone()

    # 1) Already ISO-like?
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text[:19], fmt).replace(tzinfo=local_now.tzinfo)
            utc_iso = dt.astimezone(timezone.utc).isoformat()
            return utc_iso, dt.strftime("%Y-%m-%d %I:%M %p")
        except ValueError:
            pass

    try:
        parsed_iso = datetime.fromisoformat(text)
        if parsed_iso.tzinfo is None:
            parsed_iso = parsed_iso.replace(tzinfo=local_now.tzinfo)
        return parsed_iso.astimezone(timezone.utc).isoformat(), text
    except ValueError:
        pass

    # 2) Relative offset ("in 10 minutes", "in 2 hours", "in 30 seconds")
    m_rel = _RELATIVE_RE.search(text)
    if m_rel:
        val = float(m_rel.group(1))
        unit = m_rel.group(2).lower()
        if unit.startswith("sec"):
            delta = timedelta(seconds=val)
        elif unit.startswith("min"):
            delta = timedelta(minutes=val)
        elif unit.startswith(("hour", "hr")):
            delta = timedelta(hours=val)
        else:
            delta = timedelta(days=val)
        target = local_now + delta
        return target.astimezone(timezone.utc).isoformat(), target.strftime("%I:%M %p (%b %d)")

    # 3) Clock time ("at 7 PM", "tomorrow 9:30 am", "19:00")
    m_clk = _CLOCK_RE.search(text)
    if m_clk and (m_clk.group(4) or m_clk.group(3) or "at " in text.lower() or m_clk.group(1)):
        day_word = (m_clk.group(1) or "").lower()
        hour = int(m_clk.group(2))
        minute = int(m_clk.group(3) or 0)
        ampm = (m_clk.group(4) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if day_word == "tomorrow":
                target += timedelta(days=1)
            elif not day_word and target <= local_now:
                target += timedelta(days=1)
            return target.astimezone(timezone.utc).isoformat(), target.strftime("%I:%M %p (%b %d)")

    return text, text


def send_desktop_notification(title: str, body: str) -> bool:
    """Send a native Linux desktop notification using notify-send."""
    bin_path = shutil.which("notify-send")
    if not bin_path:
        return False
    subprocess.run(
        [bin_path, "-u", "normal", "-a", "PARADOX", title, body],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True


def pop_due_reminders(store: Any, *, now_utc: datetime | None = None) -> list[dict[str, Any]]:
    """Find pending reminders whose due_at <= now, mark completed, and notify."""
    if store is None or not hasattr(store, "list_reminders"):
        return []
    now = now_utc or datetime.now(timezone.utc)
    pending = store.list_reminders(status="pending")
    triggered: list[dict[str, Any]] = []

    for rem in pending:
        raw_due = str(rem.get("due_at") or "").strip()
        try:
            due_dt = datetime.fromisoformat(raw_due)
        except ValueError:
            continue
        if due_dt.tzinfo is None:
            due_dt = due_dt.replace(tzinfo=timezone.utc)
        if due_dt <= now:
            store.complete_reminder(rem["id"])
            send_desktop_notification("PARADOX Reminder", rem["title"])
            triggered.append(rem)
    return triggered
