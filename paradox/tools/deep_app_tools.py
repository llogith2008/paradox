"""Phase 6 Deep App Access tools: UI tree inspection, element control, window & media control."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from paradox.apps import (
    click_app_element,
    control_media,
    focus_desktop_window,
    inspect_app_ui,
    list_desktop_windows,
    type_into_app_element,
    window_action,
)
from paradox.apps.atspi_bridge import _unwrap_input_result
from paradox.system.telemetry import is_headless_env
from paradox.tools.app_control import AppDiscovery
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_SENSITIVE_BUTTON_RE = re.compile(
    r"\b(delete|remove|erase|format|uninstall|send|pay|purchase|checkout|buy|wipe|reset)\b",
    re.IGNORECASE,
)


def _build_launch_argv(exec_cmd: str, target: str) -> list[str]:
    """Build subprocess argv for opening an app with an optional file, folder, or URL target."""
    tokens = shlex.split(exec_cmd)
    out: list[str] = []
    placed = False
    for tok in tokens:
        if tok in {"%f", "%F", "%u", "%U"}:
            if target and not placed:
                out.append(target)
                placed = True
            continue
        if tok.startswith("%"):
            continue
        out.append(tok)
    if target and not placed:
        out.append(target)
    return out


def register_deep_app_tools(
    registry: ToolRegistry,
    store: Any,
    *,
    input_ctrl: Any = None,
    router: Any = None,
    screen_mgr: Any = None,
) -> None:
    """Register Phase 6 deep Linux desktop app & media automation tools."""
    discovery = AppDiscovery()

    async def _vision_locate_and_click(target_desc: str) -> tuple[bool, int, int, str]:
        if router is None or screen_mgr is None or input_ctrl is None:
            return False, 0, 0, "Vision fallback unavailable."
        from paradox.vision.screen import VisionScreenAnalyzer

        analyzer = VisionScreenAnalyzer(capture=screen_mgr, router=router)
        ident = await analyzer.identify_ui_target(target_desc)
        if not ident.get("found"):
            return False, 0, 0, str(ident.get("reason") or ident.get("error") or "Element not visible on screen.")
        vx, vy = int(ident["x"]), int(ident["y"])
        sw, sh = int(ident.get("width") or 0), int(ident.get("height") or 0)
        click_kw = {"screen_w": sw, "screen_h": sh} if sw > 0 and sh > 0 else {}
        ok_click, click_err = _unwrap_input_result(await asyncio.to_thread(input_ctrl.click, vx, vy, "left", **click_kw))
        if not ok_click:
            return False, vx, vy, click_err or "Failed clicking visually located element."
        return True, vx, vy, ""

    async def app_windows() -> ToolResult:
        res = await list_desktop_windows()
        wins = res.get("windows") or []
        summary_lines = [
            f"{w.get('app')}: {w.get('title')}" + (" [ACTIVE]" if w.get("active") else "")
            for w in wins[:10]
        ]
        return ToolResult(
            ok=True,
            tool="APP_WINDOWS",
            summary=f"Found {len(wins)} open window(s): " + (" | ".join(summary_lines) if summary_lines else "none visible."),
            data=res,
        )

    async def app_inspect_ui(app_name: str = "", max_nodes: int = 60) -> ToolResult:
        res = await inspect_app_ui(app_query=app_name, max_nodes=int(max_nodes))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="APP_INSPECT_UI", summary=str(res.get("error")), error=res.get("error"))
        elems = res.get("elements") or []
        preview = [f"[{e['role']}] {e['name']}" for e in elems[:12] if e.get("name")]
        return ToolResult(
            ok=True,
            tool="APP_INSPECT_UI",
            summary=f"Inspected {len(elems)} UI elements in '{app_name or 'active app'}': " + ", ".join(preview),
            data=res,
        )

    async def app_click_element(
        app_name: str,
        element_name: str,
        role_filter: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        if _SENSITIVE_BUTTON_RE.search(element_name) and not _confirmed:
            return ToolResult(
                ok=False,
                tool="APP_CLICK_ELEMENT",
                summary=f"Confirmation required before clicking '{element_name}' in {app_name}.",
                requires_confirmation=True,
                confirmation_prompt=f"Click '{element_name}' inside '{app_name}'?",
                data={"app_name": app_name, "element_name": element_name},
            )
        res = await click_app_element(
            app_query=app_name,
            element_name=element_name,
            role_filter=role_filter,
            input_ctrl=input_ctrl,
        )
        if not res.get("ok"):
            if res.get("atspi_empty"):
                ok_v, vx, vy, v_err = await _vision_locate_and_click(f"{element_name} in {app_name}".strip())
                if ok_v:
                    return ToolResult(
                        ok=True,
                        tool="APP_CLICK_ELEMENT",
                        summary=f"Clicked '{element_name}' visually at ({vx}, {vy}) inside {app_name} (AT-SPI2 tree was empty).",
                        data={"backend": "vision_fallback", "x": vx, "y": vy, "app": app_name, "element_name": element_name},
                    )
                return ToolResult(
                    ok=False,
                    tool="APP_CLICK_ELEMENT",
                    summary=f"{res.get('error')} Vision fallback also failed: {v_err}",
                    error=v_err or res.get("error"),
                )
            return ToolResult(ok=False, tool="APP_CLICK_ELEMENT", summary=str(res.get("error")), error=res.get("error"))
        el = res.get("element") or {}
        return ToolResult(
            ok=True,
            tool="APP_CLICK_ELEMENT",
            summary=f"Clicked '{el.get('name', element_name)}' ({el.get('role', 'widget')}) inside {el.get('app', app_name)}.",
            data=res,
        )

    async def app_type_into(
        app_name: str,
        element_name: str = "",
        text: str = "",
        submit: bool = False,
    ) -> ToolResult:
        if text.strip() == "PASTE_FROM_CLIPBOARD":
            return ToolResult(
                ok=False,
                tool="APP_TYPE_INTO",
                summary="Placeholder 'PASTE_FROM_CLIPBOARD' cannot be typed literally. Pass the actual URL/text or read the clipboard first with CLIPBOARD_READ.",
                error="Invalid placeholder text.",
            )
        res = await type_into_app_element(
            app_query=app_name,
            element_name=element_name,
            text=text,
            submit=bool(submit),
            input_ctrl=input_ctrl,
        )
        if not res.get("ok"):
            if res.get("atspi_empty") or any(k in app_name.lower() for k in ("chrome", "chromium", "firefox", "brave", "edge", "browser")):
                desc = f"{element_name or 'search bar or text input box'} in {app_name}".strip()
                ok_v, vx, vy, v_err = await _vision_locate_and_click(desc)
                if ok_v:
                    await asyncio.sleep(0.15)
                    typer = getattr(input_ctrl, "type_code_text", input_ctrl.type_text)
                    ok_type, type_err = _unwrap_input_result(await asyncio.to_thread(typer, text))
                    if ok_type and submit:
                        await asyncio.to_thread(input_ctrl.press_key, "enter")
                    if ok_type:
                        return ToolResult(
                            ok=True,
                            tool="APP_TYPE_INTO",
                            summary=f"Located '{element_name or 'input field'}' visually at ({vx}, {vy}) in {app_name} and entered text.",
                            data={"backend": "vision_fallback", "x": vx, "y": vy, "app": app_name, "submitted": bool(submit)},
                        )
                    return ToolResult(
                        ok=False,
                        tool="APP_TYPE_INTO",
                        summary=f"Clicked ({vx}, {vy}) in {app_name} but typing failed: {type_err}",
                        error=type_err,
                    )
                return ToolResult(
                    ok=False,
                    tool="APP_TYPE_INTO",
                    summary=f"{res.get('error')} Vision fallback could not locate it ({v_err}). Try CLICK_SCREEN + TYPE_TEXT, or PRESS_KEY 'ctrl+l' then TYPE_TEXT for Chrome's address bar.",
                    error=res.get("error"),
                )
            return ToolResult(ok=False, tool="APP_TYPE_INTO", summary=str(res.get("error")), error=res.get("error"))
        el = res.get("element") or {}
        return ToolResult(
            ok=True,
            tool="APP_TYPE_INTO",
            summary=f"Typed into '{el.get('name', element_name)}' inside {el.get('app', app_name)}.",
            data=res,
        )

    def app_open_target(app_name: str, target: str = "") -> ToolResult:
        if is_headless_env():
            return ToolResult(
                ok=False,
                tool="APP_OPEN_TARGET",
                summary=(
                    f"Cannot launch GUI app '{app_name}' in a headless container (no DISPLAY/WAYLAND_DISPLAY). "
                    "Use FIND_FILE/READ_TEXT_FILE for files or READ_WEBPAGE/BROWSE_PAGE for URLs."
                ),
                error="Headless environment (no GUI display).",
                data={"headless": True, "app_name": app_name, "target": target},
            )
        usage = {r["app_name"]: r["launch_count"] for r in store.get_frequent_apps(limit=50)} if store else {}
        matches = discovery.find_best(app_name, usage)
        if not matches:
            return ToolResult(
                ok=False,
                tool="APP_OPEN_TARGET",
                summary=f"No installed Linux app matched '{app_name}'.",
                error="Application not found.",
            )
        chosen = matches[0]
        clean_target = target.strip()
        if clean_target and not clean_target.startswith(("http://", "https://")):
            clean_target = str(Path(os.path.expanduser(clean_target)).resolve())
        argv = _build_launch_argv(chosen.exec_cmd, clean_target)
        if not argv:
            return ToolResult(ok=False, tool="APP_OPEN_TARGET", summary=f"Invalid launch command for {chosen.name}.", error="Empty Exec.")
        try:
            subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return ToolResult(ok=False, tool="APP_OPEN_TARGET", summary=f"Failed to launch {chosen.name}: {exc}", error=str(exc))
        if store and hasattr(store, "record_app_launch"):
            store.record_app_launch(chosen.name)
        return ToolResult(
            ok=True,
            tool="APP_OPEN_TARGET",
            summary=f"Opened {chosen.name}" + (f" with target '{clean_target}'." if clean_target else "."),
            data={"app": chosen.name, "desktop_id": chosen.desktop_id, "target": clean_target},
        )

    async def media_control_tool(action: str = "status", player: str = "") -> ToolResult:
        res = await control_media(action=action, player_query=player)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="MEDIA_CONTROL", summary=str(res.get("error")), error=res.get("error"))
        if action.strip().lower() == "status":
            players = res.get("players") or []
            desc = ", ".join(
                f"{p['player']}: {p['status']}" + (f" ({p['title']})" if p.get("title") else "")
                for p in players
            )
            return ToolResult(ok=True, tool="MEDIA_CONTROL", summary=f"Media players: {desc}", data=res)
        return ToolResult(
            ok=True,
            tool="MEDIA_CONTROL",
            summary=f"Executed media action '{res['action']}' on {res['player']}.",
            data=res,
        )

    async def window_action_tool(title: str, action: str = "focus", _confirmed: bool = False) -> ToolResult:
        act = action.strip().lower()
        if act == "close" and not _confirmed:
            return ToolResult(
                ok=False,
                tool="WINDOW_ACTION",
                summary=f"Confirmation required before closing window '{title}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Close window matching '{title}'?",
                data={"title": title, "action": act},
            )
        if act in {"focus", "activate", "switch"}:
            res = await focus_desktop_window(
                title,
                input_ctrl=input_ctrl,
                router=router,
                screen_mgr=screen_mgr,
            )
        else:
            res = await asyncio.to_thread(window_action, title, act)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="WINDOW_ACTION", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="WINDOW_ACTION",
            summary=f"Performed '{res['action']}' on window '{title}'.",
            data=res,
        )

    async def workspace_tile_tool(left_app: str, right_app: str = "") -> ToolResult:
        """Snap one or two apps side-by-side (left 50% and right 50%) using GNOME tiling shortcuts."""
        if input_ctrl is None:
            return ToolResult(ok=False, tool="WORKSPACE_TILE", summary="Input controller unavailable for workspace tiling.", error="No input_ctrl.")

        async def _focus_or_launch(app_label: str) -> tuple[bool, str]:
            foc = await focus_desktop_window(app_label, input_ctrl=input_ctrl, router=router, screen_mgr=screen_mgr)
            if foc.get("ok"):
                await asyncio.sleep(0.25)
                return True, str(foc.get("app") or foc.get("title") or app_label)
            opened = app_open_target(app_label)
            if not opened.ok:
                return False, opened.summary
            await asyncio.sleep(0.9)
            return True, app_label

        ok_l, label_l = await _focus_or_launch(left_app)
        if not ok_l:
            return ToolResult(ok=False, tool="WORKSPACE_TILE", summary=f"Could not focus/open '{left_app}': {label_l}", error=label_l)
        ok_k1, k1_err = _unwrap_input_result(await asyncio.to_thread(input_ctrl.press_key, "super+left"))
        if not ok_k1:
            return ToolResult(ok=False, tool="WORKSPACE_TILE", summary=f"Failed snapping '{label_l}' left: {k1_err}", error=k1_err)

        tiled = [f"{label_l} (left)"]
        if right_app.strip():
            await asyncio.sleep(0.15)
            ok_r, label_r = await _focus_or_launch(right_app)
            if not ok_r:
                return ToolResult(ok=False, tool="WORKSPACE_TILE", summary=f"Snapped '{label_l}' left, but failed on '{right_app}': {label_r}", error=label_r)
            ok_k2, k2_err = _unwrap_input_result(await asyncio.to_thread(input_ctrl.press_key, "super+right"))
            if not ok_k2:
                return ToolResult(ok=False, tool="WORKSPACE_TILE", summary=f"Snapped '{label_l}' left, but failed snapping '{label_r}' right: {k2_err}", error=k2_err)
            tiled.append(f"{label_r} (right)")

        return ToolResult(
            ok=True,
            tool="WORKSPACE_TILE",
            summary="Tiled workspace side-by-side: " + " | ".join(tiled) + ".",
            data={"left_app": left_app, "right_app": right_app, "tiled": tiled},
        )

    registry.register(
        ToolSpec(
            name="APP_WINDOWS",
            category="apps",
            description="List all open Linux desktop windows and active window focus state via AT-SPI2 + wmctrl",
            parameters={},
            handler=app_windows,
        )
    )
    registry.register(
        ToolSpec(
            name="APP_INSPECT_UI",
            category="apps",
            description="Inspect real UI elements (buttons, menus, tabs, text boxes) inside a running Linux desktop app",
            parameters={"app_name": "app or window name (optional; defaults to active app)", "max_nodes": "max UI elements (default 60)"},
            handler=app_inspect_ui,
        )
    )
    registry.register(
        ToolSpec(
            name="APP_CLICK_ELEMENT",
            category="apps",
            description="Click or trigger a named UI element inside a running Linux app via AT-SPI2 accessibility or verified coordinates",
            parameters={"app_name": "target running app name", "element_name": "button/tab/menu label", "role_filter": "optional role filter"},
            required_params=("app_name", "element_name"),
            handler=app_click_element,
        )
    )
    registry.register(
        ToolSpec(
            name="APP_TYPE_INTO",
            category="apps",
            description="Focus a named input/search field inside a running desktop app and enter text",
            parameters={"app_name": "target running app name", "element_name": "input field label (or empty for first editable field)", "text": "text to enter", "submit": "true/false press Enter after typing"},
            required_params=("app_name", "text"),
            handler=app_type_into,
        )
    )
    registry.register(
        ToolSpec(
            name="APP_OPEN_TARGET",
            category="apps",
            description="Launch an installed Linux desktop app directly with a file path, folder path, or URL target",
            parameters={"app_name": "application name (e.g. VS Code, Files, Chrome, LibreOffice)", "target": "optional file/folder path or URL"},
            required_params=("app_name",),
            handler=app_open_target,
        )
    )
    registry.register(
        ToolSpec(
            name="MEDIA_CONTROL",
            category="apps",
            description="Inspect or control running Linux media players (Spotify, VLC, Chrome/YouTube) via D-Bus MPRIS2",
            parameters={"action": "'status', 'play', 'pause', 'toggle', 'next', 'previous', or 'stop'", "player": "optional player name filter"},
            handler=media_control_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="WINDOW_ACTION",
            category="apps",
            description="Focus, minimize, maximize, restore, or close (confirmation-gated) an open desktop window by title",
            parameters={"title": "window title keyword", "action": "'focus', 'minimize', 'maximize', 'restore', or 'close'"},
            required_params=("title",),
            handler=window_action_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="WORKSPACE_TILE",
            category="apps",
            description="Snap one or two desktop apps side-by-side (left 50% and right 50%) in a single fast command",
            parameters={"left_app": "app for left half (e.g. WhatsApp)", "right_app": "optional app for right half (e.g. Chrome)"},
            required_params=("left_app",),
            handler=workspace_tile_tool,
        )
    )
