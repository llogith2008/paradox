"""Stage 1 verification tests: bug fixes + Super-Flow speed pack."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from paradox.ai.base import ModelResponse
from paradox.ai.router import ModelRouter
from paradox.blender.bridge import send_live_blender_command
from paradox.config import ParadoxSettings
from paradox.memory.context import ConversationManager, _match_fast_path_plan
from paradox.memory.store import MemoryStore
from paradox.planner.engine import TaskPlanner
from paradox.system.routines import check_system_alerts
from paradox.system.telemetry import get_cached_telemetry
from paradox.tools import build_default_registry
from paradox.tools.web_tools import fetch_webpage_text


def test_stage1_bug_fixes_presentation_blender_routines_ssrf(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "s1.db")
    router = ModelRouter(ParadoxSettings())
    registry = build_default_registry(store, router=router, plugins_dir=tmp_path / "plugins")

    # 1. CREATE_PRESENTATION uses _generate_structured_doc + paragraphs/bullets
    fake_doc = {
        "title": "AI Overview",
        "subtitle": "2026 Briefing",
        "sections": [{"heading": "Intro", "paragraphs": ["Fast AI systems."], "bullets": ["Point A", "Point B"]}],
        "images": [],
    }
    out_pptx = tmp_path / "deck.pptx"
    with (
        patch("paradox.tools.doc_tools._resolve_safe_path", return_value=out_pptx),
        patch("paradox.tools.doc_tools._generate_structured_doc", return_value=fake_doc),
        patch("paradox.tools.doc_tools.create_pptx_deck", return_value=out_pptx),
    ):
        pres = asyncio.run(registry.execute("CREATE_PRESENTATION", {"topic": "AI Overview", "slides": 3}))
    assert pres.ok is True
    assert pres.data["slides"] == 2

    # 2. BLENDER_LIVE error repair branch no longer raises NameError
    class _FakeRepairRouter:
        async def generate(self, *, system_prompt: str, messages, **kw):
            if "fix this Blender" in messages[0].content or "error" in messages[0].content.lower():
                return ModelResponse(text="bpy.ops.mesh.primitive_cube_add(size=1)", provider="gemini", model="fake", latency_ms=5)
            return ModelResponse(text="import os\nos.system('id')", provider="gemini", model="fake", latency_ms=5)

    with patch("paradox.blender.bridge._send_live_sync", return_value={"ok": True, "objects": ["Cube"]}):
        live = asyncio.run(send_live_blender_command("add a cube", router=_FakeRepairRouter()))  # type: ignore[arg-type]
    assert live["ok"] is True

    # 3. ROUTINE_RUN_NOW works without TypeError & check_system_alerts reads nested battery dict
    with patch("paradox.tools.routine_tools.collect_telemetry", return_value={"os": "Linux", "hostname": "pc", "cpu_percent": 5.0, "ram_percent": 30.0, "disk_free_gb": 50.0, "online": True}):
        rn = asyncio.run(registry.execute("ROUTINE_RUN_NOW", {}))
    assert rn.ok is True

    with (
        patch("paradox.system.routines.collect_telemetry", return_value={"battery": {"percent": 10.0, "plugged": False}, "disk_free_gb": 50.0}),
        patch("paradox.system.routines.send_desktop_notification"),
    ):
        alerts = check_system_alerts(cooldown_sec=0)
    assert any(a["kind"] == "low_battery" for a in alerts)

    # 4. Redirect SSRF to loopback is blocked
    class _RedirectResp:
        status_code = 302
        is_redirect = True
        is_permanent_redirect = False
        headers = {"location": "http://127.0.0.1:8765/api/health"}

    with (
        patch("paradox.tools.web_tools._is_safe_public_url", side_effect=[(True, ""), (False, "Blocked private host")]),
        patch("paradox.tools.web_tools.requests.get", return_value=_RedirectResp()),
    ):
        blocked = asyncio.run(fetch_webpage_text("https://example.com/redir"))
    assert blocked["ok"] is False
    assert "Blocked" in blocked["error"]


def test_stage1_code_block_stream_no_double_speak_and_shortlist(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "stream.db")
    settings = ParadoxSettings()
    router = ModelRouter(settings)
    registry = build_default_registry(store, router=router, plugins_dir=tmp_path / "plugins")

    # Shortlisted prompt catalog stays much smaller than full 90+ tool catalog
    full_cat = registry.prompt_catalog()
    short_cat = registry.prompt_catalog(query="play starboy on youtube", max_tools=15)
    assert len(short_cat.splitlines()) == 15
    assert "YOUTUBE_PLAY" in short_cat
    assert len(short_cat) < len(full_cat) * 0.4

    # Normal python code block streams delta cleanly and does NOT double-speak pre-code prose
    async def _fake_stream(*, system_prompt: str, messages, **kw):
        for chunk in ["Here is the working Python example for you. \n", "```python\n", "print('hi')\n", "```"]:
            yield {"delta": chunk, "provider": "gemini", "model": "fake", "used_fallback": False}

    router.stream_generate = _fake_stream  # type: ignore[method-assign]
    convo = ConversationManager(store=store, router=router, settings=settings, planner=TaskPlanner(registry=registry, router=router))

    async def _collect():
        return [ev async for ev in convo.process_turn_stream("write hello world in python")]

    events = asyncio.run(_collect())
    deltas = "".join(e["delta"] for e in events if e["type"] == "delta")
    sentences = [e["sentence"] for e in events if e["type"] == "sentence"]
    assert "```python" in deltas
    assert len([s for s in sentences if "Here is the working Python example" in s]) == 1


def test_stage1_fast_path_workspace_tile_youtube_play_and_cached_telemetry(tmp_path: Path) -> None:
    # Fast-path matching
    assert _match_fast_path_plan("play starboy on youtube")["steps"][0]["tool"] == "YOUTUBE_PLAY"
    assert _match_fast_path_plan("put WhatsApp on left and Chrome on right")["steps"][0]["tool"] == "WORKSPACE_TILE"
    assert _match_fast_path_plan("take a screenshot")["steps"][0]["tool"] == "SCREENSHOT"
    assert _match_fast_path_plan("open Chrome")["steps"][0]["tool"] == "OPEN_APP"

    # Cached telemetry avoids repeated probes within TTL
    with patch("paradox.system.telemetry.collect_telemetry", return_value={"os": "Linux", "online": True}) as mock_tel:
        _ = get_cached_telemetry(max_age_sec=60.0)
        _ = get_cached_telemetry(max_age_sec=60.0)
    assert mock_tel.call_count <= 1

    # WORKSPACE_TILE + YOUTUBE_PLAY execution
    from paradox.vision.input_ctrl import LinuxInputController

    ctrl = LinuxInputController()
    store = MemoryStore(db_path=tmp_path / "sf.db")
    registry = build_default_registry(store, input_ctrl=ctrl, plugins_dir=tmp_path / "plugins")

    with (
        patch("paradox.tools.deep_app_tools.focus_desktop_window", return_value={"ok": True, "app": "App"}),
        patch.object(ctrl, "press_key", return_value=(True, "")) as mock_key,
    ):
        tiled = asyncio.run(registry.execute("WORKSPACE_TILE", {"left_app": "WhatsApp", "right_app": "Chrome"}))
    assert tiled.ok is True
    assert [c.args[0] for c in mock_key.call_args_list] == ["super+left", "super+right"]

    with (
        patch("paradox.tools.web_tools.is_online", return_value=True),
        patch("paradox.tools.web_tools.search_duckduckgo", return_value=[{"title": "Starboy", "url": "https://www.youtube.com/watch?v=34Na4j8AVgA"}]),
        patch("paradox.tools.web_tools._open_in_browser", return_value=(True, "Opened in browser.")) as mock_open,
    ):
        yt = asyncio.run(registry.execute("YOUTUBE_PLAY", {"query": "starboy"}))
    assert yt.ok is True
    mock_open.assert_called_once_with("https://www.youtube.com/watch?v=34Na4j8AVgA")
