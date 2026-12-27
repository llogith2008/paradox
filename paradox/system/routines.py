"""Proactive daily routines and low-battery/disk/calendar alert checks."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from paradox.system.reminders import send_desktop_notification
from paradox.system.telemetry import collect_telemetry

_LAST_ALERT_AT: dict[str, float] = {}


_ICAL_DAY_MAP = {"mo": 0, "tu": 1, "we": 2, "th": 3, "fr": 4, "sa": 5, "su": 6}


def _matches_day(days_spec: str, now_local: datetime) -> bool:
    spec = (days_spec or "daily").strip().lower()
    if "freq=" in spec or "byday=" in spec:
        parts = {}
        for item in spec.replace("rrule:", "").split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                parts[k.strip()] = v.strip()
        byday = parts.get("byday", "")
        if byday:
            allowed = {_ICAL_DAY_MAP[d.strip()[:2]] for d in byday.split(",") if d.strip()[:2] in _ICAL_DAY_MAP}
            if allowed:
                return now_local.weekday() in allowed
        freq = parts.get("freq", "")
        if freq in {"daily", "weekly"}:
            return True
    if spec in {"daily", "every day", "everyday", "all"}:
        return True
    wd = now_local.weekday()  # 0=Mon..6=Sun
    if spec in {"weekdays", "weekday", "mon-fri"}:
        return wd < 5
    if spec in {"weekends", "weekend", "sat-sun"}:
        return wd >= 5
    day_abbr = now_local.strftime("%a").lower()
    return day_abbr in spec


def pop_due_routines(store: Any, *, now_local: datetime | None = None) -> list[dict[str, Any]]:
    """Find enabled scheduled routines due now (not yet triggered today) and mark run date."""
    if store is None or not hasattr(store, "list_routines"):
        return []
    now = now_local or datetime.now().astimezone()
    today_str = now.strftime("%Y-%m-%d")
    current_hhmm = now.strftime("%H:%M")
    due: list[dict[str, Any]] = []

    for r in store.list_routines(enabled_only=True):
        if r.get("last_run_date") == today_str:
            continue
        if not _matches_day(r.get("days", "daily"), now):
            continue
        if r.get("time_hhmm", "99:99") <= current_hhmm:
            store.mark_routine_run(r["name"], today_str)
            send_desktop_notification("PARADOX Routine", f"Running '{r['name']}': {r['task_prompt'][:90]}")
            due.append(r)
    return due


def check_system_alerts(*, cooldown_sec: int = 1800, now_ts: float | None = None) -> list[dict[str, Any]]:
    """Check critical battery (<15% on battery) or low disk (<5 GB) with cooldown suppression."""
    tel = collect_telemetry()
    ts = now_ts if now_ts is not None else time.time()
    alerts: list[dict[str, Any]] = []

    batt_info = tel.get("battery") or {}
    batt = batt_info.get("percent")
    plugged = batt_info.get("plugged")
    if batt is not None and plugged is False and batt <= 15:
        if ts - _LAST_ALERT_AT.get("low_battery", 0.0) >= cooldown_sec:
            _LAST_ALERT_AT["low_battery"] = ts
            msg = f"Laptop battery is low ({batt}%). Consider plugging in your charger."
            send_desktop_notification("PARADOX Power Alert", msg)
            alerts.append({"kind": "low_battery", "title": "Low Battery", "message": msg})

    disk_free = tel.get("disk_free_gb")
    if disk_free is not None and disk_free <= 5.0:
        if ts - _LAST_ALERT_AT.get("low_disk", 0.0) >= cooldown_sec:
            _LAST_ALERT_AT["low_disk"] = ts
            msg = f"Low disk space: only {disk_free:.1f} GB free on root partition."
            send_desktop_notification("PARADOX Storage Alert", msg)
            alerts.append({"kind": "low_disk", "title": "Low Storage", "message": msg})

    return alerts


def check_emergency_watch_sync(*, now_ts: float | None = None, min_interval_sec: int = 45) -> list[dict[str, Any]]:
    """Poll unread emails and connected phone notifications for VIPs/emergency keywords."""
    import json
    import urllib.request
    from paradox.config import DATA_DIR

    cfg_path = DATA_DIR / "emergency_watch.json"
    if not cfg_path.is_file():
        return []
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not cfg.get("enabled"):
        return []

    ts = now_ts if now_ts is not None else time.time()
    if ts - _LAST_ALERT_AT.get("emergency_poll", 0.0) < min_interval_sec:
        return []
    _LAST_ALERT_AT["emergency_poll"] = ts

    seen_path = DATA_DIR / "emergency_seen.json"
    try:
        seen = set(json.loads(seen_path.read_text(encoding="utf-8"))) if seen_path.is_file() else set()
    except Exception:
        seen = set()

    keywords = [str(k).lower() for k in (cfg.get("keywords") or ["urgent", "emergency", "asap", "otp", "exam", "server down", "call me"])]
    vips = [str(v).lower() for v in (cfg.get("vips") or [])]
    ntfy_topic = str(cfg.get("ntfy_topic") or "").strip()

    candidates: list[tuple[str, str, str]] = []  # (uid, title, body)
    try:
        from paradox.tools.email_tools import _fetch_emails_sync
        em = _fetch_emails_sync(limit=6, unread_only=True)
        for m in (em.get("emails") or []):
            subj = str(m.get("subject") or "")
            frm = str(m.get("from") or "")
            snip = str(m.get("snippet") or "")
            uid = f"email:{frm}:{subj}"
            candidates.append((uid, f"Email from {frm}", f"{subj} — {snip}"[:180]))
    except Exception:
        pass

    try:
        from paradox.tools.phone_tools import poll_phone_notifications_sync
        pn = poll_phone_notifications_sync(limit=6)
        for ln in (pn.get("lines") or []):
            candidates.append((f"phone:{ln[:100]}", "Phone Notification", ln[:180]))
    except Exception:
        pass

    alerts: list[dict[str, Any]] = []
    for uid, title, body in candidates:
        if uid in seen:
            continue
        low = f"{title} {body}".lower()
        if any(v in low for v in vips) or any(k in low for k in keywords):
            seen.add(uid)
            send_desktop_notification(f"PARADOX EMERGENCY: {title}", body[:140])
            if ntfy_topic:
                try:
                    req = urllib.request.Request(
                        f"https://ntfy.sh/{ntfy_topic}",
                        data=f"{title}: {body}".encode("utf-8"),
                        headers={"Title": "PARADOX Emergency Alert", "Priority": "urgent"},
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=5)
                except Exception:
                    pass
            alerts.append({"kind": "emergency", "title": title, "message": body})

    if alerts:
        try:
            seen_path.parent.mkdir(parents=True, exist_ok=True)
            seen_path.write_text(json.dumps(list(seen)[-200:]), encoding="utf-8")
        except Exception:
            pass
    return alerts


def run_cognitive_heartbeat_sync(store: Any, *, now_ts: float | None = None, interval_sec: int = 300) -> dict[str, Any] | None:
    """Periodic background cognitive check for high-importance open loops and pending reminders."""
    if store is None:
        return None
    ts = now_ts if now_ts is not None else time.time()
    if ts - _LAST_ALERT_AT.get("cognitive_heartbeat", 0.0) < interval_sec:
        return None
    _LAST_ALERT_AT["cognitive_heartbeat"] = ts

    loops = store.list_open_loops(status="open", limit=3) if hasattr(store, "list_open_loops") else []
    rems = store.list_reminders(status="pending") if hasattr(store, "list_reminders") else []
    high_loops = [lp for lp in loops if int(lp.get("importance", 3)) >= 4]
    if not high_loops and not rems:
        return None
    return {
        "kind": "heartbeat",
        "open_loops": high_loops[:2],
        "pending_reminders": len(rems),
    }
