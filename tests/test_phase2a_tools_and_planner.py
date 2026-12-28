"""Tests for Phase 2A Linux tools, app discovery, reminders, and task planner."""

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from paradox.ai.base import ModelResponse
from paradox.memory.store import MemoryStore
from paradox.planner.engine import TaskPlanner, parse_confirmation_intent, parse_plan_from_response
from paradox.server.app import create_app
from paradox.tools import AppDiscovery, build_default_registry


def test_app_discovery_from_desktop_entries(tmp_path: Path) -> None:
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    (app_dir / "google-chrome.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Google Chrome\nGenericName=Web Browser\nExec=/usr/bin/google-chrome %U\n",
        encoding="utf-8",
    )
    (app_dir / "hidden.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Hidden Utility\nNoDisplay=true\nExec=/bin/true\n",
        encoding="utf-8",
    )

    discovery = AppDiscovery(search_dirs=(app_dir,))
    matches = discovery.find_best("chrome")
    assert [m.name for m in matches] == ["Google Chrome"]
    assert all(m.name != "Hidden Utility" for m in discovery.scan())


def test_app_discovery_prefers_file_manager_over_color_profiles(tmp_path: Path) -> None:
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    (app_dir / "xfce4-color-settings.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Color Profiles\nExec=xfce4-color-settings\n",
        encoding="utf-8",
    )
    (app_dir / "thunar-bulk-rename.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Bulk Rename\nKeywords=bulk;files;folders;\nExec=thunar --bulk-rename %F\n",
        encoding="utf-8",
    )
    (app_dir / "xfce4-file-manager.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=File Manager\nKeywords=file;manager;folder;\nExec=exo-open --launch FileManager %u\n",
        encoding="utf-8",
    )
    (app_dir / "thunar.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Thunar File Manager\nGenericName=File Manager\nExec=thunar %U\n",
        encoding="utf-8",
    )

    discovery = AppDiscovery(search_dirs=(app_dir,))
    names = [m.name for m in discovery.find_best("Files")]
    assert names[0] in {"File Manager", "Thunar File Manager"}
    assert names.index("File Manager") < names.index("Color Profiles")
    assert names.index("Thunar File Manager") < names.index("Color Profiles")


def test_file_tools_safety_and_confirmation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    store = MemoryStore(db_path=tmp_path / "mem.db")
    registry = build_default_registry(store)

    # Create folder and document inside fake home
    res_dir = asyncio.run(registry.execute("CREATE_FOLDER", {"path": "~/Documents/Notes"}))
    assert res_dir.ok is True

    res_doc = asyncio.run(
        registry.execute(
            "CREATE_DOCUMENT",
            {"filename": "plan.md", "folder": "~/Documents/Notes", "content": "# Phase 2A"},
        )
    )
    assert res_doc.ok is True
    assert (tmp_path / "Documents" / "Notes" / "plan.md").exists()

    # Overwriting existing document requires confirmation
    res_overwrite = asyncio.run(
        registry.execute(
            "CREATE_DOCUMENT",
            {"filename": "plan.md", "folder": "~/Documents/Notes", "content": "# Updated"},
        )
    )
    assert res_overwrite.ok is False
    assert res_overwrite.requires_confirmation is True

    res_confirmed = asyncio.run(
        registry.execute(
            "CREATE_DOCUMENT",
            {"filename": "plan.md", "folder": "~/Documents/Notes", "content": "# Updated"},
            confirmed=True,
        )
    )
    assert res_confirmed.ok is True
    assert (tmp_path / "Documents" / "Notes" / "plan.md").read_text(encoding="utf-8") == "# Updated"

    # Security: block reading /etc/passwd and .env
    res_etc = asyncio.run(registry.execute("READ_TEXT_FILE", {"path": "/etc/passwd"}))
    assert res_etc.ok is False

    (tmp_path / ".env").write_text("SECRET=123", encoding="utf-8")
    res_env = asyncio.run(registry.execute("READ_TEXT_FILE", {"path": "~/.env"}))
    assert res_env.ok is False


def test_store_app_usage_and_reminders(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "mem.db")
    store.record_app_launch("Google Chrome")
    store.record_app_launch("Google Chrome")
    store.record_app_launch("Firefox")
    freq = store.get_frequent_apps()
    assert freq[0]["app_name"] == "Google Chrome"
    assert freq[0]["launch_count"] == 2

    rem = store.add_reminder("Check Linux backups", "8:00 PM")
    assert rem["status"] == "pending"
    assert len(store.list_reminders("pending")) == 1
    assert store.complete_reminder(rem["id"]) is True
    assert len(store.list_reminders("completed")) == 1
    assert store.delete_reminder(rem["id"]) is True


def test_plan_parsing_and_confirmation_intent() -> None:
    raw = '```paradox-plan\n{"mode": "plan", "goal": "Check info", "steps": [{"tool": "SYSTEM_INFO", "args": {}}]}\n```'
    parsed = parse_plan_from_response(raw)
    assert parsed is not None
    assert parsed["goal"] == "Check info"
    assert parsed["steps"][0]["tool"] == "SYSTEM_INFO"

    assert parse_confirmation_intent("Yes") is True
    assert parse_confirmation_intent("pannu") is True
    assert parse_confirmation_intent("Cancel") is False
    assert parse_confirmation_intent("vendam") is False
    assert parse_confirmation_intent("tell me about python decorators") is None


def test_server_phase2a_plan_and_confirmation_flow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    app = create_app(
        db_path=tmp_path / "srv.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )

    calls = {"count": 0}

    async def _fake_generate(*, system_prompt, messages, temperature=None):
        calls["count"] += 1
        last_user = messages[-1].content
        if "RESULTS:" in last_user:
            return ModelResponse(
                text="Done, I created the note and updated it after your confirmation.",
                provider="gemini",
                model="gemini-3.1-flash-lite",
                latency_ms=50,
            )
        if "Create a note" in last_user:
            return ModelResponse(
                text='```paradox-plan\n{"mode":"plan","goal":"Save note","steps":[{"tool":"CREATE_DOCUMENT","args":{"filename":"todo.md","folder":"~/Documents","content":"Step 1"},"reason":"Write note"}]}\n```',
                provider="gemini",
                model="gemini-3.1-flash-lite",
                latency_ms=60,
            )
        return ModelResponse(
            text='```paradox-plan\n{"mode":"plan","goal":"Overwrite note","steps":[{"tool":"CREATE_DOCUMENT","args":{"filename":"todo.md","folder":"~/Documents","content":"Step 2"},"reason":"Overwrite note"}]}\n```',
            provider="gemini",
            model="gemini-3.1-flash-lite",
            latency_ms=60,
        )

    app.state.paradox["router"].generate = _fake_generate

    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["phase"] in {"2A", "2B", "2C", "3A", "3B", "4.0", "6.0", "7.0", "8.0"}
        assert health["tools_count"] >= 14

        tools_res = client.get("/api/tools").json()
        assert any(t["name"] == "OPEN_APP" for t in tools_res["tools"])

        # Step 1: Create new note cleanly
        r1 = client.post("/api/chat", json={"message": "Create a note"})
        assert r1.status_code == 200
        assert r1.json()["task"]["status"] == "completed"
        assert (tmp_path / "Documents" / "todo.md").read_text(encoding="utf-8") == "Step 1"

        # Step 2: Overwrite triggers confirmation gate
        r2 = client.post("/api/chat", json={"message": "Overwrite the note"})
        assert r2.status_code == 200
        assert r2.json()["task"]["status"] == "awaiting_confirmation"

        # Step 3: Approve via /api/tasks/confirm
        r3 = client.post("/api/tasks/confirm", json={"approved": True})
        assert r3.status_code == 200
        assert r3.json()["task"]["status"] == "completed"
        assert (tmp_path / "Documents" / "todo.md").read_text(encoding="utf-8") == "Step 2"

        # Reminders API
        rem = client.post("/api/reminders", json={"title": "Test Phase 2A", "due_at": "9 PM"}).json()
        rem_id = rem["reminder"]["id"]
        assert len(client.get("/api/reminders").json()["reminders"]) == 1
        assert client.delete(f"/api/reminders/{rem_id}").status_code == 200
