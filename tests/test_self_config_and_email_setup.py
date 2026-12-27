"""Tests for PARADOX self-configuration, email setup, memory tools, and secret redaction."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from paradox.config import ParadoxSettings, load_settings, mask_secret, update_env_vars
from paradox.memory.store import MemoryStore
from paradox.planner.engine import ActiveTask, PlannedStep
from paradox.server.app import create_app
from paradox.tools import build_default_registry


def test_update_env_vars_allowlist_and_permissions(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# Keep comment\nGEMINI_API_KEY=AIzaOriginal1234567890\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Unsupported configuration key"):
        update_env_vars({"PATH": "/tmp/hack"}, env_path=env_file, update_process_env=False)

    changed = update_env_vars(
        {"EMAIL_ADDRESS": "user@gmail.com", "EMAIL_APP_PASSWORD": "mysecretpassword"},
        env_path=env_file,
        update_process_env=False,
    )
    assert changed == ["EMAIL_ADDRESS", "EMAIL_APP_PASSWORD"]
    txt = env_file.read_text(encoding="utf-8")
    assert "# Keep comment" in txt
    assert "GEMINI_API_KEY=AIzaOriginal1234567890" in txt
    assert "EMAIL_ADDRESS=user@gmail.com" in txt
    assert "EMAIL_APP_PASSWORD=mysecretpassword" in txt
    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600
    assert mask_secret("abcdefghijklmnop").startswith("ab")
    assert "cdefghijkl" not in mask_secret("abcdefghijklmnop")


def test_self_configure_email_settings_and_memory_tools(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    settings_file = tmp_path / "settings.json"
    store = MemoryStore(db_path=tmp_path / "self.db")
    settings = ParadoxSettings()
    events: list[dict] = []

    registry = build_default_registry(
        store,
        settings=settings,
        settings_path=settings_file,
        env_path=env_file,
        on_settings_updated=lambda payload: events.append(payload),
    )

    with patch.dict(os.environ, {}, clear=False):
        # 1) Confirmation gate must hide raw password
        gated = asyncio.run(
            registry.execute(
                "SELF_CONFIGURE_EMAIL",
                {"email_address": "logith@outlook.com", "app_password": "abcd efgh ijkl mnop"},
                confirmed=False,
            )
        )
        assert gated.ok is False
        assert gated.requires_confirmation is True
        assert "abcd efgh ijkl mnop" not in (gated.confirmation_prompt or "")
        assert "abcdefghijklmnop" not in (gated.confirmation_prompt or "")

        # 2) Confirmed execution writes .env, updates user_info:email memory, and checks IMAP
        with (
            patch("paradox.tools.self_tools.is_online", return_value=True),
            patch("paradox.tools.self_tools._verify_email_connection_sync", return_value={"ok": True, "address": "logith@outlook.com", "imap_host": "outlook.office365.com"}),
        ):
            res = asyncio.run(
                registry.execute(
                    "SELF_CONFIGURE_EMAIL",
                    {"email_address": "logith@outlook.com", "app_password": "abcd efgh ijkl mnop"},
                    confirmed=True,
                )
            )
        assert res.ok is True
        assert res.data["imap_host"] == "outlook.office365.com"
        assert res.data["smtp_host"] == "smtp.office365.com"
        assert res.data["verified_imap"]["ok"] is True
        assert "EMAIL_APP_PASSWORD=abcdefghijklmnop" in env_file.read_text(encoding="utf-8")
        mems = store.list_memories(category="user_info")
        assert any(m["key"] == "email" and m["value"] == "logith@outlook.com" for m in mems)

        # 3) SELF_UPDATE_SETTINGS updates settings.json and notifies HUD callback
        upd = asyncio.run(
            registry.execute(
                "SELF_UPDATE_SETTINGS",
                {"response_verbosity": "concise", "speech_rate": 1.25},
                confirmed=True,
            )
        )
        assert upd.ok is True
        assert len(events) == 1
        reloaded = load_settings(settings_file)
        assert reloaded.response_verbosity == "concise"
        assert reloaded.voice.speech_rate == 1.25

        # 4) SELF_GET_CONFIG returns email status without leaking raw password
        cfg = asyncio.run(registry.execute("SELF_GET_CONFIG", {}))
        assert cfg.ok is True
        assert cfg.data["email"]["address"] == "logith@outlook.com"
        assert cfg.data["email"]["password_configured"] is True
        assert "abcdefghijklmnop" not in str(cfg.data)

        # 5) MEMORY_SAVE / MEMORY_DELETE work while still blocking secrets
        blocked = asyncio.run(registry.execute("MEMORY_SAVE", {"key": "api_key", "value": "secret123"}))
        assert blocked.ok is False
        saved = asyncio.run(registry.execute("MEMORY_SAVE", {"category": "preferences", "key": "editor", "value": "Neovim"}))
        assert saved.ok is True
        deleted = asyncio.run(registry.execute("MEMORY_DELETE", {"key": "editor", "category": "preferences"}, confirmed=True))
        assert deleted.ok is True


def test_task_redaction_and_integrations_api_endpoints(tmp_path: Path) -> None:
    task = ActiveTask(
        task_id="t1",
        goal="Save email",
        language="english",
        source="text",
        steps=[
            PlannedStep(
                index=0,
                tool="SELF_CONFIGURE_EMAIL",
                args={"email_address": "a@b.com", "app_password": "top-secret-password"},
            )
        ],
    )
    dumped = task.to_dict()
    assert dumped["steps"][0]["args"]["email_address"] == "a@b.com"
    assert dumped["steps"][0]["args"]["app_password"] == "••••••••"

    env_file = tmp_path / ".env"
    app = create_app(
        db_path=tmp_path / "srv.db",
        settings_path=tmp_path / "settings.json",
        env_path=env_file,
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        enable_telemetry_loop=False,
    )

    with patch.dict(os.environ, {}, clear=False), TestClient(app) as client:
        with (
            patch("paradox.server.app.is_online", return_value=True),
            patch("paradox.server.app._verify_email_connection_sync", return_value={"ok": True, "address": "logith@gmail.com", "imap_host": "imap.gmail.com"}),
        ):
            post_res = client.post(
                "/api/config/email",
                json={
                    "email_address": "logith@gmail.com",
                    "app_password": "qwer tyui opas dfgh",
                    "verify_connection": True,
                },
            )
        assert post_res.status_code == 200
        body = post_res.json()
        assert body["ok"] is True
        assert body["email"]["address"] == "logith@gmail.com"
        assert body["email"]["imap_host"] == "imap.gmail.com"
        assert body["email"]["password_configured"] is True
        assert "qwertyuiopasdfgh" not in post_res.text

        get_res = client.get("/api/config/integrations")
        assert get_res.status_code == 200
        assert get_res.json()["email"]["address"] == "logith@gmail.com"
        assert "qwertyuiopasdfgh" not in get_res.text

        h = client.get("/api/health").json()
        assert h["tools_count"] >= 52
