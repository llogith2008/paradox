"""Tests for HKUDS/CLI-Anything & cli-hub safe integration inside PARADOX."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from paradox.apps.cli_anything import find_cli_hub, run_cli_anything, validate_cli_args
from paradox.memory.store import MemoryStore
from paradox.server.app import create_app
from paradox.tools import build_default_registry


def test_cli_hub_binary_and_safety_validation(tmp_path: Path) -> None:
    hub = find_cli_hub()
    assert hub is not None and Path(hub).is_file()

    ok, toks, _ = validate_cli_args('render --output "scene.png" --json')
    assert ok is True
    assert toks == ["render", "--output", "scene.png", "--json"]

    # Saved personal data files & OS paths must be blocked
    for bad_arg in ("~/.paradox/memory.db", "/home/logith/.paradox/.env", "/etc/passwd", "~/Documents/../.paradox/settings.json"):
        bad_ok, _, reason = validate_cli_args(bad_arg)
        assert bad_ok is False
        assert reason


def test_cli_anything_tools_and_confirmation_gates(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "cli.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")

    installed_check = asyncio.run(registry.execute("CLI_HUB_INSTALLED", {}))
    assert installed_check.ok is True
    assert installed_check.data["hub_ready"] is True

    # CLI_HUB_INSTALL must require confirmation
    gated_inst = asyncio.run(registry.execute("CLI_HUB_INSTALL", {"name": "blender"}, confirmed=False))
    assert gated_inst.ok is False
    assert gated_inst.requires_confirmation is True

    # CLI_APP_RUN blocks saved-data arguments and confirmation-gates destructive verbs
    blocked_run = asyncio.run(registry.execute("CLI_APP_RUN", {"name": "blender", "args": "open ~/.paradox/memory.db"}))
    assert blocked_run.ok is False

    gated_del = asyncio.run(registry.execute("CLI_APP_RUN", {"name": "blender", "args": "delete cube"}, confirmed=False))
    assert gated_del.requires_confirmation is True

    # Safe mocked execution parses JSON cleanly without shell=True
    with (
        patch("paradox.apps.cli_anything._resolve_cli_binary", return_value=("/tmp/cli-anything-gimp", "gimp")),
        patch(
            "paradox.apps.cli_anything.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout='{"status": "exported", "width": 800}', stderr=""),
        ),
    ):
        ran = asyncio.run(run_cli_anything("gimp", "info --json", cwd=tmp_path))
    assert ran["ok"] is True
    assert ran["data"]["status"] == "exported"


def test_server_cli_hub_endpoints_and_live_search(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "srv_cli.db",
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
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {"CLI_HUB_SEARCH", "CLI_HUB_INFO", "CLI_HUB_INSTALL", "CLI_HUB_INSTALLED", "CLI_APP_RUN"}.issubset(names)

        st = client.get("/api/cli-hub/status").json()
        assert st["hub_ready"] is True

        srch = client.get("/api/cli-hub/search?q=blender").json()
        assert srch["ok"] is True
        assert any(it.get("name") == "blender" for it in srch["items"])
