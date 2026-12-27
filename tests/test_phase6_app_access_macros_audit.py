"""Tests for Phase 6 Deep App Access (AT-SPI2, MPRIS2, window/target launch), macros, audit log, and plugins."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from paradox.apps.atspi_bridge import click_app_element, type_into_app_element, window_action
from paradox.apps.mpris import _parse_dbus_names, control_media, list_media_players
from paradox.memory.store import MemoryStore
from paradox.server.app import create_app
from paradox.tools import build_default_registry
from paradox.tools.app_control import DesktopApp
from paradox.tools.deep_app_tools import _build_launch_argv


def test_atspi_click_type_and_window_action_with_mock() -> None:
    class _FakeInput:
        def __init__(self) -> None:
            self.clicks: list[tuple[int, int]] = []
            self.typed: list[str] = []
            self.keys: list[str] = []

        def click(self, x: int, y: int) -> bool:
            self.clicks.append((x, y))
            return True

        def type_text(self, txt: str) -> bool:
            self.typed.append(txt)
            return True

        def press_key(self, key: str) -> bool:
            self.keys.append(key)
            return True

    fake_input = _FakeInput()

    with patch(
        "paradox.apps.atspi_bridge._run_atspi_worker",
        return_value={
            "ok": True,
            "acted_via_atspi": True,
            "action_name": "click",
            "element": {"app": "Files", "role": "push button", "name": "Downloads", "cx": 120, "cy": 240},
        },
    ):
        clicked = asyncio.run(click_app_element("Files", "Downloads", input_ctrl=fake_input))
    assert clicked["ok"] is True
    assert clicked["acted_via_atspi"] is True

    # Fallback click when AT-SPI action isn't exposed directly
    with patch(
        "paradox.apps.atspi_bridge._run_atspi_worker",
        return_value={
            "ok": True,
            "acted_via_atspi": False,
            "action_name": "",
            "element": {"app": "Chrome", "role": "entry", "name": "Search", "cx": 400, "cy": 90},
        },
    ):
        typed = asyncio.run(type_into_app_element("Chrome", "Search", "python docs", submit=True, input_ctrl=fake_input))
    assert typed["ok"] is True
    assert typed["typed_via_input"] is True
    assert fake_input.clicks == [(400, 90)]
    assert fake_input.typed == ["python docs"]
    assert fake_input.keys == ["Return"]

    with (
        patch("paradox.apps.atspi_bridge.shutil.which", side_effect=lambda cmd: f"/usr/bin/{cmd}"),
        patch("paradox.apps.atspi_bridge.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")),
    ):
        win_res = window_action("Chrome", "maximize")
    assert win_res["ok"] is True
    assert win_res["action"] == "maximize"


def test_mpris2_media_control_and_target_launch() -> None:
    assert _parse_dbus_names("(['org.mpris.MediaPlayer2.spotify', 'org.mpris.MediaPlayer2.chromium.instance77'],)") == [
        "org.mpris.MediaPlayer2.chromium.instance77",
        "org.mpris.MediaPlayer2.spotify",
    ]

    def _fake_gdbus(cmd, **kwargs):
        joined = " ".join(cmd)
        if "ListNames" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="(['org.mpris.MediaPlayer2.spotify'],)", stderr="")
        if "GetAll" in joined:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="({'PlaybackStatus': <'Playing'>, 'xesam:title': <'Time'>, 'xesam:artist': <['Hans Zimmer']>},)",
                stderr="",
            )
        if "Identity" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="(<'Spotify'>,)", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="()", stderr="")

    with (
        patch("paradox.apps.mpris._find_gdbus", return_value="/usr/bin/gdbus"),
        patch("paradox.apps.mpris.subprocess.run", side_effect=_fake_gdbus),
    ):
        listed = asyncio.run(list_media_players())
        assert listed["ok"] is True
        assert listed["players"][0]["player"] == "Spotify"
        assert listed["players"][0]["title"] == "Time"

        toggled = asyncio.run(control_media("pause", "spotify"))
    assert toggled["ok"] is True
    assert toggled["action"] == "Pause"

    argv = _build_launch_argv("/usr/bin/code --unity-launch %F", "/home/logith/Downloads/paradox")
    assert argv == ["/usr/bin/code", "--unity-launch", "/home/logith/Downloads/paradox"]


def test_deep_app_tools_macros_audit_and_plugins(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "p6.db")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    (plugins_dir / "custom_ping.py").write_text(
        """
from paradox.tools.base import ToolResult, ToolSpec

def register(registry, context):
    registry.register(ToolSpec(
        name="PLUGIN_PING",
        category="plugin",
        description="Custom test plugin tool",
        parameters={},
        handler=lambda: ToolResult(ok=True, tool="PLUGIN_PING", summary="pong from plugin"),
    ))
""",
        encoding="utf-8",
    )

    registry = build_default_registry(store, plugins_dir=plugins_dir)
    assert registry.get("PLUGIN_PING") is not None
    ping = asyncio.run(registry.execute("PLUGIN_PING", {}))
    assert ping.ok is True

    # Sensitive button inside APP_CLICK_ELEMENT must require confirmation
    gated = asyncio.run(
        registry.execute("APP_CLICK_ELEMENT", {"app_name": "Files", "element_name": "Delete Folder"}, confirmed=False)
    )
    assert gated.ok is False
    assert gated.requires_confirmation is True

    # APP_OPEN_TARGET launches matched desktop app cleanly
    fake_app = DesktopApp(
        desktop_id="code.desktop",
        name="Visual Studio Code",
        exec_cmd="code %F",
        generic_name="Code Editor",
        comment="Edit code",
        keywords="vscode",
        path=tmp_path / "code.desktop",
    )
    with (
        patch("paradox.tools.deep_app_tools.AppDiscovery.find_best", return_value=[fake_app]),
        patch("paradox.tools.deep_app_tools.subprocess.Popen") as popen_mock,
    ):
        opened = asyncio.run(registry.execute("APP_OPEN_TARGET", {"app_name": "vscode", "target": str(tmp_path)}))
    assert opened.ok is True
    assert popen_mock.called

    # Save & run a reusable workflow macro, then check audit_log
    saved = asyncio.run(
        registry.execute(
            "MACRO_SAVE",
            {
                "name": "Morning Check",
                "description": "Verify plugin ping & system info",
                "steps": [{"tool": "PLUGIN_PING", "args": {}}, {"tool": "SYSTEM_INFO", "args": {}}],
            },
        )
    )
    assert saved.ok is True
    ran = asyncio.run(registry.execute("MACRO_RUN", {"name": "morning_check"}))
    assert ran.ok is True
    assert len(ran.data["results"]) == 2

    aud = asyncio.run(registry.execute("AUDIT_LOG", {"limit": 10}))
    assert aud.ok is True
    logged_names = {e["tool_name"] for e in aud.data["entries"]}
    assert {"PLUGIN_PING", "APP_OPEN_TARGET", "MACRO_SAVE", "MACRO_RUN", "SYSTEM_INFO"}.issubset(logged_names)

    # Secrets must be redacted in audit_log too
    store.add_audit_entry(tool_name="SELF_CONFIGURE_EMAIL", category="self_config", ok=True, summary="Saved", args={"app_password": "secret123"})
    latest = store.list_audit_entries(limit=1)[0]
    assert latest["args"]["app_password"] == "••••••••"


def test_server_phase6_endpoints(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "srv6.db",
        settings_path=tmp_path / "settings.json",
        env_path=tmp_path / ".env",
        plugins_dir=tmp_path / "plugins",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        enable_telemetry_loop=False,
    )

    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["phase"] in {"6.0", "7.0", "8.0"}
        assert h["tools_count"] >= 64
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {
            "APP_WINDOWS",
            "APP_INSPECT_UI",
            "APP_CLICK_ELEMENT",
            "APP_TYPE_INTO",
            "APP_OPEN_TARGET",
            "MEDIA_CONTROL",
            "WINDOW_ACTION",
            "MACRO_SAVE",
            "MACRO_LIST",
            "MACRO_RUN",
            "MACRO_DELETE",
            "AUDIT_LOG",
        }.issubset(names)

        with (
            patch("paradox.server.app.list_desktop_windows", return_value={"ok": True, "atspi_ok": True, "windows": [{"app": "Chrome", "title": "Docs", "active": True}]}),
            patch("paradox.server.app.list_media_players", return_value={"ok": True, "players": [{"player": "Spotify", "status": "Playing", "title": "Song"}]}),
        ):
            w_res = client.get("/api/apps/windows")
        assert w_res.status_code == 200
        assert w_res.json()["windows"][0]["app"] == "Chrome"
        assert w_res.json()["media_players"][0]["player"] == "Spotify"

        m_post = client.post(
            "/api/macros",
            json={
                "name": "health_macro",
                "description": "Check system stats",
                "steps": [{"tool": "SYSTEM_INFO", "args": {}}],
            },
        )
        assert m_post.status_code == 200
        m_run = client.post("/api/macros/health_macro/run")
        assert m_run.status_code == 200
        assert m_run.json()["ok"] is True

        audit_res = client.get("/api/audit?limit=10").json()
        assert any(e["tool_name"] == "SYSTEM_INFO" for e in audit_res["entries"])


def test_app_type_into_tuple_unwrap_and_vision_fallback(tmp_path: Path) -> None:
    from paradox.ai.router import ModelRouter
    from paradox.config import ParadoxSettings
    from paradox.vision.camera import CameraManager
    from paradox.vision.input_ctrl import LinuxInputController
    from paradox.vision.screen import ScreenCaptureManager

    # 1. Tuple (False, err) from LinuxInputController must not be treated as truthy True
    ctrl = LinuxInputController()
    with (
        patch(
            "paradox.apps.atspi_bridge._run_atspi_worker",
            return_value={
                "ok": True,
                "acted_via_atspi": False,
                "element": {"app": "Chrome", "role": "entry", "name": "Search", "cx": 400, "cy": 90},
            },
        ),
        patch.object(ctrl, "click", return_value=(False, "Portal declined")),
    ):
        failed = asyncio.run(type_into_app_element("Chrome", "Search", "https://youtube.com", input_ctrl=ctrl))
    assert failed["ok"] is False
    assert "Portal declined" in failed["error"]

    # 2. When AT-SPI returns atspi_empty=True (Chrome on Wayland), APP_TYPE_INTO falls back to Vision
    store = MemoryStore(db_path=tmp_path / "vis_app.db")
    router = ModelRouter(ParadoxSettings())
    screen_mgr = ScreenCaptureManager(output_dir=tmp_path / "shots")
    camera_mgr = CameraManager(output_dir=tmp_path / "cam")
    registry = build_default_registry(
        store,
        router=router,
        screen_mgr=screen_mgr,
        input_ctrl=ctrl,
        camera_mgr=camera_mgr,
    )

    bad_placeholder = asyncio.run(
        registry.execute(
            "APP_TYPE_INTO",
            {"app_name": "Google Chrome", "element_name": "search", "text": "PASTE_FROM_CLIPBOARD"},
        )
    )
    assert bad_placeholder.ok is False

    with (
        patch(
            "paradox.apps.atspi_bridge._run_atspi_worker",
            return_value={"ok": False, "atspi_empty": True, "error": "Input element 'Search or type URL' not found in 'Google Chrome' (0 accessible UI elements exposed)."},
        ),
        patch(
            "paradox.vision.screen.VisionScreenAnalyzer.identify_ui_target",
            return_value={"found": True, "x": 450, "y": 88, "confidence": 0.95},
        ),
        patch.object(ctrl, "click", return_value=(True, "")) as mock_click,
        patch.object(ctrl, "type_code_text", return_value=(True, "")) as mock_type,
        patch.object(ctrl, "press_key", return_value=(True, "")) as mock_key,
    ):
        res = asyncio.run(
            registry.execute(
                "APP_TYPE_INTO",
                {"app_name": "Google Chrome", "element_name": "Search or type URL", "text": "https://www.youtube.com", "submit": True},
            )
        )
    assert res.ok is True
    assert res.data["backend"] == "vision_fallback"
    mock_click.assert_called_once_with(450, 88, "left")
    mock_type.assert_called_once_with("https://www.youtube.com")
    mock_key.assert_called_once_with("enter")


def test_switch_window_wayland_atspi_and_vision_fallback(tmp_path: Path) -> None:
    from paradox.ai.router import ModelRouter
    from paradox.config import ParadoxSettings
    from paradox.vision.camera import CameraManager
    from paradox.vision.input_ctrl import LinuxInputController
    from paradox.vision.screen import ScreenCaptureManager

    store = MemoryStore(db_path=tmp_path / "sw.db")
    router = ModelRouter(ParadoxSettings())
    screen_mgr = ScreenCaptureManager(output_dir=tmp_path / "shots")
    ctrl = LinuxInputController()
    camera_mgr = CameraManager(output_dir=tmp_path / "cam")
    registry = build_default_registry(
        store,
        router=router,
        screen_mgr=screen_mgr,
        input_ctrl=ctrl,
        camera_mgr=camera_mgr,
    )

    # 1. wmctrl returns nothing (Wayland-native Chrome), AT-SPI detects Chrome and focuses it
    with (
        patch("paradox.apps.atspi_bridge._list_wmctrl_windows", return_value=[]),
        patch(
            "paradox.apps.atspi_bridge._run_atspi_worker",
            return_value={
                "ok": True,
                "matched": True,
                "app": "Google Chrome",
                "title": "New Tab - Google Chrome",
                "already_active": False,
                "focused": True,
                "bbox": [0, 0, 1475, 832],
            },
        ),
    ):
        sw_ok = asyncio.run(registry.execute("SWITCH_WINDOW", {"title_query": "Chrome"}))
    assert sw_ok.ok is True
    assert sw_ok.data["backend"] == "atspi"

    # 2. GNOME Wayland blocks grab_focus (focused=False), Vision clicks Chrome icon on dock/window
    with (
        patch("paradox.apps.atspi_bridge._list_wmctrl_windows", return_value=[]),
        patch(
            "paradox.apps.atspi_bridge._run_atspi_worker",
            return_value={
                "ok": True,
                "matched": True,
                "app": "Google Chrome",
                "title": "New Tab - Google Chrome",
                "already_active": False,
                "focused": False,
                "bbox": [0, 0, 1475, 832],
            },
        ),
        patch(
            "paradox.vision.screen.VisionScreenAnalyzer.identify_ui_target",
            return_value={"found": True, "x": 36, "y": 210, "confidence": 0.91},
        ),
        patch.object(ctrl, "click", return_value=(True, "")) as mock_click,
    ):
        sw_vis = asyncio.run(registry.execute("SWITCH_WINDOW", {"title_query": "Chrome"}))
    assert sw_vis.ok is True
    assert sw_vis.data["backend"] == "vision_click"
    mock_click.assert_called_once_with(36, 210, "left")
