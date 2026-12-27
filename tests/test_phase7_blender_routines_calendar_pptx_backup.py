"""Tests for Phase 7: Blender 3D Bridge, routines, YouTube, PPTX, calendar, PipeWire AEC, dev helper, backup & LAN."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from pptx import Presentation

from paradox.blender import build_blender_wrapper_script, validate_blender_script
from paradox.memory.store import MemoryStore
from paradox.research.pptx_designer import create_pptx_deck
from paradox.research.youtube import extract_youtube_video_id, fetch_youtube_transcript
from paradox.server.app import create_app
from paradox.system.routines import pop_due_routines
from paradox.tools import build_default_registry


def test_blender_ast_safety_and_wrapper(tmp_path: Path) -> None:
    ok_good, _ = validate_blender_script(
        "import bpy, math\nbpy.ops.mesh.primitive_cube_add(size=2)\n"
        "bpy.data.objects.remove(bpy.data.objects['Cube'], do_unlink=True)\n"
    )
    assert ok_good is True

    # Must block access to saved personal data files & dangerous host calls
    ok_bad_mem, reason_mem = validate_blender_script("x = '~/.paradox/memory.db'")
    assert ok_bad_mem is False
    assert "protected" in reason_mem.lower()

    ok_bad_os, _ = validate_blender_script("import os\nos.remove('x.txt')")
    assert ok_bad_os is False

    ok_bad_sub, _ = validate_blender_script("import subprocess\nsubprocess.run(['ls'])")
    assert ok_bad_sub is False

    wrapped = build_blender_wrapper_script(
        body_code="bpy.ops.mesh.primitive_ico_sphere_add()",
        blend_out=tmp_path / "m.blend",
        preview_out=tmp_path / "m.png",
        export_format="stl",
        export_out=tmp_path / "m.stl",
    )
    assert "stl_export" in wrapped
    assert "save_as_mainfile" in wrapped


def test_youtube_transcript_and_pptx_deck(tmp_path: Path) -> None:
    assert extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("bad") is None

    with patch(
        "paradox.research.youtube._fetch_transcript_sync",
        return_value={"ok": True, "video_id": "dQw4w9WgXcQ", "segments_count": 2, "char_count": 25, "transcript": "Hello world Python guide"},
    ):
        tr = asyncio.run(fetch_youtube_transcript("https://youtu.be/dQw4w9WgXcQ"))
    assert tr["ok"] is True
    assert "Python" in tr["transcript"]

    out_pptx = tmp_path / "deck.pptx"
    built = asyncio.run(
        create_pptx_deck(
            output_path=out_pptx,
            title="Cloud Architecture",
            subtitle="PARADOX Presentation",
            slides_data=[
                {"heading": "Overview", "bullets": ["Scalable services", "Zero-downtime deploys"]},
                {"heading": "Security", "bullets": ["Least privilege", "Encrypted transport"]},
            ],
        )
    )
    assert built.is_file()
    prs = Presentation(str(built))
    assert len(prs.slides) == 3


def test_routines_calendar_aec_and_dev_safety(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "p7.db")
    cal_path = tmp_path / "calendar.ics"
    registry = build_default_registry(store, calendar_ics_path=cal_path, blender_dir=tmp_path / "blender")

    # Routine save & pop_due_routines once-per-day firing
    saved_rt = asyncio.run(
        registry.execute(
            "ROUTINE_SAVE",
            {"name": "Morning Briefing", "time_hhmm": "08:00", "task_prompt": "Summarize reminders", "days": "daily"},
        )
    )
    assert saved_rt.ok is True

    now_local = datetime(2026, 12, 12, 8, 5)
    with patch("paradox.system.routines.send_desktop_notification", return_value=True):
        due1 = pop_due_routines(store, now_local=now_local)
        due2 = pop_due_routines(store, now_local=now_local)
    assert len(due1) == 1
    assert len(due2) == 0  # already ran today

    # Calendar add (confirmation-gated + real .ics write + list)
    start_str = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d 10:00")
    gated_cal = asyncio.run(
        registry.execute("CALENDAR_ADD", {"title": "Project Review", "start_time": start_str}, confirmed=False)
    )
    assert gated_cal.requires_confirmation is True

    added_cal = asyncio.run(
        registry.execute("CALENDAR_ADD", {"title": "Project Review", "start_time": start_str, "duration_minutes": 45}, confirmed=True)
    )
    assert added_cal.ok is True
    assert cal_path.is_file()

    listed_cal = asyncio.run(registry.execute("CALENDAR_LIST", {"days": 7}))
    assert listed_cal.ok is True
    assert any(ev["title"] == "Project Review" for ev in listed_cal.data["events"])

    # Dev tools must block saved personal data directory (~/.paradox)
    from paradox.config import DATA_DIR
    bad_dev = asyncio.run(registry.execute("CODE_DIAGNOSE", {"project_dir": str(DATA_DIR)}))
    assert bad_dev.ok is False

    # Echo filter status & hotkey confirmation gate
    aec = asyncio.run(registry.execute("AUDIO_ECHO_FILTER", {"action": "status"}))
    assert aec.ok is True
    hk = asyncio.run(registry.execute("HOTKEY_SETUP", {"shortcut": "<Super>j"}, confirmed=False))
    assert hk.requires_confirmation is True


def test_server_phase7_endpoints_and_backup(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "srv7.db",
        settings_path=tmp_path / "settings.json",
        env_path=tmp_path / ".env",
        plugins_dir=tmp_path / "plugins",
        blender_dir=tmp_path / "blender",
        calendar_ics_path=tmp_path / "calendar.ics",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        enable_telemetry_loop=False,
    )

    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["phase"] in {"7.0", "8.0"}
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {
            "BLENDER_CREATE",
            "BLENDER_LIVE",
            "BLENDER_RENDER_PREVIEW",
            "BLENDER_INSTALL_ADDON",
            "YOUTUBE_TRANSCRIPT",
            "CREATE_PRESENTATION",
            "ROUTINE_SAVE",
            "ROUTINE_LIST",
            "ROUTINE_RUN_NOW",
            "ROUTINE_DELETE",
            "CALENDAR_LIST",
            "CALENDAR_ADD",
            "AUDIO_ECHO_FILTER",
            "HOTKEY_SETUP",
            "CODE_DIAGNOSE",
            "CODE_TEST",
        }.issubset(names)

        lan = client.get("/api/system/lan-info").json()
        assert lan["ok"] is True
        assert ":8765" in lan["lan_url"]

        assert client.post("/api/hotkey/trigger").json()["ok"] is True
        assert client.get("/api/routines").status_code == 200
        assert client.get("/api/calendar").status_code == 200

        # Non-secret backup export & restore
        client.post("/api/memories", json={"category": "preferences", "key": "theme", "value": "blue"})
        exp = client.get("/api/backup/export").json()
        assert exp["version"] == "1.0"
        assert any(m["key"] == "theme" for m in exp["memories"])

        # Secrets injected into restore payload must still be filtered by SensitiveDataError
        rest = client.post(
            "/api/backup/restore",
            json={
                "memories": [
                    {"category": "preferences", "key": "language", "value": "Tanglish"},
                    {"category": "user_info", "key": "password", "value": "123456"},
                ]
            },
        ).json()
        assert rest["memories"] == 1


def test_stream_executes_plan_even_with_leading_prose(tmp_path: Path) -> None:
    import json as _json
    from paradox.ai.base import ChatMessage, ModelResponse

    app = create_app(
        db_path=tmp_path / "stream_plan.db",
        settings_path=tmp_path / "settings.json",
        env_path=tmp_path / ".env",
        plugins_dir=tmp_path / "plugins",
        blender_dir=tmp_path / "blender",
        calendar_ics_path=tmp_path / "calendar.ics",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        enable_telemetry_loop=False,
    )

    async def _fake_stream(*, system_prompt: str, messages: list[ChatMessage]):
        chunks = [
            "I can check your system right now.\n\n",
            "```paradox-plan\n",
            '{"mode": "plan", "goal": "Inspect system", "steps": [{"tool": "SYSTEM_INFO", "args": {}, "reason": "test"}]}',
            "\n```",
        ]
        for ch in chunks:
            yield {"delta": ch, "provider": "gemini", "model": "gemini-3.1-flash-lite", "used_fallback": False}

    async def _fake_generate(*, system_prompt: str, messages: list[ChatMessage], **kw):
        return ModelResponse(text="Your Linux system is online and healthy.", provider="gemini", model="gemini-3.1-flash-lite", latency_ms=10)

    with TestClient(app) as client:
        with (
            patch("paradox.ai.router.ModelRouter.stream_generate", side_effect=_fake_stream),
            patch("paradox.ai.router.ModelRouter.generate", side_effect=_fake_generate),
            patch("paradox.voice.tts.TTSEngine.synthesize_mp3", return_value=b""),
        ):
            resp = client.post("/api/chat/stream", json={"message": "check system", "source": "text"})
        assert resp.status_code == 200
        events = [_json.loads(line) for line in resp.text.splitlines() if line.strip()]
        done = [e for e in events if e["type"] == "done"][0]
        assert done["task"] is not None
        assert done["task"]["status"] == "completed"
        assert done["task"]["steps"][0]["tool"] == "SYSTEM_INFO"
        assert "paradox-plan" not in done["assistant_message"]["content"]

