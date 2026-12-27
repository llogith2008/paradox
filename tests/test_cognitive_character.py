"""Tests for Open Loops, Episodic Memory, Human Character Prompt, and Cognitive Heartbeat."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import paradox.tools  # noqa: F401
from paradox.ai.personality import build_system_prompt
from paradox.config import ParadoxSettings
from paradox.memory.context import ConversationManager
from paradox.memory.store import MemoryStore
from paradox.system.routines import run_cognitive_heartbeat_sync


def test_open_loops_and_episodes_lifecycle(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "mem.db")
    cm = ConversationManager(store=store, router=SimpleNamespace(), settings=ParadoxSettings())

    cm._maybe_track_open_loops("I have a college coding exam tomorrow and I'm stuck on recursion")
    loops = store.list_open_loops(status="open")
    assert len(loops) == 1 and loops[0]["importance"] == 4

    eps = store.list_episodes()
    assert len(eps) == 1

    hb = run_cognitive_heartbeat_sync(store, interval_sec=0)
    assert hb is not None and len(hb["open_loops"]) == 1

    cm._maybe_track_open_loops("Fixed it, the recursion worked!")
    assert store.list_open_loops(status="open") == []


def test_human_character_prompt_includes_open_loops_and_traits() -> None:
    prompt = build_system_prompt(
        language_style="english",
        mood="calm",
        personality="friend",
        recent_events=["Open loop (follow up naturally if relevant): college exam tomorrow"],
    )
    assert "Topic Continuation & Curiosity" in prompt
    assert "Thoughtful Pushback" in prompt
    assert "Open-Loop Callbacks" in prompt
    assert "college exam tomorrow" in prompt
