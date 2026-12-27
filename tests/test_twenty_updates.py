"""Tests for the 20 productivity, developer, study, and integration updates."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import paradox.tools  # noqa: F401
from paradox.tools.base import ToolRegistry
from paradox.tools.power_tools import register_power_tools
from paradox.tools.study_tools import register_study_tools


def test_organize_files_preview_and_execute(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    dl = tmp_path / "Downloads"
    dl.mkdir()
    (dl / "pic.png").write_bytes(b"png")
    (dl / "notes.pdf").write_bytes(b"pdf")

    reg = ToolRegistry()
    register_power_tools(reg)

    prev = asyncio.run(reg.execute("ORGANIZE_FILES", {"folder": str(dl), "mode": "type"}))
    assert prev.requires_confirmation is True

    done = asyncio.run(reg.execute("ORGANIZE_FILES", {"folder": str(dl), "mode": "type"}, confirmed=True))
    assert done.ok is True and done.data["moved"] == 2
    assert (dl / "Images" / "pic.png").is_file()
    assert (dl / "Documents" / "notes.pdf").is_file()


def test_bookmarks_data_explore_doctor_and_backup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("paradox.tools.power_tools.DATA_DIR", tmp_path / ".paradox")
    monkeypatch.setattr("paradox.tools.power_tools.DB_PATH", tmp_path / ".paradox" / "memory.db")
    monkeypatch.setattr("paradox.tools.power_tools.SETTINGS_PATH", tmp_path / ".paradox" / "settings.json")

    reg = ToolRegistry()
    register_power_tools(reg)

    b1 = asyncio.run(reg.execute("BOOKMARK_SAVE", {"url": "https://example.com", "title": "React Guide", "tags": "react,docs"}))
    assert b1.ok is True
    b2 = asyncio.run(reg.execute("BOOKMARK_SEARCH", {"query": "React"}))
    assert b2.ok is True and len(b2.data["bookmarks"]) == 1

    csv_p = tmp_path / "data.csv"
    csv_p.write_text("name,score\nA,10\nB,20\n", encoding="utf-8")
    exp = asyncio.run(reg.execute("DATA_EXPLORE", {"path": str(csv_p)}))
    assert exp.ok is True and exp.data["total_rows"] == 2

    py_p = tmp_path / "ok.py"
    py_p.write_text("x = 1 + 2\n", encoding="utf-8")
    doc = asyncio.run(reg.execute("PROJECT_DOCTOR", {"project_dir": str(tmp_path)}))
    assert doc.ok is True and doc.data["syntax_errors"] == []

    (tmp_path / ".paradox").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".paradox" / "settings.json").write_text("{}", encoding="utf-8")
    bak = asyncio.run(reg.execute("PARADOX_BACKUP", {"output_dir": str(tmp_path)}))
    assert bak.ok is True and Path(bak.data["path"]).is_file()


def test_study_tools_pomodoro_flashcards_and_chapters(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("paradox.tools.study_tools._POMODORO_PATH", tmp_path / "pomo.json")

    class _FakeRouter:
        async def generate(self, **kwargs):
            return SimpleNamespace(text='[{"question": "2+2?", "answer": "4", "hint": "basic"}]')

    reg = ToolRegistry()
    register_study_tools(reg, router=_FakeRouter())

    p1 = asyncio.run(reg.execute("POMODORO_TIMER", {"action": "start", "focus_minutes": 25}))
    assert p1.ok is True and p1.data["running"] is True

    fc = asyncio.run(reg.execute("QUIZ_FLASHCARDS", {"topic_or_text": "Math", "count": 3}))
    assert fc.ok is True and len(fc.data["cards"]) == 1


def test_edit_undo_and_app_shortcuts(tmp_path: Path, monkeypatch) -> None:
    from paradox.tools.dev_tools import register_dev_tools

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("paradox.tools.dev_tools.DATA_DIR", tmp_path / ".paradox")
    monkeypatch.setattr("paradox.tools.power_tools.DATA_DIR", tmp_path / ".paradox")

    sample = tmp_path / "app.py"
    sample.write_text("val = 1\n", encoding="utf-8")

    reg = ToolRegistry()
    register_dev_tools(reg)
    register_power_tools(reg)

    ed = asyncio.run(reg.execute("EDIT_FILE", {"path": str(sample), "target": "val = 1", "replacement": "val = 99"}))
    assert ed.ok is True and "-val = 1" in ed.data["diff"]
    assert "val = 99" in sample.read_text(encoding="utf-8")

    un = asyncio.run(reg.execute("EDIT_UNDO", {"path": str(sample)}))
    assert un.ok is True and "val = 1" in sample.read_text(encoding="utf-8")

    sc = asyncio.run(reg.execute("APP_SHORTCUTS", {"action": "add", "name": "Docs", "target": "https://docs.python.org"}))
    assert sc.ok is True and any(x["name"] == "Docs" for x in sc.data["shortcuts"])


def test_qr_templates_watchdog_and_pdf_toolkit(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("paradox.tools.power_tools.DATA_DIR", tmp_path / ".paradox")
    (tmp_path / "Downloads").mkdir(parents=True, exist_ok=True)

    reg = ToolRegistry()
    register_power_tools(reg)

    qr = asyncio.run(reg.execute("QR_GENERATE", {"text": "https://example.com", "filename": "test_qr.svg"}))
    assert qr.ok is True and Path(qr.data["path"]).is_file()

    tpl = asyncio.run(reg.execute("PROMPT_TEMPLATES", {"action": "add", "name": "Review", "prompt": "Review this:"}))
    assert tpl.ok is True and any(t["name"] == "Review" for t in tpl.data["templates"])

    wd = asyncio.run(reg.execute("WATCHDOG_ALERT", {"cpu_threshold": 99, "ram_threshold": 99}))
    assert wd.ok is True

    img_p = tmp_path / "Downloads" / "sample.png"
    Image.new("RGB", (40, 40), color="blue").save(img_p)
    pdf_out = tmp_path / "Downloads" / "from_img.pdf"
    pdf_res = asyncio.run(reg.execute("PDF_TOOLKIT", {"action": "images_to_pdf", "inputs": [str(img_p)], "output_path": str(pdf_out)}))
    assert pdf_res.ok is True and pdf_out.is_file()


def test_habits_snippets_cleanup_and_calc(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("paradox.tools.power_tools.DATA_DIR", tmp_path / ".paradox")
    uploads = tmp_path / "Downloads" / "paradox_uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "old.txt").write_text("old", encoding="utf-8")

    reg = ToolRegistry()
    register_power_tools(reg)

    hb = asyncio.run(reg.execute("HABIT_TRACKER", {"action": "log", "name": "Coding"}))
    assert hb.ok is True and hb.data["habit"]["streak"] == 1

    sn1 = asyncio.run(reg.execute("SNIPPET_SAVE", {"name": "quicksort", "code": "def qs(a): return a", "language": "python", "tags": "algo"}))
    assert sn1.ok is True
    sn2 = asyncio.run(reg.execute("SNIPPET_SEARCH", {"query": "algo"}))
    assert sn2.ok is True and len(sn2.data["snippets"]) == 1

    cl_prev = asyncio.run(reg.execute("TEMP_CLEANUP", {"older_than_days": 0}))
    assert cl_prev.requires_confirmation is True
    cl_done = asyncio.run(reg.execute("TEMP_CLEANUP", {"older_than_days": 0}, confirmed=True))
    assert cl_done.ok is True and cl_done.data["deleted"] == 1

    m = asyncio.run(reg.execute("CALC_CONVERT", {"expression": "2 ** 10 + 24"}))
    assert m.ok is True and m.data["result"] == 1048
    u = asyncio.run(reg.execute("CALC_CONVERT", {"value": 2, "from_unit": "gb", "to_unit": "mb"}))
    assert u.ok is True and u.data["result"] == 2048.0


def test_emergency_watch_and_phone_controls(tmp_path: Path, monkeypatch) -> None:
    from paradox.system.routines import check_emergency_watch_sync
    from paradox.tools.phone_tools import register_phone_tools

    monkeypatch.setattr("paradox.tools.power_tools.DATA_DIR", tmp_path / ".paradox")
    monkeypatch.setattr("paradox.config.DATA_DIR", tmp_path / ".paradox")

    reg = ToolRegistry()
    register_power_tools(reg)
    register_phone_tools(reg)

    ew = asyncio.run(reg.execute("EMERGENCY_WATCH", {"action": "enable", "vip": "mom", "keyword": "urgent"}))
    assert ew.ok is True and ew.data["config"]["enabled"] is True

    monkeypatch.setattr(
        "paradox.tools.email_tools._fetch_emails_sync",
        lambda limit=6, unread_only=True: {"ok": True, "emails": [{"from": "Mom", "subject": "Call me urgent", "snippet": "Please answer"}]},
    )
    monkeypatch.setattr("paradox.tools.phone_tools.poll_phone_notifications_sync", lambda limit=6: {"ok": True, "lines": []})
    monkeypatch.setattr("paradox.system.routines.send_desktop_notification", lambda t, m: None)

    alerts = check_emergency_watch_sync(min_interval_sec=0)
    assert len(alerts) == 1 and alerts[0]["kind"] == "emergency"

    call_req = asyncio.run(reg.execute("PHONE_CALL", {"number": "+919876543210"}))
    assert call_req.requires_confirmation is True
