"""Scheduled proactive routine tools for daily briefings and automated reminders."""

from __future__ import annotations

from typing import Any

from paradox.system.telemetry import collect_telemetry, format_telemetry_summary
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec


def register_routine_tools(registry: ToolRegistry, store: Any) -> None:
    """Register ROUTINE_SAVE, ROUTINE_LIST, ROUTINE_RUN_NOW, and ROUTINE_DELETE."""

    def routine_save(name: str, time_hhmm: str, task_prompt: str, days: str = "daily") -> ToolResult:
        if store is None or not hasattr(store, "save_routine"):
            return ToolResult(ok=False, tool="ROUTINE_SAVE", summary="Routine store unavailable.", error="No store.")
        try:
            saved = store.save_routine(name=name, time_hhmm=time_hhmm, task_prompt=task_prompt, days=days)
            return ToolResult(
                ok=True,
                tool="ROUTINE_SAVE",
                summary=f"Saved routine '{saved['name']}' at {saved['time_hhmm']} ({saved['days']}): {saved['task_prompt']}",
                data={"routine": saved},
            )
        except ValueError as exc:
            return ToolResult(ok=False, tool="ROUTINE_SAVE", summary=str(exc), error=str(exc))

    def routine_list() -> ToolResult:
        if store is None or not hasattr(store, "list_routines"):
            return ToolResult(ok=False, tool="ROUTINE_LIST", summary="Routine store unavailable.", error="No store.")
        items = store.list_routines()
        desc = ", ".join(f"{r['name']} @ {r['time_hhmm']} ({r['days']})" for r in items)
        return ToolResult(
            ok=True,
            tool="ROUTINE_LIST",
            summary=f"Found {len(items)} scheduled routine(s)" + (f": {desc}." if desc else "."),
            data={"routines": items},
        )

    def routine_run_now(name: str = "") -> ToolResult:
        """Build an immediate briefing/routine summary from system telemetry, pending reminders, and unread count."""
        rems = store.list_reminders(status="pending") if store and hasattr(store, "list_reminders") else []
        tel = format_telemetry_summary(collect_telemetry())
        chosen = store.get_macro(name) if (name and store and hasattr(store, "get_macro")) else None
        routines = store.list_routines() if store and hasattr(store, "list_routines") else []
        matched = next((r for r in routines if name and r["name"] == name.strip().lower().replace(" ", "_")), None)
        return ToolResult(
            ok=True,
            tool="ROUTINE_RUN_NOW",
            summary=(
                f"Daily Briefing — Host: {tel} | Pending reminders: {len(rems)}"
                + (f" | Routine '{matched['name']}': {matched['task_prompt']}" if matched else "")
                + (f" | Matching macro '{chosen['name']}' available." if chosen else "")
            ),
            data={"telemetry": tel, "pending_reminders": rems[:8], "routine": matched},
        )

    def routine_peek(name: str = "") -> ToolResult:
        """Inspect one routine or all routines along with last-run status and pending reminders."""
        if store is None or not hasattr(store, "list_routines"):
            return ToolResult(ok=False, tool="ROUTINE_PEEK", summary="Routine store unavailable.", error="No store.")
        if name.strip() and hasattr(store, "get_routine"):
            item = store.get_routine(name)
            if item is None:
                return ToolResult(ok=False, tool="ROUTINE_PEEK", summary=f"No routine named '{name}'.", error="Not found.")
            state = "enabled" if item["enabled"] else "paused"
            last_run = item.get("last_run_date") or "never"
            return ToolResult(
                ok=True,
                tool="ROUTINE_PEEK",
                summary=f"Routine '{item['name']}' ({state}) @ {item['time_hhmm']} [{item['days']}], last_run={last_run}.",
                data={"routine": item},
            )
        items = store.list_routines()
        rems = store.list_reminders(status="pending") if hasattr(store, "list_reminders") else []
        return ToolResult(
            ok=True,
            tool="ROUTINE_PEEK",
            summary=f"{len(items)} routine(s), {len(rems)} pending reminder(s).",
            data={"routines": items, "pending_reminders": len(rems)},
        )

    def routine_update(
        name: str,
        time_hhmm: str = "",
        task_prompt: str = "",
        days: str = "",
        enabled: bool | None = None,
    ) -> ToolResult:
        if store is None or not hasattr(store, "update_routine"):
            return ToolResult(ok=False, tool="ROUTINE_UPDATE", summary="Routine store unavailable.", error="No store.")
        try:
            updated = store.update_routine(
                name,
                time_hhmm=time_hhmm or None,
                task_prompt=task_prompt or None,
                days=days or None,
                enabled=enabled,
            )
            if updated is None:
                return ToolResult(ok=False, tool="ROUTINE_UPDATE", summary=f"No routine named '{name}'.", error="Not found.")
            state = "enabled" if updated["enabled"] else "paused"
            return ToolResult(
                ok=True,
                tool="ROUTINE_UPDATE",
                summary=f"Updated routine '{updated['name']}' ({state}) @ {updated['time_hhmm']} [{updated['days']}].",
                data={"routine": updated},
            )
        except ValueError as exc:
            return ToolResult(ok=False, tool="ROUTINE_UPDATE", summary=str(exc), error=str(exc))

    def routine_delete(name: str, _confirmed: bool = False) -> ToolResult:
        if store is None or not hasattr(store, "list_routines"):
            return ToolResult(ok=False, tool="ROUTINE_DELETE", summary="Routine store unavailable.", error="No store.")
        norm = name.strip().lower().replace(" ", "_")
        existing = [r for r in store.list_routines() if r["name"] == norm]
        if not existing:
            return ToolResult(ok=False, tool="ROUTINE_DELETE", summary=f"No routine named '{name}'.", error="Not found.")
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="ROUTINE_DELETE",
                summary=f"Confirmation required to delete routine '{norm}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Delete scheduled routine '{norm}'?",
            )
        store.delete_routine(norm)
        return ToolResult(ok=True, tool="ROUTINE_DELETE", summary=f"Deleted routine '{norm}'.", data={"name": norm})

    registry.register(
        ToolSpec(
            name="ROUTINE_SAVE",
            category="routine",
            description="Schedule a daily/weekday proactive PARADOX briefing or automated routine at a 24h HH:MM time",
            parameters={
                "name": "short routine name (e.g. morning_briefing)",
                "time_hhmm": "24-hour time HH:MM (e.g. '08:00')",
                "task_prompt": "what PARADOX should summarize/check (e.g. 'Summarize reminders, calendar, and system status')",
                "days": "'daily', 'weekdays', 'weekends', day names, or iCalendar RRULE (e.g. 'RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR')",
            },
            required_params=("name", "time_hhmm", "task_prompt"),
            handler=routine_save,
        )
    )
    registry.register(
        ToolSpec(
            name="ROUTINE_LIST",
            category="routine",
            description="List all saved daily routines and schedules",
            parameters={},
            handler=routine_list,
        )
    )
    registry.register(
        ToolSpec(
            name="ROUTINE_RUN_NOW",
            category="routine",
            description="Run a quick daily briefing snapshot (system telemetry + pending reminders + routine target)",
            parameters={"name": "optional routine name"},
            handler=routine_run_now,
        )
    )
    registry.register(
        ToolSpec(
            name="ROUTINE_PEEK",
            category="routine",
            description="Inspect saved routine status, schedule/RRULE, and last run date",
            parameters={"name": "optional routine name to inspect"},
            handler=routine_peek,
        )
    )
    registry.register(
        ToolSpec(
            name="ROUTINE_UPDATE",
            category="routine",
            description="Update an existing routine's time, prompt, days/RRULE, or enabled state",
            parameters={
                "name": "routine name",
                "time_hhmm": "optional new 24h HH:MM time",
                "task_prompt": "optional new prompt",
                "days": "optional schedule ('daily', 'weekdays', or 'RRULE:FREQ=WEEKLY;BYDAY=MO,FR')",
                "enabled": "optional true/false to enable or pause",
            },
            required_params=("name",),
            handler=routine_update,
        )
    )
    registry.register(
        ToolSpec(
            name="ROUTINE_DELETE",
            category="routine",
            description="Delete a saved scheduled routine (confirmation-gated)",
            parameters={"name": "routine name"},
            required_params=("name",),
            requires_confirmation=True,
            handler=routine_delete,
        )
    )
