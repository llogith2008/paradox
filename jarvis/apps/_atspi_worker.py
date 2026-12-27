#!/usr/bin/python3
"""Standalone system-Python AT-SPI2 helper for inspecting and acting on Ubuntu desktop UI trees."""

from __future__ import annotations

import json
import sys
import warnings
from collections import deque
from typing import Any

warnings.filterwarnings("ignore", category=DeprecationWarning)
import gi  # noqa: E402

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

_INTERACTIVE_ROLES = {
    "push button",
    "toggle button",
    "menu item",
    "check menu item",
    "radio menu item",
    "menu",
    "page tab",
    "entry",
    "password text",
    "text",
    "combo box",
    "check box",
    "radio button",
    "link",
    "list item",
    "tree item",
    "spin button",
    "slider",
    "toolbar",
}


def _safe_name(node: Any) -> str:
    try:
        return (node.get_name() or "").strip()
    except Exception:
        return ""


def _safe_role(node: Any) -> str:
    try:
        return (node.get_role_name() or "").strip().lower()
    except Exception:
        return ""


def _safe_states(node: Any) -> list[str]:
    out: list[str] = []
    try:
        st_set = node.get_state_set()
        for label, enum_val in (
            ("active", Atspi.StateType.ACTIVE),
            ("focused", Atspi.StateType.FOCUSED),
            ("enabled", Atspi.StateType.ENABLED),
            ("editable", Atspi.StateType.EDITABLE),
            ("checked", Atspi.StateType.CHECKED),
            ("showing", Atspi.StateType.SHOWING),
        ):
            if st_set.contains(enum_val):
                out.append(label)
    except Exception:
        pass
    return out


def _safe_actions(node: Any) -> list[str]:
    actions: list[str] = []
    try:
        act = node.get_action_iface()
        if act is not None:
            n = act.get_n_actions()
            for i in range(n):
                nm = (act.get_action_name(i) or "").strip()
                if nm:
                    actions.append(nm)
    except Exception:
        pass
    return actions


def _safe_bbox(node: Any) -> tuple[list[int], int, int]:
    try:
        comp = node.get_component_iface()
        if comp is not None:
            rect = comp.get_extents(Atspi.CoordType.SCREEN)
            if rect.width > 0 and rect.height > 0:
                return [int(rect.x), int(rect.y), int(rect.width), int(rect.height)], int(rect.x + rect.width // 2), int(rect.y + rect.height // 2)
    except Exception:
        pass
    return [0, 0, 0, 0], 0, 0


def _safe_text(node: Any) -> str:
    try:
        ti = node.get_text_iface()
        if ti is not None:
            cnt = min(ti.get_character_count(), 160)
            if cnt > 0:
                return (ti.get_text(0, cnt) or "").strip()
    except Exception:
        pass
    return ""


def _list_apps() -> list[Any]:
    desktop = Atspi.get_desktop(0)
    apps: list[Any] = []
    for i in range(desktop.get_child_count()):
        try:
            child = desktop.get_child_at_index(i)
            if child is not None:
                apps.append(child)
        except Exception:
            continue
    return apps


def cmd_windows() -> dict[str, Any]:
    windows: list[dict[str, Any]] = []
    for app in _list_apps():
        app_name = _safe_name(app)
        try:
            n_win = app.get_child_count()
        except Exception:
            continue
        for w_idx in range(n_win):
            try:
                win = app.get_child_at_index(w_idx)
                if win is None:
                    continue
                states = _safe_states(win)
                bbox, _, _ = _safe_bbox(win)
                windows.append(
                    {
                        "app": app_name,
                        "title": _safe_name(win) or app_name,
                        "role": _safe_role(win),
                        "active": "active" in states or "focused" in states,
                        "showing": "showing" in states,
                        "bbox": bbox,
                    }
                )
            except Exception:
                continue
    return {"ok": True, "windows": windows}


def _select_target_apps(app_query: str) -> list[Any]:
    apps = _list_apps()
    q = (app_query or "").strip().lower()
    if q:
        matched = [a for a in apps if q in _safe_name(a).lower()]
        if not matched:
            # Also match window title
            for a in apps:
                try:
                    for i in range(a.get_child_count()):
                        w = a.get_child_at_index(i)
                        if w and q in _safe_name(w).lower():
                            matched.append(a)
                            break
                except Exception:
                    continue
        return matched

    # No query: prefer app with an active window
    for a in apps:
        try:
            for i in range(a.get_child_count()):
                w = a.get_child_at_index(i)
                if w and "active" in _safe_states(w):
                    return [a]
        except Exception:
            continue
    return [a for a in apps if _safe_name(a).lower() not in {"gnome-shell", "mutter-x11-frames"}][:2]


def _walk_ui(app_query: str, max_nodes: int = 80, max_depth: int = 7) -> list[dict[str, Any]]:
    targets = _select_target_apps(app_query)
    elements: list[dict[str, Any]] = []
    for app in targets:
        app_name = _safe_name(app)
        queue: deque[tuple[Any, int]] = deque([(app, 0)])
        visited = 0
        while queue and len(elements) < max_nodes and visited < 700:
            node, depth = queue.popleft()
            visited += 1
            if depth > 0:
                role = _safe_role(node)
                name = _safe_name(node)
                actions = _safe_actions(node)
                states = _safe_states(node)
                text_val = _safe_text(node)
                if (name or text_val or actions) and role not in {"frame", "window", "application"} and (
                    role in _INTERACTIVE_ROLES or actions or "editable" in states
                ):
                    bbox, cx, cy = _safe_bbox(node)
                    elements.append(
                        {
                            "index": len(elements),
                            "app": app_name,
                            "role": role,
                            "name": name or text_val[:60],
                            "text": text_val,
                            "states": states,
                            "actions": actions,
                            "bbox": bbox,
                            "cx": cx,
                            "cy": cy,
                            "_node": node,
                        }
                    )
            if depth < max_depth:
                try:
                    cnt = min(node.get_child_count(), 60)
                    for i in range(cnt):
                        ch = node.get_child_at_index(i)
                        if ch is not None:
                            queue.append((ch, depth + 1))
                except Exception:
                    continue
    return elements


def cmd_inspect(payload: dict[str, Any]) -> dict[str, Any]:
    app_query = str(payload.get("app_query") or "")
    max_nodes = max(10, min(int(payload.get("max_nodes") or 80), 150))
    max_depth = max(2, min(int(payload.get("max_depth") or 7), 12))
    raw = _walk_ui(app_query, max_nodes=max_nodes, max_depth=max_depth)
    clean = [{k: v for k, v in item.items() if k != "_node"} for item in raw]
    return {"ok": True, "count": len(clean), "elements": clean}


def _score_match(item: dict[str, Any], query: str, role_filter: str = "") -> float:
    q = query.strip().lower()
    if role_filter and role_filter.strip().lower() not in item["role"]:
        return 0.0
    hay_name = (item.get("name") or "").lower()
    hay_text = (item.get("text") or "").lower()
    if hay_name == q:
        return 100.0
    if q in hay_name:
        return 80.0 - min(20.0, (len(hay_name) - len(q)) * 0.2)
    if q in hay_text:
        return 60.0
    q_words = [w for w in q.split() if len(w) > 1]
    if q_words and all(w in hay_name or w in hay_text for w in q_words):
        return 50.0
    return 0.0


def _find_best_element(app_query: str, element_name: str, role_filter: str = "") -> tuple[dict[str, Any] | None, int]:
    items = _walk_ui(app_query, max_nodes=140, max_depth=9)
    scored = [(item, _score_match(item, element_name, role_filter)) for item in items]
    scored = [pair for pair in scored if pair[1] > 0.0]
    if not scored:
        return None, len(items)
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[0][0], len(items)


def cmd_click(payload: dict[str, Any]) -> dict[str, Any]:
    app_query = str(payload.get("app_query") or "")
    element_name = str(payload.get("element_name") or "").strip()
    role_filter = str(payload.get("role_filter") or "").strip()
    match, total_items = _find_best_element(app_query, element_name, role_filter)
    if not match:
        return {
            "ok": False,
            "atspi_empty": total_items == 0,
            "error": f"Element '{element_name}' not found inside '{app_query or 'active app'}'.",
        }

    node = match["_node"]
    acted = False
    used_action = ""
    try:
        act = node.get_action_iface()
        if act is not None and act.get_n_actions() > 0:
            preferred = {"click", "press", "activate", "jump", "toggle"}
            chosen_idx = 0
            for i in range(act.get_n_actions()):
                nm = (act.get_action_name(i) or "").lower()
                if nm in preferred:
                    chosen_idx = i
                    used_action = nm
                    break
            if not used_action:
                used_action = act.get_action_name(0) or "action0"
            acted = bool(act.do_action(chosen_idx))
    except Exception:
        acted = False

    clean = {k: v for k, v in match.items() if k != "_node"}
    return {
        "ok": True,
        "acted_via_atspi": acted,
        "action_name": used_action,
        "element": clean,
    }


def cmd_set_text(payload: dict[str, Any]) -> dict[str, Any]:
    app_query = str(payload.get("app_query") or "")
    element_name = str(payload.get("element_name") or "").strip()
    text = str(payload.get("text") or "")

    items = _walk_ui(app_query, max_nodes=140, max_depth=9)
    if not items:
        return {
            "ok": False,
            "atspi_empty": True,
            "error": f"Input element '{element_name}' not found in '{app_query or 'active app'}' (0 accessible UI elements exposed).",
        }
    candidates = [
        it for it in items
        if "editable" in it["states"] or it["role"] in {"entry", "text", "combo box", "search"}
    ] or items

    if element_name:
        scored = [(it, _score_match(it, element_name, "")) for it in candidates]
        scored = [p for p in scored if p[1] > 0]
        if not scored:
            return {"ok": False, "atspi_empty": False, "error": f"Input element '{element_name}' not found in '{app_query or 'active app'}'."}
        scored.sort(key=lambda p: p[1], reverse=True)
        match = scored[0][0]
    elif candidates:
        match = candidates[0]
    else:
        return {"ok": False, "atspi_empty": False, "error": "No input field found."}

    node = match["_node"]
    focused = False
    text_set = False
    try:
        comp = node.get_component_iface()
        if comp is not None:
            focused = bool(comp.grab_focus())
    except Exception:
        pass
    try:
        ed = node.get_editable_text_iface()
        if ed is not None:
            text_set = bool(ed.set_text_contents(text))
    except Exception:
        text_set = False

    clean = {k: v for k, v in match.items() if k != "_node"}
    return {"ok": True, "focused": focused, "text_set_via_atspi": text_set, "element": clean}


def cmd_focus(payload: dict[str, Any]) -> dict[str, Any]:
    q = str(payload.get("query") or "").strip().lower()
    if not q:
        return {"ok": False, "matched": False, "error": "Window query cannot be empty."}

    best: tuple[float, Any, str, str, list[str], list[int]] | None = None
    for app in _list_apps():
        app_name = _safe_name(app)
        app_l = app_name.lower()
        try:
            n_win = app.get_child_count()
        except Exception:
            continue
        for w_idx in range(n_win):
            try:
                win = app.get_child_at_index(w_idx)
                if win is None:
                    continue
                win_title = _safe_name(win) or app_name
                win_l = win_title.lower()
                score = 0.0
                if q == win_l or q == app_l:
                    score = 100.0
                elif q in win_l:
                    score = 85.0
                elif q in app_l:
                    score = 70.0
                if score <= 0.0:
                    continue
                states = _safe_states(win)
                bbox, _, _ = _safe_bbox(win)
                if "showing" in states:
                    score += 5.0
                if bbox[2] > 0 and bbox[3] > 0:
                    score += 3.0
                if best is None or score > best[0]:
                    best = (score, win, app_name, win_title, states, bbox)
            except Exception:
                continue

    if best is None:
        return {"ok": False, "matched": False, "error": f"No open window matched '{payload.get('query')}'."}

    _score, win, app_name, win_title, states, bbox = best
    before_active = "active" in states or "focused" in states
    after_active = before_active
    if not before_active:
        try:
            comp = win.get_component_iface()
            if comp is not None:
                comp.grab_focus()
        except Exception:
            pass
        after_states = _safe_states(win)
        after_active = "active" in after_states or "focused" in after_states
        if not after_active:
            try:
                act = win.get_action_iface()
                if act is not None and act.get_n_actions() > 0:
                    act.do_action(0)
            except Exception:
                pass
            after_states = _safe_states(win)
            after_active = "active" in after_states or "focused" in after_states

    return {
        "ok": True,
        "matched": True,
        "app": app_name,
        "title": win_title,
        "already_active": before_active,
        "focused": after_active,
        "bbox": bbox,
    }


def main() -> None:
    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "Missing command"}))
        return
    cmd = sys.argv[1]
    payload = json.loads(sys.argv[2])
    if cmd == "windows":
        print(json.dumps(cmd_windows()))
    elif cmd == "inspect":
        print(json.dumps(cmd_inspect(payload)))
    elif cmd == "click":
        print(json.dumps(cmd_click(payload)))
    elif cmd == "set_text":
        print(json.dumps(cmd_set_text(payload)))
    elif cmd == "focus":
        print(json.dumps(cmd_focus(payload)))
    else:
        print(json.dumps({"ok": False, "error": f"Unknown command: {cmd}"}))


if __name__ == "__main__":
    main()
