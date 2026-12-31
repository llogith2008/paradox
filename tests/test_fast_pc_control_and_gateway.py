"""Tests for full-speed cursor batching, persistent terminal routing, tiered safety, and /api/pc MCP gateway."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from paradox.server.app import create_app
from paradox.planner.engine import TaskPlanner
from paradox.tools.base import ToolRegistry
from paradox.tools.dev_tools import register_dev_tools
from paradox.tools.node_tools import register_node_tools
from paradox.tools.safety_probe import DEFAULT_SAFETY_PROBE, classify_terminal_command
from paradox.tools.vision_tools import register_vision_tools


class _StubNodeBridge:
    def __init__(self, caps: list[str] | None = None) -> None:
        self.default_target = "dev-win11"
        self.safety_probe = DEFAULT_SAFETY_PROBE
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.terminal_calls: list[dict[str, Any]] = []
        self.batch_calls: list[list[dict[str, Any]]] = []
        self.vis_calls: list[bool] = []
        self._caps = caps if caps is not None else ["batch_actions", "persistent_terminal", "exclude_from_capture", "local_overlay"]

    def should_use_laptop(self) -> bool:
        return True

    def is_remote_target_active(self) -> bool:
        return True

    def get_session(self) -> Any:
        return SimpleNamespace(device_id=self.default_target, metadata={"capabilities": self._caps})

    def session_has_capability(self, cap: str, device_id: str | None = None) -> bool:
        return cap in self._caps

    def list_sessions(self) -> list[dict[str, Any]]:
        return [{"device_id": self.default_target, "connected": True, "capabilities": self._caps}]

    async def send_window_visibility(self, visible: bool, reason: str = "") -> bool:
        self.vis_calls.append(bool(visible))
        return True

    async def call_tool(self, device_id: str | None, action: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.calls.append((action, dict(args)))
        return {"ok": True, "device_id": self.default_target, "data": {"ok": True, "action": action, **args}}

    async def call_batch(self, steps: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        self.batch_calls.append(list(steps))
        return {
            "ok": True,
            "device_id": self.default_target,
            "data": {"ok": True, "executed": len(steps), "total": len(steps), "elapsed_ms": 14, "results": []},
        }

    async def terminal_exec(self, command: str, **kwargs: Any) -> dict[str, Any]:
        self.terminal_calls.append({"command": command, **kwargs})
        return {
            "ok": True,
            "device_id": self.default_target,
            "data": {
                "session_id": kwargs.get("session_id", "default"),
                "cwd": kwargs.get("cwd") or r"C:\Users\logit",
                "exit_code": 0,
                "stdout": f"ran: {command}\n",
                "stderr": "",
                "timed_out": False,
                "elapsed_ms": 12,
            },
        }


def test_safety_probe_windows_blocks_and_terminal_tiers() -> None:
    assert classify_terminal_command("git status") == "read_only"
    assert classify_terminal_command("dir") == "read_only"
    assert classify_terminal_command("Get-ChildItem") == "read_only"
    assert classify_terminal_command("pwd") == "read_only"

    assert classify_terminal_command("mkdir new_folder") == "mutating"
    assert classify_terminal_command("dir > out.txt") == "mutating"
    assert classify_terminal_command("git status && del foo.txt") == "mutating"

    assert classify_terminal_command("rm -rf /") == "blocked"
    assert classify_terminal_command("diskpart") == "blocked"
    assert classify_terminal_command("format c:") == "blocked"
    assert classify_terminal_command(r"Remove-Item -Recurse -Force C:\*") == "blocked"
    assert classify_terminal_command(r"reg delete HKLM\SOFTWARE\Test") == "blocked"


def test_run_terminal_tiered_policy_and_code_exec_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    nb = _StubNodeBridge()
    reg = ToolRegistry()
    register_node_tools(reg, nb)
    register_dev_tools(reg, node_bridge=nb)

    async def _run() -> None:
        monkeypatch.setenv("PARADOX_PC_TERMINAL_MODE", "tiered")
        # Tier 0: read-only runs immediately without confirmation
        r_ro = await reg.execute("RUN_TERMINAL", {"command": "git status"})
        assert r_ro.ok is True and r_ro.requires_confirmation is False
        assert len(nb.terminal_calls) == 1

        # Tier 1: mutating requires confirmation
        r_mut = await reg.execute("RUN_TERMINAL", {"command": "mkdir test_dir"})
        assert r_mut.ok is False and r_mut.requires_confirmation is True

        # Confirmed mutating executes cleanly
        r_mut_ok = await reg.execute("RUN_TERMINAL", {"command": "mkdir test_dir"}, confirmed=True)
        assert r_mut_ok.ok is True and len(nb.terminal_calls) == 2

        # Tier 2: catastrophic is hard-blocked even before confirmation
        r_blk = await reg.execute("RUN_TERMINAL", {"command": "diskpart"})
        assert r_blk.ok is False and r_blk.requires_confirmation is False
        assert r_blk.data.get("blocked") is True or (r_blk.data.get("safety_probe") or {}).get("action") == "block"

        # Trusted session mode allows non-catastrophic commands directly
        monkeypatch.setenv("PARADOX_PC_TERMINAL_MODE", "trusted_session")
        r_trust = await reg.execute("RUN_TERMINAL", {"command": "mkdir trusted_dir"})
        assert r_trust.ok is True

        # CODE_EXEC routes to paired laptop when confirmed
        r_code = await reg.execute("CODE_EXEC", {"code": "print(42)", "language": "python"}, confirmed=True)
        assert r_code.ok is True and r_code.data.get("remote") is True

    asyncio.run(_run())


def test_fast_click_and_planner_auto_batching() -> None:
    nb = _StubNodeBridge()
    reg = ToolRegistry()
    fake_router = SimpleNamespace()
    fake_screen = SimpleNamespace(output_dir=Path("."))
    fake_input = SimpleNamespace()
    fake_cam = SimpleNamespace()
    register_vision_tools(
        reg,
        router=fake_router,  # type: ignore[arg-type]
        screen_mgr=fake_screen,  # type: ignore[arg-type]
        input_ctrl=fake_input,  # type: ignore[arg-type]
        camera_mgr=fake_cam,  # type: ignore[arg-type]
        node_bridge=nb,
    )

    async def _run() -> None:
        # 1. Fast coordinate click skips hide/unhide and screenshots
        r_fast = await reg.execute("CLICK_SCREEN", {"x": 300, "y": 200, "fast": True})
        assert r_fast.ok is True and r_fast.data["fast"] is True and r_fast.data["verified"] is False
        assert nb.vis_calls == []
        assert any(a == "click" and args.get("fast") is True for a, args in nb.calls)

        # 2. TaskPlanner auto-coalesces consecutive input steps into ONE batch_actions call!
        planner = TaskPlanner(registry=reg, router=fake_router)  # type: ignore[arg-type]
        task, _reply = await planner.run_plan(
            goal="Fast UI input",
            raw_steps=[
                {"tool": "CLICK_SCREEN", "args": {"x": 120, "y": 240}},
                {"tool": "TYPE_TEXT", "args": {"text": "hello world"}},
                {"tool": "PRESS_KEY", "args": {"keys": "enter"}},
            ],
            language="english",
            source="text",
            system_prompt="",
            skip_llm_summary=True,
        )
        assert task.status == "completed"
        assert len(nb.batch_calls) == 1
        assert [s["action"] for s in nb.batch_calls[0]] == ["click", "type_text", "press_key"]

    asyncio.run(_run())


def test_pc_gateway_rest_and_mcp_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARADOX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PARADOX_API_TOKEN", "gw-secret-token")
    monkeypatch.setenv("PARADOX_PC_TERMINAL_MODE", "tiered")

    app = create_app(
        db_path=tmp_path / "memory.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )
    stub = _StubNodeBridge()
    # Swap app's node_bridge methods onto the live bridge instance for clean end-to-end HTTP testing
    nb = app.state.paradox["node_bridge"]
    nb.default_target = stub.default_target
    nb.is_remote_target_active = stub.is_remote_target_active
    nb.list_sessions = stub.list_sessions
    nb.call_tool = stub.call_tool
    nb.call_batch = stub.call_batch
    nb.terminal_exec = stub.terminal_exec

    with TestClient(app) as client:
        # Unauthenticated request is rejected (strict auth on /api/pc/*)
        assert client.get("/api/pc/status").status_code == 401

        hdrs = {"Authorization": "Bearer gw-secret-token"}
        st = client.get("/api/pc/status", headers=hdrs)
        assert st.status_code == 200 and st.json()["connected"] is True

        # Batch endpoint
        b = client.post(
            "/api/pc/batch",
            headers=hdrs,
            json={"steps": [{"action": "move_mouse", "args": {"x": 10, "y": 20}}, {"action": "press_key", "args": {"keys": "enter"}}]},
        )
        assert b.status_code == 200 and b.json()["ok"] is True

        # Terminal tiered safety via REST
        t_ro = client.post("/api/pc/terminal", headers=hdrs, json={"command": "git status"})
        assert t_ro.status_code == 200 and t_ro.json()["ok"] is True

        t_mut = client.post("/api/pc/terminal", headers=hdrs, json={"command": "mkdir foo"})
        assert t_mut.status_code == 200 and t_mut.json()["requires_confirmation"] is True

        t_blk = client.post("/api/pc/terminal", headers=hdrs, json={"command": "diskpart"})
        assert t_blk.status_code == 200 and t_blk.json()["blocked"] is True

        # MCP JSON-RPC 2.0 initialize + tools/list + tools/call
        init_r = client.post("/api/pc/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_r.status_code == 200 and init_r.json()["result"]["serverInfo"]["name"] == "paradox-pc-gateway"

        list_r = client.post("/api/pc/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in list_r.json()["result"]["tools"]}
        assert {"pc_status", "pc_click", "pc_type", "pc_key", "pc_batch", "pc_terminal"} <= tool_names

        call_r = client.post(
            "/api/pc/mcp",
            headers=hdrs,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pc_terminal", "arguments": {"command": "pwd"}}},
        )
        assert call_r.status_code == 200 and call_r.json()["result"]["isError"] is False


def test_modal_qwen_provider_and_skydive_cursor_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from paradox.ai.base import ModelResponse
    from paradox.ai.modal_qwen_provider import ModalQwenProvider
    from paradox.memory.context import _match_fast_path_plan
    from paradox.runtime.skydive_cursor import SkydiveCursorAgent

    # 1. ModalQwenProvider sends Modal Proxy Auth headers & Bearer token
    prov = ModalQwenProvider(
        base_url="https://example.modal.direct",
        api_key="mk-test",
        proxy_token_id="wk-id",
        proxy_token_secret="ws-sec",
        default_model="qwen4-35b-a3b",
    )
    assert prov.is_configured() is True
    hdrs = prov._headers()
    assert hdrs["Authorization"] == "Bearer mk-test"
    assert hdrs["Modal-Key"] == "wk-id"
    assert hdrs["Modal-Secret"] == "ws-sec"

    # 2. Pure "open chrome" uses Role 1 native OPEN_APP (zero taskbar misclicks); compound GUI uses SKYDIVE_CURSOR_TASK
    monkeypatch.setenv("PARADOX_CURSOR_FIRST", "1")
    fp = _match_fast_path_plan("open chrome")
    assert fp is not None and fp["steps"][0]["tool"] == "OPEN_APP"

    # 3. SkydiveCursorAgent runs closed-loop click/batch -> done
    import io
    from PIL import Image

    b0, b1 = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (64, 64), (20, 20, 20)).save(b0, format="JPEG")
    Image.new("RGB", (64, 64), (220, 220, 220)).save(b1, format="JPEG")
    shots = iter([b0.getvalue(), b1.getvalue(), b1.getvalue()])
    nb = _StubNodeBridge()

    async def _fake_shot(**kwargs: Any):
        return (True, next(shots, b1.getvalue()), 1920, 1080, "live_stream:test", None)

    nb.screenshot_bytes = _fake_shot  # type: ignore[attr-defined]

    replies = iter([
        ModelResponse(text='{"action":"batch","actions":[{"action":"click","x":500,"y":500},{"action":"type","text":"hi","press_enter":true}]}', provider="modal_qwen", model="qwen4-35b-a3b", latency_ms=120),
        ModelResponse(text='{"action":"done","summary":"Clicked and typed hi"}', provider="modal_qwen", model="qwen4-35b-a3b", latency_ms=90),
    ])

    class _FakeRouter:
        async def analyze_image(self, **kwargs: Any) -> ModelResponse:
            return next(replies)

    agent = SkydiveCursorAgent(router=_FakeRouter(), node_bridge=nb)  # type: ignore[arg-type]
    res = asyncio.run(agent.run_goal("click box and type hi", max_steps=4))
    assert res["ok"] is True and res["done"] is True
    assert len(nb.batch_calls) == 1
    assert [s["action"] for s in nb.batch_calls[0]] == ["click", "type_text", "press_key"]


def test_flashcua_ril_streaming_and_device_reuse(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import base64
    from paradox.memory.context import _match_fast_path_plan
    from paradox.planner.ril import parse_ril_command
    from paradox.runtime.skydive_cursor import SkydiveCursorAgent, parse_ril_items
    from paradox.server.auth import AuthStore

    # 1. RIL verbs: move, drag, draw, done
    assert parse_ril_command("move 250,500")["tool"] == "MOVE_MOUSE"
    assert parse_ril_command("drag 100,200 300,400")["tool"] == "DRAG_MOUSE"
    draw_cmd = parse_ril_command("draw 400,450 500,330 600,450 400,450")
    assert draw_cmd is not None and draw_cmd["tool"] == "DRAW_PATH" and len(draw_cmd["args"]["points"]) == 4
    done_cmd = parse_ril_command('done "House drawn"')
    assert done_cmd is not None and done_cmd["tool"] == "DONE" and done_cmd["args"]["summary"] == "House drawn"
    assert len(parse_ril_items('«open mspaint» «done "opened"»')) == 2

    # 2. Cursor-first fast path uses 16-step budget
    monkeypatch.setenv("PARADOX_CURSOR_FIRST", "1")
    fp = _match_fast_path_plan("open ms paint and draw a house")
    assert fp is not None and fp["steps"][0]["args"]["max_steps"] == 16

    # 3. Streaming RIL dispatch + fused capture_after + Win+R launch + draw_path + live progress
    import io
    from PIL import Image

    b_before, b_after = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (64, 64), (25, 25, 25)).save(b_before, format="JPEG")
    Image.new("RGB", (64, 64), (235, 235, 235)).save(b_after, format="JPEG")
    nb = _StubNodeBridge()
    capture_flags: list[bool] = []
    fake_jpg_b64 = base64.b64encode(b_after.getvalue()).decode("ascii")

    async def _fake_shot(**kwargs: Any):
        return (True, b_before.getvalue(), 1000, 1000, "live_stream:test", None)

    async def _fake_batch(steps: list[dict[str, Any]], **kwargs: Any):
        nb.batch_calls.append(list(steps))
        capture_flags.append(bool(kwargs.get("capture_after")))
        return {
            "ok": True,
            "device_id": nb.default_target,
            "data": {
                "ok": True,
                "executed": len(steps),
                "total": len(steps),
                "screenshot": {"width": 1000, "height": 1000, "jpeg_b64": fake_jpg_b64},
            },
        }

    nb.screenshot_bytes = _fake_shot  # type: ignore[attr-defined]
    nb.call_batch = _fake_batch  # type: ignore[method-assign]

    stream_turns = iter([
        ['«open ', 'mspaint» ', '«draw 400,450 500,330 600,450»'],
        ['«done "House drawn"»'],
    ])

    class _StreamingRouter:
        last_vision_provider = "modal_qwen/qwen4-35b-a3b"

        async def stream_analyze_image(self, **kwargs: Any):
            for chunk in next(stream_turns):
                yield chunk

    progress_events: list[dict[str, Any]] = []

    async def _on_step(evt: dict[str, Any]) -> None:
        progress_events.append(evt)

    agent = SkydiveCursorAgent(router=_StreamingRouter(), node_bridge=nb)
    res = asyncio.run(agent.run_goal("open ms paint and draw a house", on_step=_on_step))
    assert res["ok"] is True and res["done"] is True
    assert len(nb.batch_calls) == 2
    assert nb.batch_calls[0][0] == {"action": "press_key", "args": {"keys": "win+r"}}
    assert nb.batch_calls[1][0]["action"] == "draw_path"
    assert capture_flags == [False, True]
    assert len(progress_events) == 2

    # 4. Device pairing reuses device_id for same (device_name, os, arch) but rejects stolen pubkey
    store = AuthStore(tmp_path / "auth.db", tmp_path)
    k1 = base64.b64encode(bytes(range(32))).decode("ascii")
    k2 = base64.b64encode(bytes(range(32, 64))).decode("ascii")
    d1 = store.pair_device("LOGITH-PC", "windows", "x86_64", k1, ["batch_actions"])
    d2 = store.pair_device("LOGITH-PC", "windows", "x86_64", k2, ["batch_actions"])
    assert d2["device_id"] == d1["device_id"]
    with pytest.raises(ValueError, match="already paired"):
        store.pair_device("OTHER-PC", "linux", "x86_64", k2, [])

    # 5. VLM image downscaler shrinks 1920x1080 -> 960x540 (~4x visual token reduction)
    import io
    from PIL import Image
    from paradox.ai.modal_qwen_provider import downscale_image_for_vlm

    buf = io.BytesIO()
    Image.new("RGB", (1920, 1080), color=(240, 240, 240)).save(buf, format="JPEG", quality=90)
    small_bytes, out_mime = downscale_image_for_vlm(buf.getvalue(), max_width=960, quality=72)
    assert out_mime == "image/jpeg"
    with Image.open(io.BytesIO(small_bytes)) as sim:
        assert sim.size == (960, 540)

    # 6. Follow-up drawing commands ("in that try to draw a house") & long open commands route directly to SKYDIVE_CURSOR_TASK
    fp2 = _match_fast_path_plan("in that try to draw a house")
    assert fp2 is not None and fp2["steps"][0]["tool"] == "SKYDIVE_CURSOR_TASK"
    fp3 = _match_fast_path_plan("Open ms paint and draw a house and colour it")
    assert fp3 is not None and fp3["steps"][0]["tool"] == "SKYDIVE_CURSOR_TASK"

    # 7. Delta ROI extractor crops only the padded changed region for localized edits
    from paradox.tools.vision_tools import extract_delta_roi

    b_im = Image.new("RGB", (1000, 1000), color=(30, 30, 30))
    a_im = b_im.copy()
    for px in range(420, 520):
        for py in range(420, 520):
            a_im.putpixel((px, py), (255, 255, 255))
    b_buf, a_buf = io.BytesIO(), io.BytesIO()
    b_im.save(b_buf, format="JPEG", quality=90)
    a_im.save(a_buf, format="JPEG", quality=90)
    roi_bytes, roi_norm, frac = extract_delta_roi(b_buf.getvalue(), a_buf.getvalue())
    assert roi_bytes is not None and roi_norm is not None and 0.005 < frac < 0.1
    with Image.open(io.BytesIO(roi_bytes)) as rim:
        assert rim.size[0] < 700 and rim.size[1] < 700

    # 8. SkydiveCursorAgent rejects false «done» when 0 steps visibly changed pixels
    nb_flat = _StubNodeBridge()

    async def _flat_shot(**kwargs: Any):
        return (True, b_buf.getvalue(), 1000, 1000, "live_stream:test", None)

    nb_flat.screenshot_bytes = _flat_shot  # type: ignore[attr-defined]

    class _LyingRouter:
        last_vision_provider = "modal_qwen/qwen4-35b-a3b"

        async def stream_analyze_image(self, **kwargs: Any):
            yield '«done "House is drawn"»'

    bad = asyncio.run(SkydiveCursorAgent(router=_LyingRouter(), node_bridge=nb_flat).run_goal("draw a house", max_steps=3))
    assert bad["ok"] is False and "No visible pixel change" in bad["error"]

    # 9. "next open whatsapp ..." and "do again , open ms paint ..." route to SKYDIVE_CURSOR_TASK & coordinate grid annotates cleanly
    fp4 = _match_fast_path_plan('next open whatsapp and send hai to "LOGITH V"')
    assert fp4 is not None and fp4["steps"][0]["tool"] == "SKYDIVE_CURSOR_TASK"
    fp5 = _match_fast_path_plan("do again , open ms paint and draw a house and paint it")
    assert fp5 is not None and fp5["steps"][0]["tool"] == "SKYDIVE_CURSOR_TASK"
    from paradox.tools.vision_tools import annotate_coordinate_grid

    grid_bytes = annotate_coordinate_grid(a_buf.getvalue(), max_width=960)
    assert grid_bytes and grid_bytes != a_buf.getvalue()
    with Image.open(io.BytesIO(grid_bytes)) as gim:
        assert gim.size == (960, 960)

    # 10. CLICK_SCREEN(target="Red swatch", x=0, y=0) resolves target visually instead of blindly clicking (0, 0)
    from paradox.ai.base import ModelResponse

    reg_click = ToolRegistry()
    nb_click = _StubNodeBridge()
    seen_prompts: list[str] = []

    async def _shot_1080(**kwargs: Any):
        return (True, a_buf.getvalue(), 1920, 1080, "live_stream:test", None)

    nb_click.screenshot_bytes = _shot_1080  # type: ignore[attr-defined]

    class _TargetRouter:
        async def analyze_image(self, *, prompt: str, image_bytes: bytes, mime_type: str = "image/jpeg") -> ModelResponse:
            seen_prompts.append(prompt)
            return ModelResponse(
                text='{"found": true, "confidence": 0.95, "x_norm": 500, "y_norm": 100, "element_label": "Red swatch", "reason": "ok"}',
                provider="modal_qwen",
                model="qwen4-35b-a3b",
                latency_ms=40,
            )

    register_vision_tools(
        reg_click,
        router=_TargetRouter(),  # type: ignore[arg-type]
        screen_mgr=SimpleNamespace(),  # type: ignore[arg-type]
        input_ctrl=SimpleNamespace(),  # type: ignore[arg-type]
        camera_mgr=SimpleNamespace(),  # type: ignore[arg-type]
        node_bridge=nb_click,
    )
    click_res = asyncio.run(
        reg_click.execute("CLICK_SCREEN", {"target": "Red swatch", "x": 0, "y": 0, "fast": True, "verify": False})
    )
    assert click_res.ok is True
    assert len(seen_prompts) == 1 and "ruler ticks" in seen_prompts[0]
    click_calls = [args for act, args in nb_click.calls if act == "click"]
    assert click_calls and (click_calls[0]["x"], click_calls[0]["y"]) == (960, 108)

    # 11. Skydive crosshair overlay renders cleanly & UIA hints refresh after «open mspaint»
    cross_bytes = annotate_coordinate_grid(a_buf.getvalue(), cursor_norm=(500, 300), max_width=960)
    assert cross_bytes and cross_bytes != grid_bytes
    with Image.open(io.BytesIO(cross_bytes)) as cim:
        assert cim.size == (960, 960)

    ui_calls = 0
    captured_prompts: list[str] = []
    b_open0, b_open1 = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (64, 64), (10, 10, 10)).save(b_open0, format="JPEG")
    Image.new("RGB", (64, 64), (240, 240, 240)).save(b_open1, format="JPEG")
    nb_ui = _StubNodeBridge(caps=["batch_actions", "inspect_ui"])

    async def _ui_shot(**kwargs: Any):
        return (True, b_open0.getvalue(), 1000, 1000, "live_stream:test", None)

    async def _ui_call_tool(device_id: str | None, action: str, args: dict[str, Any], **kwargs: Any):
        nonlocal ui_calls
        if action == "inspect_ui":
            ui_calls += 1
            return {
                "ok": True,
                "data": {
                    "elements": [
                        {"name": "Fill with color" if ui_calls >= 2 else "Desktop", "norm_rect": [100, 80, 140, 120]}
                    ]
                },
            }
        return {"ok": True, "data": {}}

    async def _ui_batch(steps: list[dict[str, Any]], **kwargs: Any):
        return {
            "ok": True,
            "device_id": nb_ui.default_target,
            "data": {
                "ok": True,
                "executed": len(steps),
                "total": len(steps),
                "screenshot": {"width": 1000, "height": 1000, "jpeg_b64": base64.b64encode(b_open1.getvalue()).decode("ascii")},
            },
        }

    nb_ui.screenshot_bytes = _ui_shot  # type: ignore[attr-defined]
    nb_ui.call_tool = _ui_call_tool  # type: ignore[method-assign]
    nb_ui.call_batch = _ui_batch  # type: ignore[method-assign]

    ui_turns = iter([
        ['«open mspaint» ', '«click 500,300»'],
        ['«click 120,100»'],
        ['«done "filled"»'],
    ])

    class _UiRefreshRouter:
        last_vision_provider = "modal_qwen/qwen4-35b-a3b"

        async def stream_analyze_image(self, *, prompt: str, **kwargs: Any):
            captured_prompts.append(prompt)
            for chunk in next(ui_turns):
                yield chunk

    res_ui = asyncio.run(SkydiveCursorAgent(router=_UiRefreshRouter(), node_bridge=nb_ui).run_goal("open paint and fill", max_steps=4))
    assert res_ui["ok"] is True and res_ui["done"] is True
    assert ui_calls >= 2
    assert any("Last cursor position (magenta crosshair): (500,300)" in p for p in captured_prompts)
    assert any("[1]Fill with color" in p for p in captured_prompts)

    # 12. Thin 2px black door (100x130 perimeter on 1920x1080 white canvas) registers as changed=True
    from PIL import ImageDraw
    from paradox.tools.vision_tools import compute_frame_diff_info

    w_before = Image.new("RGB", (1920, 1080), (255, 255, 255))
    w_after = w_before.copy()
    d = ImageDraw.Draw(w_after)
    d.rectangle([600, 470, 700, 600], outline=(0, 0, 0), width=2)
    wb_buf, wa_buf = io.BytesIO(), io.BytesIO()
    w_before.save(wb_buf, format="JPEG", quality=92)
    w_after.save(wa_buf, format="JPEG", quality=92)
    diff = compute_frame_diff_info(wb_buf.getvalue(), wa_buf.getvalue())
    assert diff["changed"] is True and diff["full_changed"] is True

    # 13. Local click_ui RIL verb parses to CLICK_UI and maps to batch_actions step
    cui_cmd = parse_ril_command('click_ui "Fill with color"')
    assert cui_cmd is not None and cui_cmd["tool"] == "CLICK_UI" and cui_cmd["args"]["name"] == "Fill with color"
    cui_steps = SkydiveCursorAgent(router=None, node_bridge=None)._to_batch_steps(
        {"action": "click_ui", "name": "Fill with color"}, 1920, 1080
    )
    assert cui_steps == [{"action": "click_ui", "args": {"name": "Fill with color", "button": "left", "double": False}}]

    # 14. Set-of-Mark [N] click_id RIL parsing, visual badge overlay, and 2x coarse-to-fine zoom crop
    from paradox.tools.vision_tools import crop_zoom_around

    cid_cmd = parse_ril_command("click_id 3")
    assert cid_cmd is not None and cid_cmd["tool"] == "CLICK_ID" and cid_cmd["args"]["id"] == 3
    som_bytes = annotate_coordinate_grid(
        a_buf.getvalue(),
        som_elements=[{"name": "Red", "norm_rect": [480, 80, 520, 120]}],
        max_width=960,
    )
    assert som_bytes and som_bytes != grid_bytes
    z_bytes, z_norm = crop_zoom_around(a_buf.getvalue(), (500, 300), radius_norm=160)
    assert z_bytes is not None and z_norm == [340, 140, 660, 460]
    cid_agent = SkydiveCursorAgent(router=None, node_bridge=None)
    cid_agent._active_ui_elements = [{"name": "Red", "norm_rect": [480, 80, 520, 120]}]
    assert cid_agent._to_batch_steps({"action": "click_id", "id": 1}, 1000, 1000) == [
        {"action": "click", "args": {"x": 500, "y": 100, "button": "left", "double": False, "fast": True}}
    ]


