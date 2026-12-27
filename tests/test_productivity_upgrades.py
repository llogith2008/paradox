"""Tests for clipboard history, focus mode, workspace profiles, parameterized macros, screen recall, and email digest."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import paradox.tools  # noqa: F401
from paradox.memory.store import MemoryStore
from paradox.tools.base import ToolRegistry
from paradox.tools.clipboard_tools import register_clipboard_tools
from paradox.tools.email_tools import register_email_tools
from paradox.tools.system_tools import register_system_tools
from paradox.tools.vision_tools import register_vision_tools
from paradox.tools.workflow_tools import register_workflow_tools


def test_clipboard_history_classify_and_restore(tmp_path: Path, monkeypatch) -> None:
    hist_path = tmp_path / "clip.json"
    copied: list[str] = []
    monkeypatch.setattr("paradox.tools.clipboard_tools.write_clipboard_sync", lambda t: copied.append(t) or {"ok": True, "chars": len(t), "backend": "mock"})

    reg = ToolRegistry()
    register_clipboard_tools(reg, history_path=hist_path)

    r1 = asyncio.run(reg.execute("CLIPBOARD_WRITE", {"text": "def hello():\n    return 1"}))
    assert r1.ok is True
    r2 = asyncio.run(reg.execute("CLIPBOARD_WRITE", {"text": "https://example.com/docs"}))
    assert r2.ok is True

    hist = asyncio.run(reg.execute("CLIPBOARD_HISTORY", {"kind": "code"}))
    assert hist.ok is True and len(hist.data["items"]) == 1

    restored = asyncio.run(reg.execute("CLIPBOARD_HISTORY", {"kind": "code", "restore_index": 0}))
    assert restored.ok is True and "def hello" in copied[-1]


def test_parameterized_macro_and_workspace_focus(tmp_path: Path, monkeypatch) -> None:
    store = MemoryStore(tmp_path / "mem.db")
    reg = ToolRegistry()
    register_clipboard_tools(reg, history_path=tmp_path / "clip.json")
    register_workflow_tools(reg, store)
    register_system_tools(reg, store)

    copied: list[str] = []
    monkeypatch.setattr("paradox.tools.clipboard_tools.write_clipboard_sync", lambda t: copied.append(t) or {"ok": True, "chars": len(t), "backend": "mock"})

    save = asyncio.run(
        reg.execute(
            "MACRO_SAVE",
            {"name": "greet_macro", "steps": [{"tool": "CLIPBOARD_WRITE", "args": {"text": "Hello {user}!"}}]},
        )
    )
    assert save.ok is True
    run = asyncio.run(reg.execute("MACRO_RUN", {"name": "greet_macro", "vars": {"user": "Logith"}}))
    assert run.ok is True and copied[-1] == "Hello Logith!"

    prof = asyncio.run(reg.execute("WORKSPACE_PROFILE", {"profile": "list"}))
    assert prof.ok is True and "coding" in prof.data["profiles"]

    monkeypatch.setattr("paradox.tools.system_tools.shutil.which", lambda _: None)
    f_on = asyncio.run(reg.execute("FOCUS_MODE", {"action": "on", "minutes": 30}))
    assert f_on.ok is True and f_on.data["active"] is True


def test_email_digest_and_screen_recall(tmp_path: Path, monkeypatch) -> None:
    reg = ToolRegistry()
    register_email_tools(reg)
    monkeypatch.setattr("paradox.tools.email_tools.is_online", lambda: True)
    monkeypatch.setattr(
        "paradox.tools.email_tools._fetch_emails_sync",
        lambda limit=8, unread_only=True: {
            "ok": True,
            "emails": [
                {"subject": "Urgent: Exam Schedule", "snippet": "Starts tomorrow"},
                {"subject": "Newsletter", "snippet": "Weekly update"},
            ],
        },
    )
    dig = asyncio.run(reg.execute("EMAIL_DIGEST", {"limit": 5}))
    assert dig.ok is True and len(dig.data["urgent"]) == 1 and len(dig.data["general"]) == 1

    monkeypatch.setattr("paradox.config.DATA_DIR", tmp_path)
    fake_screen = SimpleNamespace(capture_screen=lambda: SimpleNamespace(ok=True, png_bytes=b"png", error=""))
    monkeypatch.setattr("paradox.tools.vision_tools.extract_ocr_text", lambda b, n=1800: "VS Code: main.py TypeError")
    register_vision_tools(reg, router=SimpleNamespace(), screen_mgr=fake_screen, input_ctrl=SimpleNamespace(), camera_mgr=SimpleNamespace())

    cap = asyncio.run(reg.execute("SCREEN_RECALL", {"action": "capture"}))
    assert cap.ok is True
    found = asyncio.run(reg.execute("SCREEN_RECALL", {"query": "TypeError"}))
    assert found.ok is True and len(found.data["snapshots"]) == 1


def test_analyze_local_media_supports_jpeg(tmp_path: Path, monkeypatch) -> None:
    from paradox.research.visual_audit import analyze_local_media

    img_p = tmp_path / "photo.jpeg"
    img_p.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    monkeypatch.setattr("paradox.research.visual_audit._analyze_image_sync", lambda p, q="": {"ok": True, "format": "jpeg", "analysis": "A test photo"})
    res = asyncio.run(analyze_local_media(img_p, "describe"))
    assert res["ok"] is True and res["format"] == "jpeg"
