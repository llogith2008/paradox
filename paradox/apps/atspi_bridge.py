"""Bridge between PARADOX (.venv) and Linux desktop apps via AT-SPI2, wmctrl, and xdotool."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

_WORKER_PATH = Path(__file__).resolve().parent / "_atspi_worker.py"


def _find_system_python() -> str | None:
    for candidate in ("/usr/bin/python3", shutil.which("python3")):
        if candidate and Path(candidate).exists():
            return candidate
    return None


def _run_atspi_worker(cmd: str, payload: dict[str, Any] | None = None, timeout: int = 10) -> dict[str, Any]:
    py_bin = _find_system_python()
    if not py_bin or not _WORKER_PATH.is_file():
        return {"ok": False, "error": "System Python AT-SPI2 helper unavailable."}
    res = subprocess.run(
        [py_bin, str(_WORKER_PATH), cmd, json.dumps(payload or {})],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or res.stdout or "AT-SPI2 worker failed").strip()}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Invalid AT-SPI2 response: {exc}"}


def _list_wmctrl_windows() -> list[dict[str, str]]:
    wmctrl = shutil.which("wmctrl")
    if not wmctrl:
        return []
    res = subprocess.run([wmctrl, "-lp"], capture_output=True, text=True, check=False, timeout=5)
    if res.returncode != 0:
        return []
    rows: list[dict[str, str]] = []
    for line in res.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5:
            rows.append({"xid": parts[0], "desktop": parts[1], "pid": parts[2], "host": parts[3], "title": parts[4].strip()})
    return rows


async def list_desktop_windows() -> dict[str, Any]:
    """List open desktop windows using AT-SPI2 accessibility tree + XWayland wmctrl merge."""
    res = await asyncio.to_thread(_run_atspi_worker, "windows", {})
    wm_rows = await asyncio.to_thread(_list_wmctrl_windows)
    windows = list(res.get("windows") or []) if res.get("ok") else []

    seen_titles = {w["title"].lower() for w in windows if w.get("title")}
    for wm in wm_rows:
        if wm["title"] and wm["title"].lower() not in seen_titles:
            windows.append(
                {
                    "app": "xwayland",
                    "title": wm["title"],
                    "role": "frame",
                    "active": False,
                    "showing": True,
                    "bbox": [0, 0, 0, 0],
                    "xid": wm["xid"],
                }
            )
    return {"ok": True, "windows": windows, "atspi_ok": bool(res.get("ok")), "atspi_error": res.get("error")}


async def inspect_app_ui(app_query: str = "", max_nodes: int = 80) -> dict[str, Any]:
    """Inspect interactive buttons, tabs, menus, and text inputs of a desktop app."""
    return await asyncio.to_thread(
        _run_atspi_worker,
        "inspect",
        {"app_query": app_query, "max_nodes": int(max_nodes)},
    )


def _unwrap_input_result(res: bool | tuple[bool, str]) -> tuple[bool, str]:
    """Normalize input_ctrl return values (bool or (ok, err) tuple)."""
    if isinstance(res, tuple):
        return bool(res[0]), str(res[1] if len(res) > 1 else "")
    return bool(res), ""


async def click_app_element(
    app_query: str,
    element_name: str,
    *,
    role_filter: str = "",
    input_ctrl: Any = None,
) -> dict[str, Any]:
    """Click a named UI element via native AT-SPI2 action or verified bounding-box click fallback."""
    res = await asyncio.to_thread(
        _run_atspi_worker,
        "click",
        {"app_query": app_query, "element_name": element_name, "role_filter": role_filter},
    )
    if not res.get("ok"):
        return res

    elem = res.get("element") or {}
    if res.get("acted_via_atspi"):
        return res

    cx, cy = int(elem.get("cx") or 0), int(elem.get("cy") or 0)
    if input_ctrl is not None and cx > 0 and cy > 0:
        ok_click, click_err = _unwrap_input_result(input_ctrl.click(cx, cy))
        res["clicked_via_input"] = ok_click
        if not ok_click:
            res["ok"] = False
            res["error"] = click_err or "AT-SPI2 click unavailable and Wayland input authorization not granted yet."
    elif cx <= 0 or cy <= 0:
        res["ok"] = False
        res["error"] = f"Element '{elem.get('name')}' does not support AT-SPI action or valid screen bounds."
    return res


async def type_into_app_element(
    app_query: str,
    element_name: str,
    text: str,
    *,
    submit: bool = False,
    input_ctrl: Any = None,
) -> dict[str, Any]:
    """Focus an accessible input inside an app and populate/type text cleanly."""
    res = await asyncio.to_thread(
        _run_atspi_worker,
        "set_text",
        {"app_query": app_query, "element_name": element_name, "text": text},
    )
    if not res.get("ok"):
        return res

    elem = res.get("element") or {}
    cx, cy = int(elem.get("cx") or 0), int(elem.get("cy") or 0)

    if res.get("text_set_via_atspi"):
        if submit and input_ctrl is not None:
            input_ctrl.press_key("Return")
        return res

    if input_ctrl is not None and cx > 0 and cy > 0:
        ok_click, click_err = _unwrap_input_result(input_ctrl.click(cx, cy))
        if ok_click:
            ok_type, type_err = _unwrap_input_result(input_ctrl.type_text(text))
            if submit and ok_type:
                input_ctrl.press_key("Return")
            res["typed_via_input"] = ok_type
            if not ok_type:
                res["ok"] = False
                res["error"] = type_err or "Failed typing via Wayland input controller."
            return res
        res["ok"] = False
        res["error"] = click_err or "Failed clicking target input via Wayland input controller."
        return res

    res["ok"] = False
    res["error"] = f"Could not edit '{elem.get('name')}' directly via AT-SPI2 or Wayland input."
    return res


def window_action(title_query: str, action: str = "focus") -> dict[str, Any]:
    """Perform focus/minimize/maximize/restore/close actions on X11/XWayland or GNOME windows."""
    q = title_query.strip()
    act = action.strip().lower()
    if not q:
        return {"ok": False, "error": "Window title query cannot be empty."}

    wmctrl = shutil.which("wmctrl")
    xdotool = shutil.which("xdotool")
    if wmctrl:
        if act in {"focus", "activate", "switch"}:
            r = subprocess.run([wmctrl, "-a", q], capture_output=True, text=True, check=False, timeout=5)
            if r.returncode == 0:
                return {"ok": True, "action": "focus", "target": q, "backend": "wmctrl"}
        elif act == "close":
            r = subprocess.run([wmctrl, "-c", q], capture_output=True, text=True, check=False, timeout=5)
            if r.returncode == 0:
                return {"ok": True, "action": "close", "target": q, "backend": "wmctrl"}
        elif act == "maximize":
            r = subprocess.run([wmctrl, "-r", q, "-b", "add,maximized_vert,maximized_horz"], capture_output=True, text=True, check=False, timeout=5)
            if r.returncode == 0:
                return {"ok": True, "action": "maximize", "target": q, "backend": "wmctrl"}
        elif act in {"restore", "unmaximize"}:
            r = subprocess.run([wmctrl, "-r", q, "-b", "remove,maximized_vert,maximized_horz"], capture_output=True, text=True, check=False, timeout=5)
            if r.returncode == 0:
                return {"ok": True, "action": "restore", "target": q, "backend": "wmctrl"}
        elif act == "minimize":
            if xdotool:
                sr = subprocess.run([xdotool, "search", "--name", q], capture_output=True, text=True, check=False, timeout=5)
                wids = [w.strip() for w in sr.stdout.splitlines() if w.strip()]
                if wids:
                    subprocess.run([xdotool, "windowminimize", wids[0]], check=False, timeout=5)
                    return {"ok": True, "action": "minimize", "target": q, "backend": "xdotool"}

    return {
        "ok": False,
        "error": f"Could not run window action '{act}' on '{q}' (native Wayland windows block external minimize/focus without desktop authorization).",
    }


async def focus_desktop_window(
    query: str,
    *,
    input_ctrl: Any = None,
    router: Any = None,
    screen_mgr: Any = None,
) -> dict[str, Any]:
    """Detect and focus an open X11/XWayland or native Wayland window (with Vision click fallback)."""
    q = query.strip()
    if not q:
        return {"ok": False, "error": "Window title or app query cannot be empty."}

    # 1. Fast path: X11 / XWayland windows via wmctrl
    wm_rows = await asyncio.to_thread(_list_wmctrl_windows)
    wmctrl = shutil.which("wmctrl")
    if wmctrl and wm_rows:
        ql = q.lower()
        for row in wm_rows:
            if ql in row["title"].lower():
                r = await asyncio.to_thread(
                    subprocess.run,
                    [wmctrl, "-i", "-a", row["xid"]],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if r.returncode == 0:
                    return {
                        "ok": True,
                        "action": "focus",
                        "window_id": row["xid"],
                        "title": row["title"],
                        "backend": "wmctrl",
                    }

    # 2. Wayland path: AT-SPI2 desktop windows (matches window title OR app name like 'Google Chrome')
    at_res = await asyncio.to_thread(_run_atspi_worker, "focus", {"query": q})
    if at_res.get("matched"):
        app_name = str(at_res.get("app") or q)
        win_title = str(at_res.get("title") or app_name)
        if at_res.get("focused"):
            return {
                "ok": True,
                "action": "focus",
                "app": app_name,
                "title": win_title,
                "already_active": bool(at_res.get("already_active")),
                "backend": "atspi",
            }

        # 3. GNOME Wayland often ignores grab_focus(); use Vision + Wayland pointer click if available
        if router is not None and screen_mgr is not None and input_ctrl is not None:
            from paradox.vision.screen import VisionScreenAnalyzer

            analyzer = VisionScreenAnalyzer(capture=screen_mgr, router=router)
            ident = await analyzer.identify_ui_target(f"{win_title} window or {app_name} icon on Ubuntu dock/taskbar")
            if ident.get("found"):
                vx, vy = int(ident["x"]), int(ident["y"])
                sw, sh = int(ident.get("width") or 0), int(ident.get("height") or 0)
                click_kw = {"screen_w": sw, "screen_h": sh} if sw > 0 and sh > 0 else {}
                ok_click, click_err = _unwrap_input_result(await asyncio.to_thread(input_ctrl.click, vx, vy, "left", **click_kw))
                if ok_click:
                    return {
                        "ok": True,
                        "action": "focus",
                        "app": app_name,
                        "title": win_title,
                        "x": vx,
                        "y": vy,
                        "backend": "vision_click",
                    }
                return {
                    "ok": False,
                    "matched": True,
                    "app": app_name,
                    "title": win_title,
                    "error": f"'{app_name}' is open ('{win_title}'), found at ({vx}, {vy}), but click failed: {click_err}",
                }

        return {
            "ok": False,
            "matched": True,
            "app": app_name,
            "title": win_title,
            "error": (
                f"'{app_name}' IS open ('{win_title}'), but GNOME Wayland blocked programmatic focus switching. "
                "If it is visible on screen, use CLICK_SCREEN + TYPE_TEXT directly, or click its dock icon."
            ),
        }

    # 4. Last fallback: Vision dock/window lookup (for apps running without AT-SPI child windows)
    if router is not None and screen_mgr is not None and input_ctrl is not None:
        from paradox.vision.screen import VisionScreenAnalyzer

        analyzer = VisionScreenAnalyzer(capture=screen_mgr, router=router)
        ident = await analyzer.identify_ui_target(f"{q} window or {q} icon on Ubuntu dock/taskbar")
        if ident.get("found"):
            vx, vy = int(ident["x"]), int(ident["y"])
            sw, sh = int(ident.get("width") or 0), int(ident.get("height") or 0)
            click_kw = {"screen_w": sw, "screen_h": sh} if sw > 0 and sh > 0 else {}
            ok_click, _ = _unwrap_input_result(await asyncio.to_thread(input_ctrl.click, vx, vy, "left", **click_kw))
            if ok_click:
                return {
                    "ok": True,
                    "action": "focus",
                    "title": q,
                    "x": vx,
                    "y": vy,
                    "backend": "vision_click",
                }

    return {
        "ok": False,
        "matched": False,
        "error": f"No open window matched '{q}' in wmctrl or AT-SPI2.",
    }
