"""Tests for ChatGPT-inspired tool envelope, secret-safe logging, personality settings, and RRULE routines."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from paradox.ai.personality import build_system_prompt
from paradox.config import ParadoxSettings
from paradox.memory.store import MemoryStore
from paradox.system.routines import _matches_day
from paradox.tools import build_default_registry
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec


def test_tool_envelope_retries_timeout_and_secret_redaction(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "mem.db")
    calls = {"n": 0}

    async def flaky_read(api_key: str = "") -> ToolResult:
        calls["n"] += 1
        if calls["n"] == 1:
            return ToolResult(ok=False, tool="FLAKY_READ", summary="Timeout", error="timeout")
        return ToolResult(ok=True, tool="FLAKY_READ", summary="Bearer sk-secret1234567890123456", data={"v": 1})

    async def slow_tool() -> ToolResult:
        await asyncio.sleep(0.3)
        return ToolResult(ok=True, tool="SLOW_TOOL", summary="done")

    reg = build_default_registry(store)
    reg.register(ToolSpec(name="FLAKY_READ", category="web", description="flaky", parameters={}, handler=flaky_read, max_retries=1))
    reg.register(ToolSpec(name="SLOW_TOOL", category="web", description="slow", parameters={}, handler=slow_tool, timeout_sec=0.05))

    res = asyncio.run(reg.execute("FLAKY_READ", {"api_key": "nvapi-secret-value-12345"}))
    assert res.ok is True
    assert calls["n"] == 2
    env = res.to_envelope()
    assert env["status"] == "ok" and env["timestamp"]

    entries = store.list_audit_entries(limit=5)
    assert "nvapi-secret" not in str(entries[0]["args"]["api_key"])
    assert "***REDACTED***" in entries[0]["summary"] and "sk-secret" not in entries[0]["summary"]

    slow_res = asyncio.run(reg.execute("SLOW_TOOL", {}))
    assert slow_res.ok is False and "timed out" in slow_res.summary.lower()


def test_runtime_personality_and_theme_settings(tmp_path: Path) -> None:
    settings = ParadoxSettings()
    store = MemoryStore(tmp_path / "mem.db")
    reg = build_default_registry(store, settings=settings, settings_path=tmp_path / "settings.json")

    res = asyncio.run(
        reg.execute("SELF_UPDATE_SETTINGS", {"personality": "coach", "ui_theme": "emerald"}, confirmed=True)
    )
    assert res.ok is True
    assert settings.personality == "coach"
    assert settings.ui_theme == "emerald"

    prompt = build_system_prompt(language_style="english", mood="calm", personality="coach")
    assert "Personality mode (coach)" in prompt


def test_rrule_matching_and_routine_peek_update(tmp_path: Path) -> None:
    # 2026-12-23 is a Wednesday (WE)
    wed = datetime(2026, 12, 23, 9, 0)
    assert _matches_day("RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR", wed) is True
    assert _matches_day("RRULE:FREQ=WEEKLY;BYDAY=TU,TH", wed) is False

    store = MemoryStore(tmp_path / "mem.db")
    reg = build_default_registry(store)

    saved = asyncio.run(
        reg.execute(
            "ROUTINE_SAVE",
            {"name": "standup", "time_hhmm": "09:30", "task_prompt": "Check tasks", "days": "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR"},
        )
    )
    assert saved.ok is True

    peek = asyncio.run(reg.execute("ROUTINE_PEEK", {"name": "standup"}))
    assert peek.ok is True and "09:30" in peek.summary

    upd = asyncio.run(reg.execute("ROUTINE_UPDATE", {"name": "standup", "time_hhmm": "10:00", "enabled": False}))
    assert upd.ok is True and "paused" in upd.summary and "10:00" in upd.summary
