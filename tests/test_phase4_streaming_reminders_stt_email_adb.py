"""Tests for Phase 4: streaming chat+TTS, reminder daemon, offline STT, email, and Android ADB."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from paradox.ai.base import ChatMessage
from paradox.memory.store import MemoryStore
from paradox.server.app import create_app
from paradox.system.reminders import parse_due_time, pop_due_reminders
from paradox.tools import build_default_registry
from paradox.tools.phone_tools import _parse_adb_devices
from paradox.voice.stt import OfflineSTTEngine


def test_reminder_parsing_and_pop_due(tmp_path: Path) -> None:
    anchor = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    iso_rel, label_rel = parse_due_time("in 15 minutes", now_local=anchor)
    assert iso_rel.startswith("2026-12-12T10:15:00")
    assert "10:15" in label_rel

    iso_clk, _ = parse_due_time("tomorrow at 9:30 am", now_local=anchor)
    assert iso_clk.startswith("2026-12-13T09:30:00")

    store = MemoryStore(db_path=tmp_path / "rem.db")
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    due_item = store.add_reminder("Drink water", past_iso)
    later_item = store.add_reminder("Evening standup", future_iso)

    sent_titles: list[str] = []
    with patch("paradox.system.reminders.send_desktop_notification", side_effect=lambda t, b: sent_titles.append(b) or True):
        triggered = pop_due_reminders(store)

    assert len(triggered) == 1
    assert triggered[0]["id"] == due_item["id"]
    assert sent_titles == ["Drink water"]
    assert len(store.list_reminders(status="completed")) == 1
    pending = store.list_reminders(status="pending")
    assert [r["id"] for r in pending] == [later_item["id"]]


def test_email_tools_confirmation_and_execution(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "mail.db")
    registry = build_default_registry(store)

    with patch("paradox.tools.email_tools.is_online", return_value=True):
        # Must gate EMAIL_SEND behind confirmation
        gated = asyncio.run(
            registry.execute(
                "EMAIL_SEND",
                {"to": "friend@example.com", "subject": "Hello", "body": "Checking in"},
                confirmed=False,
            )
        )
        assert gated.ok is False
        assert gated.requires_confirmation is True

        with patch("paradox.tools.email_tools._send_email_sync", return_value={"ok": True, "to": "friend@example.com", "subject": "Hello"}):
            approved = asyncio.run(
                registry.execute(
                    "EMAIL_SEND",
                    {"to": "friend@example.com", "subject": "Hello", "body": "Checking in"},
                    confirmed=True,
                )
            )
        assert approved.ok is True
        assert "friend@example.com" in approved.summary

        with patch(
            "paradox.tools.email_tools._fetch_emails_sync",
            return_value={"ok": True, "emails": [{"from": "boss@example.com", "subject": "Sprint", "date": "Today", "snippet": "Sync at 5"}], "total_matched": 1},
        ):
            fetched = asyncio.run(registry.execute("EMAIL_READ", {"limit": 3}))
        assert fetched.ok is True
        assert fetched.data["total_matched"] == 1


def test_phone_adb_tools_mocked(tmp_path: Path) -> None:
    sample_devices = "List of devices attached\nPIXEL123               device usb:1-2 product:panther model:Pixel_7 transport_id:1\nOLD456                 unauthorized usb:1-3\n"
    parsed = _parse_adb_devices(sample_devices)
    assert len(parsed) == 2
    assert parsed[0]["model"] == "Pixel_7"
    assert parsed[1]["state"] == "unauthorized"

    store = MemoryStore(db_path=tmp_path / "adb.db")
    registry = build_default_registry(store)

    def _fake_adb_run(cmd, **kwargs):
        if "devices" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=sample_devices, stderr="")
        if "dumpsys" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="  level: 84\n", stderr="")
        if "screencap" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"\x89PNG\r\n\x1a\nFAKEPNG", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout="Events injected: 1\n", stderr="")

    with (
        patch("paradox.tools.phone_tools._find_adb", return_value="/usr/bin/adb"),
        patch("paradox.tools.phone_tools.subprocess.run", side_effect=_fake_adb_run),
        patch("paradox.tools.phone_tools.PHONE_DIR", tmp_path / "phone"),
    ):
        listed = asyncio.run(registry.execute("PHONE_LIST", {}))
        assert listed.ok is True
        assert listed.data["devices"][0]["battery_percent"] == 84

        opened = asyncio.run(registry.execute("PHONE_OPEN_APP", {"app_or_url": "youtube"}))
        assert opened.ok is True
        assert opened.data["devices"] == ["PIXEL123"]


def test_offline_stt_unit_and_streaming_server_endpoints(tmp_path: Path) -> None:
    engine = OfflineSTTEngine(model_size="tiny")
    empty_res = engine.transcribe_bytes(b"")
    assert empty_res["ok"] is False

    fake_model = SimpleNamespace(
        transcribe=lambda path, **kw: ([SimpleNamespace(text="Vanakkam Paradox")], SimpleNamespace(language="ta"))
    )
    with patch.object(engine, "_get_model", return_value=fake_model):
        res = engine.transcribe_bytes(b"FAKEAUDIOBYTES", stt_lang="ta-IN", suffix=".webm")
    assert res["ok"] is True
    assert res["text"] == "Vanakkam Paradox"
    assert res["language"] == "ta"

    app = create_app(
        db_path=tmp_path / "p4.db",
        settings_path=tmp_path / "settings.json",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        enable_telemetry_loop=False,
    )

    async def _fake_stream_generate(*, system_prompt: str, messages: list[ChatMessage]):
        for piece in ["Hello Logith! ", "Phase 4 streaming is active right now."]:
            yield {
                "delta": piece,
                "provider": "gemini",
                "model": "gemini-2.5-flash",
                "used_fallback": False,
            }

    async def _fake_tts(text: str, **kwargs) -> bytes:
        return b"FAKE_MP3_" + text[:8].encode("utf-8")

    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["phase"] in {"4.0", "6.0", "7.0", "8.0"}
        assert h["tools_count"] >= 46
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {"EMAIL_READ", "EMAIL_SEARCH", "EMAIL_SEND", "PHONE_LIST", "PHONE_SCREENSHOT", "PHONE_OPEN_APP"}.issubset(names)

        with (
            patch("paradox.ai.router.ModelRouter.stream_generate", side_effect=_fake_stream_generate),
            patch("paradox.voice.tts.TTSEngine.synthesize_mp3", side_effect=_fake_tts),
        ):
            stream_resp = client.post("/api/chat/stream", json={"message": "Hello Paradox", "source": "text"})
        assert stream_resp.status_code == 200
        events = [json.loads(line) for line in stream_resp.text.splitlines() if line.strip()]
        types = [e["type"] for e in events]
        assert "user_message" in types
        assert "delta" in types
        assert "tts_chunk" in types
        assert types[-1] == "done"
        tts_chunks = [e for e in events if e["type"] == "tts_chunk"]
        assert any(c.get("audio_base64") for c in tts_chunks)

        with patch("paradox.voice.stt.OfflineSTTEngine.transcribe_bytes", return_value={"ok": True, "text": "test voice", "language": "en", "model": "base"}):
            stt_resp = client.post("/api/voice/stt", files={"audio": ("clip.webm", b"WEBM", "audio/webm")})
        assert stt_resp.status_code == 200
        assert stt_resp.json()["text"] == "test voice"
