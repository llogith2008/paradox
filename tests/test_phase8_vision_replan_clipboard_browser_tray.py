"""Tests for Phase 8: Blender visual self-check, adaptive re-planning, clipboard, browser interact, and mini dock."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from paradox.ai.base import ModelResponse
from paradox.blender import create_blender_model
from paradox.memory.store import MemoryStore
from paradox.planner.engine import TaskPlanner
from paradox.research.interactive_browser import actions_require_confirmation, parse_browser_actions
from paradox.server.app import create_app
from paradox.tools import build_default_registry
from paradox.tools.base import ToolResult, ToolSpec


def test_blender_visual_self_check_refines_geometry(tmp_path: Path) -> None:
    calls: list[str] = []

    class _FakeRouter:
        async def generate(self, *, system_prompt: str, messages, **kw):
            txt = messages[0].content
            calls.append(txt[:40])
            return ModelResponse(
                text="bpy.ops.mesh.primitive_cube_add(size=1.2)",
                provider="gemini",
                model="fake",
                latency_ms=5,
            )

        async def analyze_image(self, *, prompt: str, image_bytes: bytes, mime_type: str = "image/png"):
            return ModelResponse(
                text="NEEDS_FIX: Move torus handle closer to cup wall",
                provider="gemini",
                model="fake-vision",
                latency_ms=5,
            )

    def _fake_blender_run(cmd, **kwargs):
        # Create fake .blend and .png preview referenced in script path
        script_txt = Path(cmd[-1]).read_text(encoding="utf-8")
        for line in script_txt.splitlines():
            if "save_as_mainfile" in line:
                p = line.split("filepath=", 1)[1].rstrip(")").strip().strip('"').strip("'")
                Path(p).write_bytes(b"BLENDER_V5")
            if "scene.render.filepath =" in line:
                p = line.split("=", 1)[1].strip().strip('"').strip("'")
                Path(p).write_bytes(b"\x89PNG\r\n\x1a\nPREVIEW")
        return type("Proc", (), {"returncode": 0, "stdout": "OK", "stderr": ""})()

    with (
        patch("paradox.blender.bridge.find_blender", return_value="/snap/bin/blender"),
        patch("paradox.blender.bridge.subprocess.run", side_effect=_fake_blender_run),
    ):
        res = asyncio.run(
            create_blender_model(
                "cup with handle",
                router=_FakeRouter(),
                open_in_blender=False,
                visual_check=True,
                output_dir=tmp_path,
            )
        )
    assert res["ok"] is True
    assert len(calls) == 2  # initial build + visual-check refinement
    assert "Auto-refined" in res["visual_check"]


def test_adaptive_planner_recovery_succeeds(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "replan.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")

    state = {"unlocked": False}
    registry.register(
        ToolSpec(
            name="FAKE_UNLOCK",
            category="test",
            description="Unlock prerequisite",
            parameters={},
            handler=lambda: (state.update({"unlocked": True}), ToolResult(ok=True, tool="FAKE_UNLOCK", summary="Unlocked."))[1],
        )
    )
    registry.register(
        ToolSpec(
            name="FAKE_WORK",
            category="test",
            description="Needs unlock first",
            parameters={},
            handler=lambda: ToolResult(ok=True, tool="FAKE_WORK", summary="Work completed!") if state["unlocked"] else ToolResult(ok=False, tool="FAKE_WORK", summary="Locked: run FAKE_UNLOCK first", error="Locked"),
        )
    )

    class _FakeRouter:
        async def generate(self, *, system_prompt: str, messages, **kw):
            txt = messages[0].content
            if "Error/Summary: Locked" in txt:
                return ModelResponse(
                    text='```paradox-plan\n{"mode":"plan","goal":"recover","steps":[{"tool":"FAKE_UNLOCK","args":{},"reason":"unlock"},{"tool":"FAKE_WORK","args":{},"reason":"retry"}]}\n```',
                    provider="gemini",
                    model="fake",
                    latency_ms=5,
                )
            return ModelResponse(text="Recovered and completed cleanly.", provider="gemini", model="fake", latency_ms=5)

    planner = TaskPlanner(registry=registry, router=_FakeRouter())  # type: ignore[arg-type]
    task, reply = asyncio.run(
        planner.run_plan(
            goal="Do work",
            raw_steps=[{"tool": "FAKE_WORK", "args": {}, "reason": "attempt"}],
            language="english",
            source="text",
            system_prompt="base",
        )
    )
    assert task.status == "completed"
    assert task.recoveries_used == 1
    assert [s.tool for s in task.steps] == ["FAKE_WORK", "FAKE_UNLOCK", "FAKE_WORK"]
    assert "Recovered" in reply


def test_clipboard_browser_and_tray_tools(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "cb.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins", screenshots_dir=tmp_path / "shots")

    with patch("paradox.tools.clipboard_tools.read_clipboard_sync", return_value={"ok": True, "text": "TypeError: foo()", "backend": "gtk3"}):
        rd = asyncio.run(registry.execute("CLIPBOARD_READ", {}))
    assert rd.ok is True
    assert "TypeError" in rd.summary

    with patch("paradox.tools.clipboard_tools.write_clipboard_sync", return_value={"ok": True, "chars": 11, "backend": "gtk3"}):
        wr = asyncio.run(registry.execute("CLIPBOARD_WRITE", {"text": "Hello World"}))
    assert wr.ok is True

    acts = parse_browser_actions('[{"action":"click","text":"Purchase Order"}]')
    assert actions_require_confirmation(acts, submit=False) is True

    with patch("paradox.tools.web_tools.is_online", return_value=True):
        # SSRF blocked on localhost
        bad_url = asyncio.run(registry.execute("BROWSER_INTERACT", {"url": "http://127.0.0.1:8765/api/health"}))
        assert bad_url.ok is False

        # Sensitive action gated
        gated = asyncio.run(
            registry.execute(
                "BROWSER_INTERACT",
                {"url": "https://example.com", "actions": [{"action": "click", "text": "Submit Form"}]},
                confirmed=False,
            )
        )
        assert gated.requires_confirmation is True

        with patch(
            "paradox.research.interactive_browser.interact_browser_page",
            return_value={
                "ok": True,
                "url": "https://example.com",
                "title": "Example Domain",
                "actions_executed": ["scroll(400)"],
                "content": "Example body",
                "links": [],
                "artifact_url": "/api/vision/artifact/screenshots/browser_1.png",
            },
        ):
            ok_br = asyncio.run(
                registry.execute(
                    "BROWSER_INTERACT",
                    {"url": "https://example.com", "actions": [{"action": "scroll", "pixels": 400}]},
                )
            )
        assert ok_br.ok is True
        assert ok_br.data["title"] == "Example Domain"


def test_server_phase8_health_and_tray_endpoint(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "srv8.db",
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
        assert h["phase"] == "8.0"
        assert h["tools_count"] >= 90
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {"CLIPBOARD_READ", "CLIPBOARD_WRITE", "BROWSER_INTERACT", "TRAY_LAUNCH", "SCREEN_TYPE_ANSWER"}.issubset(names)

        with patch("paradox.server.app.launch_tray_dock", return_value={"ok": True, "applet": "tray_applet.py"}):
            tr = client.post("/api/tray/launch").json()
        assert tr["ok"] is True

    import py_compile
    tray_file = Path(__file__).resolve().parent.parent / "paradox" / "desktop" / "tray_applet.py"
    py_compile.compile(str(tray_file), doraise=True)


def test_type_code_text_auto_indent_and_chunking() -> None:
    from paradox.vision.input_ctrl import LinuxInputController

    ctrl = LinuxInputController()
    sent: list[dict] = []

    with (
        patch.object(ctrl, "is_wayland", return_value=True),
        patch.object(ctrl, "_send_portal_cmd", side_effect=lambda cmd: (sent.append(cmd), (True, ""))[1]),
        patch("paradox.vision.input_ctrl.time.sleep", return_value=None),
    ):
        ok, err = ctrl.type_code_text("def f():\n    return 1", auto_indent_editor=True, delay_ms=5)
        assert ok is True and err == ""
        assert sent == [
            {"op": "type", "text": "def f():", "delay_ms": 5},
            {"op": "key", "keys": "enter"},
            {"op": "key", "keys": "shift+home"},
            {"op": "key", "keys": "backspace"},
            {"op": "type", "text": "    return 1", "delay_ms": 5},
        ]

        sent.clear()
        ok2, _ = ctrl.type_text("a" * 300, delay_ms=4, chunk_size=120)
        assert ok2 is True
        assert [len(c["text"]) for c in sent] == [120, 120, 60]


def test_screen_type_answer_flow_and_integrity_guard(tmp_path: Path) -> None:
    from paradox.ai.router import ModelRouter
    from paradox.config import ParadoxSettings
    from paradox.vision.camera import CameraManager
    from paradox.vision.input_ctrl import LinuxInputController
    from paradox.vision.screen import ScreenCaptureManager

    store = MemoryStore(db_path=tmp_path / "sta.db")
    router = ModelRouter(ParadoxSettings())
    screen_mgr = ScreenCaptureManager(output_dir=tmp_path / "shots")
    input_ctrl = LinuxInputController()
    camera_mgr = CameraManager(output_dir=tmp_path / "cam")
    shot_path = tmp_path / "shots" / "shot.png"
    shot_path.parent.mkdir(parents=True, exist_ok=True)
    shot_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    async def _fake_solve(*, prompt, image_bytes, mime_type="image/png"):
        return ModelResponse(
            text="```python\ndef add(a, b):\n    return a + b\n```",
            provider="gemini",
            model="fake-vision",
            latency_ms=5,
        )

    router.analyze_image = _fake_solve  # type: ignore[method-assign]
    registry = build_default_registry(
        store,
        router=router,
        screen_mgr=screen_mgr,
        input_ctrl=input_ctrl,
        camera_mgr=camera_mgr,
    )

    fake_shot = type("Shot", (), {"ok": True, "path": shot_path, "png_bytes": b"\x89PNGFAKE", "error": ""})()

    with patch.object(screen_mgr, "capture_screen", return_value=fake_shot):
        # 1. Integrity guard refuses proctored/graded exam or CAPTCHA screens
        with patch("paradox.tools.vision_tools.extract_ocr_text", return_value="Proctored Certification Exam - Question 1"):
            refused = asyncio.run(registry.execute("SCREEN_TYPE_ANSWER", {"text": "print(1)"}, confirmed=True))
        assert refused.ok is False
        assert "Refused" in refused.summary

        # 2. Practice page: Vision AI solves code, locates editor, and pauses for confirmation
        with (
            patch("paradox.tools.vision_tools.extract_ocr_text", return_value="Python Practice: Write add(a, b)"),
            patch(
                "paradox.tools.vision_tools.VisionScreenAnalyzer.identify_ui_target",
                return_value={"found": True, "x": 500, "y": 320, "confidence": 0.94},
            ),
        ):
            gated = asyncio.run(
                registry.execute("SCREEN_TYPE_ANSWER", {"target": "code editor", "method": "type"}, confirmed=False)
            )
            assert gated.ok is False
            assert gated.requires_confirmation is True
            assert gated.data["x"] == 500 and gated.data["y"] == 320
            assert gated.data["answer"] == "def add(a, b):\n    return a + b"

        # 3. Confirmed execution clicks editor and types code via real keystrokes
        with (
            patch("paradox.tools.vision_tools.extract_ocr_text", return_value="Python Practice: Write add(a, b)"),
            patch.object(input_ctrl, "click", return_value=(True, "")) as mock_click,
            patch.object(input_ctrl, "type_code_text", return_value=(True, "")) as mock_type,
        ):
            done = asyncio.run(
                registry.execute(
                    "SCREEN_TYPE_ANSWER",
                    {"text": "def add(a, b):\n    return a + b", "x": 500, "y": 320, "method": "type", "auto_indent_editor": True},
                    confirmed=True,
                )
            )
        assert done.ok is True
        assert done.data["method"] == "type"
        mock_click.assert_called_once_with(500, 320, "left")
        mock_type.assert_called_once_with("def add(a, b):\n    return a + b", auto_indent_editor=True)


def test_wayland_portal_worker_syntax_and_click_scaling() -> None:
    import ast
    from paradox.vision.input_ctrl import _PORTAL_INPUT_WORKER, LinuxInputController

    tree = ast.parse(_PORTAL_INPUT_WORKER)
    assert tree is not None
    assert "SelectSources" in _PORTAL_INPUT_WORKER
    assert "NotifyPointerMotion" in _PORTAL_INPUT_WORKER

    ctrl = LinuxInputController()
    sent: list[dict] = []
    with (
        patch.object(ctrl, "is_wayland", return_value=True),
        patch.object(ctrl, "_send_portal_cmd", side_effect=lambda cmd: (sent.append(cmd), (True, ""))[1]),
    ):
        ok, err = ctrl.click(38, 364, "left", screen_w=1920, screen_h=1080)
    assert ok is True and err == ""
    assert sent == [{"op": "click", "x": 38, "y": 364, "button": "left", "screen_w": 1920, "screen_h": 1080}]
