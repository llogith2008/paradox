"""Stage 6 verification tests: FTS5 hybrid memory, bwrap CodeAct, Wayland Unicode/scroll, Blender framing, and Phone ADB."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import patch

from paradox.memory.store import MemoryStore
from paradox.tools import build_default_registry
from paradox.vision.input_ctrl import _PORTAL_INPUT_WORKER, LinuxInputController


def test_stage6_fts5_memory_search(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "fts.db")
    store.upsert_memory("project", "paradox_stack", "FastAPI Wayland GTK3 Mini-Dock")
    store.upsert_memory("user_info", "language", "Tamil and English")
    hits = store.search_memories("Wayland Mini-Dock")
    assert any(h["key"] == "paradox_stack" for h in hits)


def test_stage6_dev_grep_repomap_and_bwrap_code_exec(tmp_path: Path, monkeypatch) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("class Engine:\n    def run(self):\n        return 42\n", encoding="utf-8")
    monkeypatch.setattr("paradox.tools.dev_tools.Path.home", lambda: tmp_path)

    store = MemoryStore(db_path=tmp_path / "dev.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")

    g = asyncio.run(registry.execute("GREP_FILES", {"pattern": "Engine", "project_dir": str(proj)}))
    assert g.ok is True and g.data["matches"][0]["line"] == 1

    rm = asyncio.run(registry.execute("REPO_MAP", {"project_dir": str(proj)}))
    assert rm.ok is True and "class Engine" in rm.summary

    gated = asyncio.run(registry.execute("CODE_EXEC", {"code": "print(2+2)", "project_dir": str(proj)}, confirmed=False))
    assert gated.requires_confirmation is True

    res = asyncio.run(registry.execute("CODE_EXEC", {"code": "print(2+2)", "project_dir": str(proj)}, confirmed=True))
    assert res.ok is True and "4" in res.data["output"]


def test_stage6_wayland_unicode_typing_scroll_and_phone_tools(tmp_path: Path) -> None:
    assert ast.parse(_PORTAL_INPUT_WORKER) is not None
    assert "NotifyPointerAxis" in _PORTAL_INPUT_WORKER

    ctrl = LinuxInputController()
    with (
        patch.object(ctrl, "is_wayland", return_value=True),
        patch("paradox.tools.clipboard_tools.write_clipboard_sync", return_value={"ok": True}),
        patch.object(ctrl, "press_key", return_value=(True, "")) as mock_key,
    ):
        ok, err = ctrl.type_text("வணக்கம்")
    assert ok is True and err == ""
    mock_key.assert_called_once_with("ctrl+v")

    store = MemoryStore(db_path=tmp_path / "ph.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")
    gated = asyncio.run(registry.execute("PHONE_TAP", {"x": 100, "y": 200}, confirmed=False))
    assert gated.requires_confirmation is True

    def _fake_adb(cmd, **kw):
        joined = " ".join(cmd)
        if "devices" in joined:
            return type("P", (), {"returncode": 0, "stdout": "List of devices attached\nEMU1\tdevice model:Pixel\n", "stderr": ""})()
        return type("P", (), {"returncode": 0, "stdout": "android.title=WhatsApp\nandroid.text=Hi\n", "stderr": ""})()

    with (
        patch("paradox.tools.phone_tools.shutil.which", return_value="/usr/bin/adb"),
        patch("paradox.tools.phone_tools.subprocess.run", side_effect=_fake_adb),
    ):
        notif = asyncio.run(registry.execute("PHONE_NOTIFICATIONS", {}))
    assert notif.ok is True
    assert "WhatsApp" in notif.summary
