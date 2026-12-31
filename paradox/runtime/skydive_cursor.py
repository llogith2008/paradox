"""Skydive / FlashCUA-inspired continuous visual-motor cursor controller.

Drives a paired target PC strictly through visible OS cursor & keyboard actions
(move -> click -> drag -> draw -> scroll -> type -> key) in a tight closed loop:

    frame (live delta cache / fused capture_after) -> streaming VLM (Qwen4-35B-A3B)
    -> compact PARADOX-RIL commands (<10 tokens each, normalized 0..1000)
    -> pipelined Win32/X11 execution (action k dispatches while k+1 is still decoding)
    -> adaptive visual settle (wake on pixel change) -> repeat.

FlashCUA techniques implemented here:
  * RIL output instead of verbose JSON (4-8x fewer output tokens per step)
  * streaming dispatch: actions execute as soon as each ``«...»`` closes
  * fused post-action capture (``batch_actions capture_after``) -> zero extra screenshot RPCs
  * adaptive settle instead of a fixed sleep
  * larger step budget with System-2 stall hints instead of early abort
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from PIL import Image

from paradox.planner.ril import StreamingRILParser, parse_ril_command
from paradox.tools.vision_tools import (
    annotate_coordinate_grid,
    compute_frame_diff_info,
    crop_zoom_around,
    detect_canvas_bounds,
    extract_delta_roi,
)

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
_RIL_CMD_RE = re.compile(r"«\s*([^«»]+?)\s*»")

DEFAULT_MAX_STEPS = 16
HARD_MAX_STEPS = 24
SETTLE_MAX_SEC = 0.45
SETTLE_POLL_SEC = 0.05

StepCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _parse_cursor_response(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    m = _JSON_BLOCK_RE.search(text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _norm_to_px(norm_val: Any, size: int) -> int:
    v = float(norm_val)
    if 0.0 <= v <= 1000.0:
        return max(0, min(size - 1, round((v / 1000.0) * size)))
    return max(0, min(size - 1, round(v)))


def ril_step_to_cursor_item(step: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert a parsed RIL planner step into a Skydive cursor item (normalized coords)."""
    if not step:
        return None
    tool = str(step.get("tool") or "")
    a = step.get("args") or {}
    if tool == "CLICK_SCREEN":
        return {
            "action": "click",
            "x": a.get("x"),
            "y": a.get("y"),
            "button": a.get("button", "left"),
            "double": bool(a.get("double", False)),
        }
    if tool == "CLICK_UI":
        return {"action": "click_ui", "name": a.get("name", "")}
    if tool == "CLICK_ID":
        return {"action": "click_id", "id": a.get("id"), "double": bool(a.get("double", False))}
    if tool == "MOVE_MOUSE":
        return {"action": "move", "x": a.get("x"), "y": a.get("y")}
    if tool == "DRAG_MOUSE":
        return {"action": "drag", "x1": a.get("x1"), "y1": a.get("y1"), "x2": a.get("x2"), "y2": a.get("y2")}
    if tool == "DRAW_PATH":
        return {"action": "draw", "points": a.get("points") or []}
    if tool == "TYPE_TEXT":
        return {"action": "type", "text": a.get("text", ""), "press_enter": bool(a.get("press_enter", False))}
    if tool == "PRESS_KEY":
        return {"action": "key", "keys": a.get("key") or a.get("keys") or ""}
    if tool == "SCROLL":
        return {"action": "scroll", "direction": a.get("direction", "down"), "amount": a.get("clicks", 3)}
    if tool == "WAIT_SETTLE":
        return {"action": "wait", "ms": a.get("ms", 250)}
    if tool == "OPEN_APP":
        return {"action": "launch", "name": a.get("app_name", "")}
    if tool == "FOCUS_WINDOW":
        return {"action": "focus", "title_query": a.get("title_query", "")}
    if tool == "DONE":
        return {"action": "done", "summary": a.get("summary", "")}
    return None


def parse_ril_items(text: str) -> list[dict[str, Any]]:
    """Parse every ``«...»`` command in ``text`` into Skydive cursor items (keeps «done»)."""
    out: list[dict[str, Any]] = []
    for m in _RIL_CMD_RE.finditer(text or ""):
        item = ril_step_to_cursor_item(parse_ril_command(m.group(1)))
        if item is not None:
            out.append(item)
    return out


def _extract_last_cursor_norm(
    executed: list[list[dict[str, Any]]], w: int, h: int
) -> tuple[int, int] | None:
    """Return the normalized (0..1000) landing coordinates of the last pointer op in executed batches."""
    if w <= 0 or h <= 0:
        return None
    for batch in reversed(executed):
        for op in reversed(batch):
            act = str(op.get("action") or "").lower()
            args = op.get("args") or {}
            px: Any = None
            py: Any = None
            if act in {"click", "move_mouse"} and "x" in args and "y" in args:
                px, py = args.get("x"), args.get("y")
            elif act == "drag_mouse" and "x2" in args and "y2" in args:
                px, py = args.get("x2"), args.get("y2")
            elif act == "draw_path":
                pts = args.get("points") or []
                if pts and isinstance(pts[-1], (list, tuple)) and len(pts[-1]) == 2:
                    px, py = pts[-1][0], pts[-1][1]
            if px is not None and py is not None:
                try:
                    nx = max(0, min(1000, round((float(px) / float(w)) * 1000.0)))
                    ny = max(0, min(1000, round((float(py) / float(h)) * 1000.0)))
                    return (nx, ny)
                except (TypeError, ValueError):
                    continue
    return None


_WINDOWS_WIN32_EXES = frozenset(
    {
        "mspaint", "notepad", "chrome", "msedge", "calc", "cmd", "powershell",
        "wt", "explorer", "taskmgr", "winword", "powerpnt", "excel", "code",
        "control", "regedit", "firefox", "vlc",
    }
)
_WINDOWS_APP_ALIASES: dict[str, str] = {
    "applemusic": "Apple Music",
    "apple music": "Apple Music",
    "solitaire": "Solitaire & Casual Games",
    "microsoft solitaire": "Solitaire & Casual Games",
    "microsoft solitaire collection": "Solitaire & Casual Games",
    "whatsapp": "WhatsApp",
    "spotify": "Spotify",
    "store": "Microsoft Store",
    "microsoft store": "Microsoft Store",
    "settings": "Settings",
    "paint": "mspaint",
    "edge": "msedge",
    "word": "winword",
    "powerpoint": "powerpnt",
    "vscode": "code",
}


def _extract_primary_target(
    labels: list[str], executed: list[list[dict[str, Any]]], w: int, h: int
) -> tuple[Any, ...] | None:
    """Canonical target key for single-click / click_id turns to catch repeated-click loops even when hover animates pixels."""
    if not labels or len(labels) != 1:
        return None
    lbl = labels[0].strip()
    m_ui = re.match(r'^click_ui\s+"([^"]+)"$', lbl)
    if m_ui:
        return ("ui", m_ui.group(1).strip().lower())
    m_id = re.match(r"^(?:d?click_id)\s+\[(\d+)\]$", lbl)
    if m_id or lbl.startswith(("click ", "dclick ", "double_click ")):
        # Prefer actual resolved pixel coordinates so clicking [9] in two different UIA refreshes
        # (different controls at different screen spots) is never misflagged as a repeat loop.
        cur = _extract_last_cursor_norm(executed, w, h)
        if cur is not None:
            return ("xy", round(cur[0] / 15), round(cur[1] / 15))
        if m_id:
            return ("id", int(m_id.group(1)))
    return None


def _item_label(item: dict[str, Any], ui_elements: list[dict[str, Any]] | None = None) -> str:
    act = str(item.get("action") or "")
    if act in {"click", "move"}:
        return f"{act} {item.get('x')},{item.get('y')}"
    if act == "click_ui":
        return f"click_ui \"{item.get('name')}\""
    if act == "click_id":
        cid = int(item.get("id") or 0)
        verb = "dclick_id" if item.get("double") else "click_id"
        if ui_elements and 1 <= cid <= len(ui_elements):
            el = ui_elements[cid - 1]
            nm = str(el.get("name") or "").strip()[:24]
            r = el.get("norm_rect")
            if isinstance(r, (list, tuple)) and len(r) == 4:
                cx = (int(r[0]) + int(r[2])) // 2
                cy = (int(r[1]) + int(r[3])) // 2
                return f'{verb} [{cid}] "{nm}" @{cx},{cy}' if nm else f"{verb} [{cid}] @{cx},{cy}"
        return f"{verb} [{cid}]"
    if act == "drag":
        return f"drag {item.get('x1')},{item.get('y1')}→{item.get('x2')},{item.get('y2')}"
    if act == "draw":
        pts = [p for p in (item.get("points") or []) if isinstance(p, (list, tuple)) and len(p) == 2]
        if pts:
            xs = [int(p[0]) for p in pts]
            ys = [int(p[1]) for p in pts]
            preview = "→".join(f"{int(p[0])},{int(p[1])}" for p in pts[:6])
            if len(pts) > 6:
                preview += "→…"
            return f"draw bbox=({min(xs)},{min(ys)}..{max(xs)},{max(ys)}) [{preview}]"
        return "draw 0 pts"
    if act == "type":
        txt = str(item.get("text") or "")
        return f"type \"{txt[:60]}\"" + (" ⏎" if item.get("press_enter") else "")
    if act == "key":
        return f"key {item.get('keys')}"
    if act == "focus":
        return f"focus \"{str(item.get('title_query') or '')[:40]}\""
    if act == "launch":
        return f"open {item.get('name')}"
    if act == "batch":
        return f"{len(item.get('actions') or [])} actions"
    return str(item.get("label") or act)


class SkydiveCursorAgent:
    """Closed-loop visual-motor cursor agent modeled after OpenAI Skydive & FlashCUA."""

    def __init__(self, *, router: Any, node_bridge: Any) -> None:
        self.router = router
        self.node_bridge = node_bridge
        self._active_ui_elements: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ frames
    async def _grab_frame(
        self, device_id: str | None, *, prefer_cached: bool
    ) -> tuple[bool, bytes, int, int, str | None]:
        ok, raw, w, h, _src, err = await self.node_bridge.screenshot_bytes(
            device_id=device_id,
            prefer_cached=prefer_cached,
            max_age_sec=0.35,
        )
        if not ok or not raw:
            return False, b"", 0, 0, err or "Remote screenshot failed."
        if w <= 0 or h <= 0:
            try:
                with Image.open(io.BytesIO(raw)) as im:
                    w, h = im.size
            except Exception:
                return False, b"", 0, 0, "Invalid frame dimensions."
        return True, raw, int(w), int(h), None

    def _live_frame_ts(self, device_id: str | None) -> float | None:
        getter = getattr(self.node_bridge, "get_session", None)
        if getter is None:
            return None
        try:
            sess = getter(device_id) if device_id else getter()
        except TypeError:
            sess = getter()
        ts = getattr(sess, "last_full_frame_ts", None) if sess is not None else None
        return float(ts) if isinstance(ts, (int, float)) and ts > 0 else None

    async def _settle_frame(
        self,
        device_id: str | None,
        before_raw: bytes,
        exec_res: dict[str, Any],
        action_ts: float,
    ) -> tuple[bytes, int, int, bool]:
        """Return (after_frame, w, h, changed) using the fused capture, then adaptive settle."""
        after_raw = b""
        w = h = 0
        data = exec_res.get("data") if isinstance(exec_res.get("data"), dict) else {}
        shot = data.get("screenshot") if isinstance(data, dict) else None
        if isinstance(shot, dict) and shot.get("jpeg_b64"):
            try:
                after_raw = base64.b64decode(str(shot["jpeg_b64"]))
                w, h = int(shot.get("width") or 0), int(shot.get("height") or 0)
            except Exception:
                after_raw = b""
        if after_raw and bool(compute_frame_diff_info(before_raw, after_raw).get("changed", False)):
            return after_raw, w, h, True

        # Adaptive settle: wake as soon as the live delta stream shows a newer, changed frame.
        if self._live_frame_ts(device_id) is not None:
            deadline = time.monotonic() + SETTLE_MAX_SEC
            while time.monotonic() < deadline:
                await asyncio.sleep(SETTLE_POLL_SEC)
                ts = self._live_frame_ts(device_id)
                if ts is None or ts <= action_ts:
                    continue
                ok, raw, fw, fh, _ = await self._grab_frame(device_id, prefer_cached=True)
                if ok and bool(compute_frame_diff_info(before_raw, raw).get("changed", False)):
                    return raw, fw, fh, True
        if not after_raw:
            await asyncio.sleep(0.12)
            ok, raw, fw, fh, _ = await self._grab_frame(device_id, prefer_cached=False)
            if ok:
                changed = bool(compute_frame_diff_info(before_raw, raw).get("changed", True))
                return raw, fw, fh, changed
            return before_raw, 0, 0, True
        return after_raw, w, h, False

    @staticmethod
    def _extract_last_geometry(history: list[dict[str, Any]]) -> str:
        for it in reversed(history):
            det = str(it.get("detail") or "")
            if "bbox=(" in det or "drag " in det:
                return det[:140]
        return ""

    async def _fetch_active_window(self, device_id: str | None) -> str:
        """Fast Win32/X11 foreground window lookup (<5ms, no UIA hang risk)."""
        has_cap = getattr(self.node_bridge, "session_has_capability", None)
        if not callable(has_cap) or not has_cap("list_windows", device_id=device_id):
            return ""
        try:
            res = await self.node_bridge.call_tool(device_id, "list_windows", {}, timeout_s=1.5, confirmed=True)
            if not res.get("ok"):
                return ""
            wins = (res.get("data") or {}).get("windows") or []
            for win in wins:
                if isinstance(win, dict) and win.get("is_foreground"):
                    title = str(win.get("title") or "").strip()[:70]
                    app = str(win.get("app") or "").strip()[:30]
                    return f"{title} ({app})" if (title and app) else (title or app)
            return ""
        except Exception:
            return ""

    async def _verify_goal_on_screen(
        self,
        goal: str,
        *,
        claimed_summary: str,
        raw_frame: bytes,
        active_window: str,
        history: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Single-call visual post-condition audit before accepting «done» across ALL desktop domains."""
        analyze_fn = getattr(self.router, "analyze_image", None)
        if not callable(analyze_fn) or not raw_frame:
            return None
        clean_frame = annotate_coordinate_grid(raw_frame, som_elements=None, cursor_norm=None)
        hist_brief = "; ".join(str(it.get("detail") or "")[:90] for it in history[-5:]) or "(none)"
        audit_prompt = (
            "You are a STRICT visual QA auditor. Inspect this screenshot and decide whether the user's goal is TRULY completed.\n"
            f"Goal: {goal}\n"
            f"Agent claimed: {claimed_summary}\n"
            f"Active window: {active_window or '(unknown)'}\n"
            f"Recent actions: {hist_brief}\n\n"
            "Rules (check ALL that apply):\n"
            "- Drawing/Canvas: ALL requested parts exist, are properly oriented (e.g. roof peak ABOVE walls = smaller y!), connected, and free of stray crossing lines.\n"
            "- Media playback: requested song/title is visible AND Pause icon (❚❚) or advancing timer confirms playback actually started.\n"
            "- Messaging: exact message appears inside the sent thread (NOT sitting unsent in input box).\n"
            "- Apps/Games: target app is foreground, usable (NOT tiny/clipped/'Resize to resume'/error popup/promo screen), and actually ready.\n"
            "- Forms/Office/Search: requested text/layout/save confirmation is visibly present.\n"
            "Do NOT be lenient. Reply ONLY with compact JSON:\n"
            '{"pass": true/false, "observed": "short factual description of what is visibly on screen", "missing": "what must be fixed if pass=false else empty"}'
        )
        try:
            try:
                resp = await analyze_fn(
                    prompt=audit_prompt, image_bytes=clean_frame, mime_type="image/jpeg", tier="expert"
                )
            except TypeError:
                resp = await analyze_fn(prompt=audit_prompt, image_bytes=clean_frame, mime_type="image/jpeg")
            parsed = _parse_cursor_response(getattr(resp, "text", "") or "")
            if not parsed or "pass" not in parsed:
                return None
            return {
                "pass": bool(parsed.get("pass")),
                "observed": str(parsed.get("observed") or "").strip()[:260],
                "missing": str(parsed.get("missing") or "").strip()[:220],
            }
        except Exception:
            return None

    # ------------------------------------------------------------------ prompt
    def _build_prompt(
        self,
        goal: str,
        *,
        w: int,
        h: int,
        step_idx: int,
        max_steps: int,
        dt_ms: int,
        history: list[dict[str, Any]],
        no_change_streak: int,
        os_name: str,
        canvas_norm: list[int] | None = None,
        roi_norm: list[int] | None = None,
        cursor_norm: tuple[int, int] | None = None,
        ui_hint: str = "",
        active_window: str = "",
        reject_done_note: str = "",
        loop_warning: str = "",
    ) -> str:
        hist_lines = []
        for i, it in enumerate(history[-6:]):
            if it.get("action") == "parse_error":
                hist_lines.append(
                    f"{i + 1}. PARSE_ERROR (use exact «...» guillemets and INTEGER coords 0..1000 like «click 500,300» — NEVER literal letters x or y): {str(it.get('detail') or '')[:60]}"
                )
            else:
                hist_lines.append(f"{i + 1}. {it.get('detail', it.get('action'))} (changed={it.get('changed')})")
        stall = ""
        if reject_done_note:
            stall = f"\nVERIFICATION REJECTED: {reject_done_note}"
        elif loop_warning:
            stall = f"\nLOOP WARNING: {loop_warning}"
        elif no_change_streak >= 2:
            stall = (
                "\nSTALL: the last actions changed NOTHING on screen. Re-check: is the right window focused? "
                "Is a popup/selection blocking (press «key esc»)? Is the right tool selected? Try a different target."
            )
        elif no_change_streak == 1:
            stall = "\nNOTE: previous action produced no visible change; adjust coordinates or click the window first."
        launch_hint = (
            "«open App Name» opens apps cleanly (Win+R for Win32 exes like mspaint/chrome, Start Search for Store apps like \"Apple Music\" or \"Solitaire & Casual Games\")."
            if os_name in {"", "windows"}
            else "«open name» launches an app via the visible app launcher."
        )
        ctx_bits: list[str] = [
            "Coordinate axes (0..1000): x=0 LEFT → 1000 RIGHT | y=0 TOP → 1000 BOTTOM (SMALLER y is HIGHER on screen!)."
        ]
        if active_window:
            ctx_bits.append(f"Active foreground window: {active_window}")
        last_geom = self._extract_last_geometry(history)
        if last_geom:
            ctx_bits.append(f"Last drawn/dragged anchor: {last_geom}")
        if canvas_norm:
            ctx_bits.append(
                f"Detected white canvas bounds (0..1000): x={canvas_norm[0]}..{canvas_norm[2]}, y={canvas_norm[1]}..{canvas_norm[3]} "
                "(keep ALL draw/drag points strictly inside this box with >=25 margin!)"
            )
        if roi_norm:
            ctx_bits.append(
                f"Image is a zoomed DELTA ROI crop covering full-screen 0..1000 region "
                f"[{roi_norm[0]},{roi_norm[1]}..{roi_norm[2]},{roi_norm[3]}] (output full-screen 0..1000 coords)."
            )
        if cursor_norm is not None:
            ctx_bits.append(
                f"Last cursor position (magenta crosshair): ({cursor_norm[0]},{cursor_norm[1]}) — "
                "if it missed your target, adjust directly from the crosshair."
            )
        if ui_hint:
            ctx_bits.append(f"Detected UI controls & Taskbar/Desktop apps ([id]Name): {ui_hint}")
        ctx_block = ("\n" + "\n".join(ctx_bits)) if ctx_bits else ""
        return (
            "You are PARADOX Skydive, a real-time CURSOR-ONLY computer-use agent.\n"
            f"Screen {w}x{h} | step {step_idx}/{max_steps} | Δt={dt_ms}ms{ctx_block}\n"
            f"Goal: {goal}\n"
            "Done so far:\n" + ("\n".join(hist_lines) if hist_lines else "(nothing yet)") + stall + "\n\n"
            "Reply ONLY with 1-4 PARADOX-RIL commands. Coordinates are normalized 0..1000 "
            "(read the cyan 0..1000 ruler ticks on the top and left edges of the image for exact positions!):\n"
            "«click_id 9» «dclick_id 12» «click_ui \"Button Name\"» «click 500,300» «dclick 420,380» «rclick 500,300» «move 500,300» «drag 300,400 600,400» "
            "«draw 300,500 500,500 500,700 300,700 300,500» «type \"text\"» «type! \"text then Enter\"» «key ctrl+s» "
            "«scroll down 3» «wait 300» «open Apple Music» «focus \"Paint\"» «done \"what is now visible\"»\n"
            "Rules:\n"
            "- Coordinates MUST be integers 0..1000 (NEVER write literal letters like x or y!).\n"
            f"- {launch_hint} If another window stole focus, use «focus \"App Name\"» (instant zero-misclick focus recovery).\n"
            "- Browsers (Chrome/Edge): if 'Who's using Chrome?' profile picker is open, click the primary profile FIRST and STOP that turn. To open a URL, press «key ctrl+l» then «type! \"https://...\"» (do NOT eyeball address-bar coords).\n"
            "- When a control has a yellow numbered tag [1], [2], ... on screen, use «click_id N» (or «dclick_id N» to double-click a song row/desktop icon) for instant 100% pixel-exact clicking!\n"
            "- Taskbar & Desktop apps: ALWAYS use their yellow [N] tag («click_id N»), «click_ui \"App Name\"», or «open App Name» — NEVER eyeball raw coordinates on the dense taskbar, and NEVER click unrelated taskbar icons like Chrome when the target app is already open.\n"
            "- After clicking a taskbar icon, menu, Start search result, or dialog button, STOP your reply there — do NOT chain clicks into a window that hasn't opened yet.\n"
            "- Tiny/blocked windows: if an app says 'Resize the window to resume' or looks clipped, press «key win+up» FIRST to maximize it. If a browser opens an 'Open <App>?' modal, click its 'Open <App>' button (or press «key ctrl+w» to close an unwanted tab).\n"
            "- Prefer «click_id N» or «click_ui \"Control Name\"» for named buttons/tools/swatches (zero pixel drift!) "
            "and chain predictable UI bursts in one reply (e.g. «click_ui \"Fill with color\"» «click_ui \"Red\"» «click 480,550»).\n"
            "- Media apps (Apple Music/Spotify/YouTube): a single click on a track row only selects it — DOUBLE-CLICK the track («dclick_id N» or «dclick x,y») or click its Play button (▶). Before outputting «done», verify playback actually started (Play ▶ changed to Pause ❚❚ or the track timer/Now Playing bar changed); NEVER claim a song is playing if it is still paused.\n"
            "- Drawing/Coloring in Paint: FIRST check the white canvas bounds and cyan ruler ticks. Keep ALL draw/drag "
            "points strictly inside the white canvas with >=30 margin. Remember SMALLER y is HIGHER (so a house roof sits "
            "from y_top to y_top - height, NEVER below y_top!). Draw the main shape + connected details cleanly using the exact "
            "coordinates shown in 'Last drawn/dragged anchor' — if strokes go wrong, press «key ctrl+z» to undo. To COLOR inside "
            "a closed shape, FIRST verify the Fill/Bucket tool (NOT Pencil!) is highlighted in Tools, then click the color swatch, "
            "then click INSIDE the shape. Press «key esc» to commit a shape before switching tools.\n"
            "- Messaging apps (WhatsApp/Slack/etc.): click the message input box (e.g. 'Type a message'), then «type! \"msg\"» "
            "to type AND press Enter to send.\n"
            "- NEVER put «done» in the same reply as actions — execute actions first, inspect the next screenshot, and ONLY "
            "output «done \"...\"» alone on a verification turn once the result is visibly confirmed on screen."
        )

    async def _fetch_ui_elements(self, device_id: str | None) -> tuple[list[dict[str, Any]], str]:
        """Best-effort OS UIA / AT-SPI2 foreground controls for Set-of-Mark [N] tags & click_id."""
        has_cap = getattr(self.node_bridge, "session_has_capability", None)
        if not callable(has_cap) or not has_cap("inspect_ui", device_id=device_id):
            return [], ""
        try:
            res = await self.node_bridge.call_tool(
                device_id, "inspect_ui", {"max_elements": 80}, timeout_s=3.8, confirmed=True
            )
            if not res.get("ok"):
                return [], ""
            raw_elems = (res.get("data") or {}).get("elements") or []
            elems: list[dict[str, Any]] = []
            parts: list[str] = []
            for el in raw_elems[:80]:
                if not isinstance(el, dict):
                    continue
                name = str(el.get("name") or "").strip()[:28]
                r = el.get("norm_rect")
                if name and isinstance(r, list) and len(r) == 4:
                    elems.append(el)
                    parts.append(f"[{len(elems)}]{name}")
            return elems, ", ".join(parts)
        except Exception:
            return [], ""

    # ------------------------------------------------------------------ execution helpers
    def _launch_steps(self, name: str, os_name: str) -> list[dict[str, Any]]:
        clean = str(name or "").strip()[:80]
        if not clean:
            return []
        if os_name in {"", "windows"}:
            low = clean.lower().strip()
            resolved = _WINDOWS_APP_ALIASES.get(low, clean)
            res_low = resolved.lower().strip()
            is_win32 = (
                res_low in _WINDOWS_WIN32_EXES
                or res_low.endswith(".exe")
                or res_low.startswith(("ms-", "http://", "https://", "shell:"))
                or (len(resolved) >= 3 and resolved[1] == ":")
            )
            if is_win32:
                return [
                    {"action": "press_key", "args": {"keys": "win+r"}},
                    {"action": "sleep_ms", "args": {"ms": 420}},
                    {"action": "type_text", "args": {"text": resolved, "paste_fast": False}},
                    {"action": "press_key", "args": {"keys": "enter"}},
                    {"action": "sleep_ms", "args": {"ms": 950}},
                ]
            # Microsoft Store / UWP apps (Apple Music, Solitaire, WhatsApp, etc.) have no Win+R exe name;
            # launch via visible Windows Start Search instead!
            return [
                {"action": "press_key", "args": {"keys": "win"}},
                {"action": "sleep_ms", "args": {"ms": 450}},
                {"action": "type_text", "args": {"text": resolved, "paste_fast": False}},
                {"action": "sleep_ms", "args": {"ms": 700}},
                {"action": "press_key", "args": {"keys": "enter"}},
                {"action": "sleep_ms", "args": {"ms": 1200}},
            ]
        return [
            {"action": "press_key", "args": {"keys": "super"}},
            {"action": "sleep_ms", "args": {"ms": 450}},
            {"action": "type_text", "args": {"text": clean, "paste_fast": False}},
            {"action": "press_key", "args": {"keys": "enter"}},
            {"action": "sleep_ms", "args": {"ms": 900}},
        ]

    async def _exec(
        self, steps: list[dict[str, Any]], device_id: str | None, *, capture_after: bool
    ) -> dict[str, Any]:
        return await self.node_bridge.call_batch(
            steps,
            device_id=device_id,
            stop_on_error=True,
            capture_after=capture_after,
        )

    async def _emit(self, on_step: StepCallback | None, payload: dict[str, Any]) -> None:
        if on_step is None:
            return
        try:
            await on_step(payload)
        except Exception:
            pass

    async def _decide_and_execute(
        self,
        prompt: str,
        raw: bytes,
        w: int,
        h: int,
        device_id: str | None,
        os_name: str,
        *,
        tier: str = "fast",
    ) -> dict[str, Any]:
        """Stream the VLM reply and dispatch each action while later ones are still decoding.

        The most recent action is held back so the final batch can carry ``capture_after``.
        """
        t0 = time.perf_counter()
        labels: list[str] = []
        executed: list[list[dict[str, Any]]] = []
        held: list[dict[str, Any]] | None = None
        done_summary: str | None = None
        full_text: list[str] = []
        error: str | None = None
        cancelled = False

        async def _run(steps: list[dict[str, Any]], capture: bool) -> dict[str, Any]:
            res = await self._exec(steps, device_id, capture_after=capture)
            executed.append(steps)
            return res

        stream_fn = getattr(self.router, "stream_analyze_image", None)
        last_res: dict[str, Any] = {}
        provider = getattr(self.router, "last_vision_provider", "")

        if stream_fn is not None:
            parser = StreamingRILParser()
            try:
                gen = stream_fn(prompt=prompt, image_bytes=raw, mime_type="image/jpeg", max_tokens=160, tier=tier)
            except TypeError:
                gen = stream_fn(prompt=prompt, image_bytes=raw, mime_type="image/jpeg", max_tokens=160)
            async with contextlib.aclosing(gen):
                async for piece in gen:
                    full_text.append(piece)
                    for ev in parser.feed(piece):
                        if ev.kind != "action":
                            continue
                        item = ril_step_to_cursor_item(ev.step)
                        if item is None:
                            continue
                        if item["action"] == "done":
                            done_summary = str(item.get("summary") or "")
                            break
                        steps = self._to_batch_steps(item, w, h, os_name)
                        if not steps:
                            continue
                        labels.append(_item_label(item, self._active_ui_elements))
                        if held is not None:
                            last_res = await _run(held, False)
                            if not last_res.get("ok"):
                                error = str(last_res.get("error") or "Remote cursor batch failed.")
                                cancelled = bool(last_res.get("cancelled"))
                                held = None
                                break
                        held = steps
                    if done_summary is not None or error is not None:
                        break
            provider = getattr(self.router, "last_vision_provider", provider)
            text = "".join(full_text)
            if not labels and done_summary is None and error is None:
                # No RIL in the stream: fall back to JSON parsing of the full reply.
                items = self._items_from_text(text)
                held, labels, done_summary = self._items_to_batch(items, w, h, os_name)
        else:
            try:
                resp = await self.router.analyze_image(prompt=prompt, image_bytes=raw, mime_type="image/jpeg", tier=tier)
            except TypeError:
                resp = await self.router.analyze_image(prompt=prompt, image_bytes=raw, mime_type="image/jpeg")
            provider = f"{getattr(resp, 'provider', '')}/{getattr(resp, 'model', '')}"
            text = resp.text or ""
            items = self._items_from_text(text)
            held, labels, done_summary = self._items_to_batch(items, w, h, os_name)

        vlm_ms = int((time.perf_counter() - t0) * 1000)
        action_ts = time.monotonic()
        if held and error is None:
            last_res = await _run(held, True)
            action_ts = time.monotonic()
            if not last_res.get("ok"):
                error = str(last_res.get("error") or "Remote cursor batch failed.")
                cancelled = bool(last_res.get("cancelled"))
        return {
            "labels": labels,
            "executed": executed,
            "done_summary": done_summary,
            "error": error,
            "cancelled": cancelled,
            "last_res": last_res,
            "text": text,
            "vlm_ms": vlm_ms,
            "action_ts": action_ts,
            "provider": provider,
            "tier": tier,
        }

    def _items_from_text(self, text: str) -> list[dict[str, Any]]:
        items = parse_ril_items(text)
        if items:
            return items
        parsed = _parse_cursor_response(text)
        if not parsed:
            return []
        return [parsed]

    def _items_to_batch(
        self, items: list[dict[str, Any]], w: int, h: int, os_name: str
    ) -> tuple[list[dict[str, Any]] | None, list[str], str | None]:
        steps: list[dict[str, Any]] = []
        labels: list[str] = []
        done_summary: str | None = None
        for item in items:
            act = str(item.get("action") or "").strip().lower()
            if act == "done":
                done_summary = str(item.get("summary") or "")
                break
            sub = self._to_batch_steps(item, w, h, os_name)
            if sub:
                steps.extend(sub)
                labels.append(_item_label(item, self._active_ui_elements))
        return (steps[:32] or None), labels, done_summary

    # ------------------------------------------------------------------ main loop
    async def run_goal(
        self,
        goal: str,
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        device_id: str | None = None,
        on_step: StepCallback | None = None,
    ) -> dict[str, Any]:
        """Execute a desktop goal strictly using visible cursor & keyboard actions."""
        if not self.node_bridge or not self.node_bridge.is_remote_target_active():
            return {"ok": False, "goal": goal, "error": "No paired target PC is connected.", "steps": []}

        clamped_steps = max(1, min(HARD_MAX_STEPS, int(max_steps)))
        os_fn = getattr(self.node_bridge, "active_device_os", None)
        try:
            os_name = str(os_fn(device_id) if os_fn else "").lower()
        except Exception:
            os_name = ""
        history: list[dict[str, Any]] = []
        sig_counts: dict[str, int] = {}
        target_counts: dict[tuple[Any, ...], int] = {}
        last_target: tuple[Any, ...] | None = None
        same_target_streak = 0
        loop_warning = ""
        no_change_streak = 0
        changed_steps = 0
        done_rejects = 0
        reject_done_note = ""
        last_action_ts = time.monotonic()
        t_start = time.perf_counter()

        def _elapsed() -> int:
            return int((time.perf_counter() - t_start) * 1000)

        def _tier_counts() -> dict[str, int]:
            fast_n = sum(1 for it in history if it.get("action") == "actions" and it.get("tier") != "expert")
            expert_n = sum(1 for it in history if it.get("action") == "actions" and it.get("tier") == "expert")
            return {"fast_steps": fast_n, "expert_steps": expert_n}

        escalate_next = False

        ok_f, raw, w, h, err = await self._grab_frame(device_id, prefer_cached=True)
        if not ok_f:
            return {"ok": False, "goal": goal, "error": err, "steps": history}

        ui_elements, ui_hint = await self._fetch_ui_elements(device_id)
        self._active_ui_elements = ui_elements
        active_window = await self._fetch_active_window(device_id)
        audit_rejects = 0
        last_audit: dict[str, Any] | None = None
        wants_canvas = bool(re.search(r"\b(draw|paint|sketch|house|shape|canvas|colou?r)\b", goal, re.IGNORECASE))
        pending_roi_bytes: bytes | None = None
        pending_roi_norm: list[int] | None = None
        last_cursor_norm: tuple[int, int] | None = None

        for step_idx in range(1, clamped_steps + 1):
            dt_ms = int((time.monotonic() - last_action_ts) * 1000)
            canvas_norm: list[int] | None = None
            if wants_canvas and w > 0 and h > 0:
                cb = detect_canvas_bounds(raw)
                if cb and len(cb) == 4:
                    canvas_norm = [
                        round((cb[0] / w) * 1000),
                        round((cb[1] / h) * 1000),
                        round((cb[2] / w) * 1000),
                        round((cb[3] / h) * 1000),
                    ]

            # Hybrid Global Anchor + Padded Delta ROI:
            # Refresh full global frame on step 1, every 4th step, drawing/toolbar tasks (which need
            # both the top ribbon and canvas simultaneously), or after any stall/rejection.
            # Automatic 2x Coarse-to-Fine Zoom right after 1 missed click so tiny 20px icons
            # are inspected at native resolution with a fine 50-unit micro-grid.
            zoom_bytes: bytes | None = None
            zoom_norm: list[int] | None = None
            if no_change_streak == 1 and last_cursor_norm is not None:
                zoom_bytes, zoom_norm = crop_zoom_around(raw, last_cursor_norm, radius_norm=160)

            use_zoom = zoom_bytes is not None and zoom_norm is not None
            use_roi = (
                not use_zoom
                and not wants_canvas
                and pending_roi_bytes is not None
                and pending_roi_norm is not None
                and step_idx > 1
                and (step_idx % 4 != 0)
                and no_change_streak == 0
                and not reject_done_note
            )
            roi_for_prompt = zoom_norm if use_zoom else (pending_roi_norm if use_roi else None)
            base_for_vlm = zoom_bytes if use_zoom else (pending_roi_bytes if use_roi else raw)
            som_for_frame = ui_elements
            if use_zoom and zoom_norm is not None:
                zx0, zy0, zx1, zy1 = zoom_norm
                som_for_frame = [
                    el for el in ui_elements
                    if isinstance(el.get("norm_rect"), (list, tuple))
                    and len(el["norm_rect"]) == 4
                    and zx0 <= (int(el["norm_rect"][0]) + int(el["norm_rect"][2])) // 2 <= zx1
                    and zy0 <= (int(el["norm_rect"][1]) + int(el["norm_rect"][3])) // 2 <= zy1
                ]
            frame_for_vlm = annotate_coordinate_grid(
                base_for_vlm,
                roi_norm=roi_for_prompt,
                cursor_norm=last_cursor_norm,
                som_elements=som_for_frame,
            )

            prompt = self._build_prompt(
                goal,
                w=w,
                h=h,
                step_idx=step_idx,
                max_steps=clamped_steps,
                dt_ms=dt_ms,
                history=history,
                no_change_streak=no_change_streak,
                os_name=os_name,
                canvas_norm=canvas_norm,
                roi_norm=roi_for_prompt,
                cursor_norm=last_cursor_norm,
                ui_hint=ui_hint,
                active_window=active_window,
                reject_done_note=reject_done_note,
                loop_warning=loop_warning,
            )
            use_expert = (
                escalate_next
                or (wants_canvas and step_idx == 1)
                or no_change_streak >= 1
                or same_target_streak == 2
                or bool(reject_done_note)
            )
            step_tier = "expert" if use_expert else "fast"
            escalate_next = False
            reject_done_note = ""
            loop_warning = ""
            try:
                out = await self._decide_and_execute(
                    prompt, frame_for_vlm, w, h, device_id, os_name, tier=step_tier
                )
            except Exception as exc:  # provider exhaustion etc.
                return {"ok": False, "goal": goal, "error": str(exc), "steps": history, "elapsed_ms": _elapsed(), **_tier_counts()}

            labels = out["labels"]
            if out["error"]:
                history.append({"step": step_idx, "action": "error", "detail": out["error"], "changed": False})
                await self._emit(on_step, {"step": step_idx, "max_steps": clamped_steps, "text": f"✖ {out['error']}"})
                return {
                    "ok": False,
                    "goal": goal,
                    "error": "Stopped by user." if out["cancelled"] else out["error"],
                    "steps": history,
                    "elapsed_ms": _elapsed(),
                }

            if not labels and out["done_summary"] is not None:
                # Anti-hallucination verification: never accept "done" if ZERO actions visibly changed the screen.
                if changed_steps == 0 and done_rejects < 1:
                    done_rejects += 1
                    reject_done_note = (
                        "0 actions have visibly changed the screen yet. Do NOT output «done» until you actually "
                        "perform the requested cursor/drawing action and see pixel changes!"
                    )
                    pending_roi_bytes = None
                    pending_roi_norm = None
                    continue
                if changed_steps == 0:
                    return {
                        "ok": False,
                        "goal": goal,
                        "done": False,
                        "error": "No visible pixel change occurred on screen; refusing to report false completion.",
                        "steps": history,
                        "elapsed_ms": _elapsed(),
                        "provider": out["provider"],
                    }
                summary = out["done_summary"] or f"Completed '{goal}' via cursor control."
                audit = await self._verify_goal_on_screen(
                    goal,
                    claimed_summary=summary,
                    raw_frame=raw,
                    active_window=active_window,
                    history=history,
                )
                if audit is not None:
                    last_audit = audit
                    if not audit.get("pass"):
                        if audit_rejects < 2 and step_idx < clamped_steps:
                            audit_rejects += 1
                            reject_done_note = (
                                f"VISUAL AUDIT FAILED — On screen: {audit.get('observed') or 'goal not satisfied'}. "
                                f"Fix now: {audit.get('missing') or 'complete or correct the visible result before outputting done'}."
                            )
                            pending_roi_bytes = None
                            pending_roi_norm = None
                            continue
                        obs = audit.get("observed") or summary
                        miss = audit.get("missing") or ""
                        fail_sum = f"[INCOMPLETE — visual audit failed] {obs}" + (f" Missing/wrong: {miss}" if miss else "")
                        await self._emit(on_step, {"step": step_idx, "max_steps": clamped_steps, "text": f"✖ {fail_sum}"})
                        return {
                            "ok": True,
                            "goal": goal,
                            "done": False,
                            "summary": fail_sum,
                            "audit": audit,
                            "active_window": active_window,
                            "steps": history,
                            "elapsed_ms": _elapsed(),
                            "provider": out["provider"],
                            **_tier_counts(),
                        }
                    if audit.get("observed"):
                        summary = audit["observed"]
                await self._emit(on_step, {"step": step_idx, "max_steps": clamped_steps, "text": f"✔ {summary}"})
                return {
                    "ok": True,
                    "goal": goal,
                    "done": True,
                    "summary": summary,
                    "audit": last_audit,
                    "active_window": active_window,
                    "steps": history,
                    "elapsed_ms": _elapsed(),
                    "provider": out["provider"],
                    **_tier_counts(),
                }

            if not labels:
                history.append({"step": step_idx, "action": "parse_error", "detail": out["text"][:140], "changed": False, "tier": step_tier})
                escalate_next = True
                no_change_streak += 1
                pending_roi_bytes = None
                pending_roi_norm = None
                if no_change_streak >= 3:
                    break
                continue

            sig = json.dumps(out["executed"], sort_keys=True)
            sig_counts[sig] = sig_counts.get(sig, 0) + 1

            prev_raw = raw
            raw_after, aw, ah, changed = await self._settle_frame(device_id, prev_raw, out["last_res"], out["action_ts"])
            last_action_ts = time.monotonic()
            if raw_after:
                raw = raw_after
                if aw > 0 and ah > 0:
                    w, h = aw, ah
            new_cur = _extract_last_cursor_norm(out["executed"], w, h)
            if new_cur is not None:
                last_cursor_norm = new_cur

            changed_frac = 0.0
            if changed:
                changed_steps += 1
                no_change_streak = 0
                pending_roi_bytes, pending_roi_norm, changed_frac = extract_delta_roi(prev_raw, raw)
            else:
                no_change_streak += 1
                pending_roi_bytes = None
                pending_roi_norm = None

            # Refresh UIA controls after launches, clicks, keystrokes, stalls, or meaningful UI transitions
            # so stale yellow [N] tags never remain over newly opened menus/dialogs/windows.
            did_ui_change = any(
                lbl.startswith(("open ", "focus ", "click_id ", "dclick_id ", "click_ui ", "key ", "dclick "))
                for lbl in labels
            )
            if did_ui_change or changed_frac >= 0.04 or no_change_streak >= 1:
                ref_elems, ref_hint = await self._fetch_ui_elements(device_id)
                new_win = await self._fetch_active_window(device_id)
                if new_win:
                    active_window = new_win
                if ref_elems:
                    ui_elements = ref_elems
                    self._active_ui_elements = ref_elems
                    ui_hint = ref_hint
                elif changed_frac >= 0.12 or any(lbl.startswith("open ") for lbl in labels):
                    # Window transitioned and new UIA tree is empty/unavailable: clear stale tags!
                    ui_elements = []
                    self._active_ui_elements = []
                    ui_hint = ""

            # Track repeated clicks at the same target even when hover/animation makes changed=True.
            primary_target = _extract_primary_target(labels, out["executed"], w, h)
            if primary_target is not None:
                target_counts[primary_target] = target_counts.get(primary_target, 0) + 1
                if primary_target == last_target:
                    same_target_streak += 1
                else:
                    last_target = primary_target
                    same_target_streak = 1
                if same_target_streak == 2:
                    loop_warning = (
                        f"You just clicked the SAME target ({labels[0]}) TWICE without completing the goal. "
                        "Do NOT click it a third time — switch strategy: try «dclick» / «dclick_id», «key enter», "
                        "«key win+up» to maximize a tiny window, «click_ui», or search!"
                    )
                    pending_roi_bytes = None
                    pending_roi_norm = None
            else:
                last_target = None
                same_target_streak = 0
            detail = "; ".join(labels)
            history.append(
                {
                    "step": step_idx,
                    "action": "actions",
                    "detail": detail,
                    "batch_len": sum(len(s) for s in out["executed"]),
                    "changed": changed,
                    "used_roi": use_roi,
                    "tier": step_tier,
                    "provider": out["provider"],
                    "vlm_ms": out["vlm_ms"],
                }
            )
            s2_badge = "[S2] " if step_tier == "expert" else ""
            await self._emit(
                on_step,
                {
                    "step": step_idx,
                    "max_steps": clamped_steps,
                    "text": f"Step {step_idx}/{clamped_steps}: {s2_badge}{detail} ({out['vlm_ms']} ms{' · ROI' if use_roi else ''})",
                },
            )

            # Golden rule of closed-loop verification: if the model emitted actions AND «done» in the
            # same turn, do NOT finish yet — let the next iteration inspect the post-action screenshot first!
            if out["done_summary"] is not None:
                pending_roi_bytes = None
                pending_roi_norm = None

            if (not changed and sig_counts[sig] >= 3) or same_target_streak >= 3 or (
                primary_target is not None and target_counts.get(primary_target, 0) >= 4
            ):
                return {
                    "ok": False,
                    "goal": goal,
                    "done": False,
                    "error": f"Stopped repeat-click loop on '{detail}' after {target_counts.get(primary_target, sig_counts[sig]) if primary_target is not None else sig_counts[sig]} tries without finishing '{goal}'.",
                    "steps": history,
                    "elapsed_ms": _elapsed(),
                    **_tier_counts(),
                }
            if no_change_streak >= 4:
                break

        return {
            "ok": True,
            "goal": goal,
            "done": False,
            "summary": f"Executed {len(history)} cursor step(s) toward '{goal}'.",
            "steps": history,
            "elapsed_ms": _elapsed(),
            **_tier_counts(),
        }

    # ------------------------------------------------------------------ item -> batch
    def _to_batch_steps(self, item: dict[str, Any], w: int, h: int, os_name: str = "") -> list[dict[str, Any]]:
        act = str(item.get("action") or "").strip().lower()
        try:
            if act == "batch" and isinstance(item.get("actions"), list):
                out: list[dict[str, Any]] = []
                for sub in item["actions"][:16]:
                    if isinstance(sub, dict):
                        out.extend(self._to_batch_steps(sub, w, h, os_name))
                return out
            if act in {"click", "double_click", "right_click"} and "x" in item and "y" in item:
                px, py = _norm_to_px(item["x"], w), _norm_to_px(item["y"], h)
                btn = "right" if act == "right_click" else str(item.get("button") or "left").lower()
                dbl = (act == "double_click") or bool(item.get("double", False))
                return [{"action": "click", "args": {"x": px, "y": py, "button": btn, "double": dbl, "fast": True}}]
            if act == "click_ui":
                name = str(item.get("name") or "").strip()
                if not name:
                    return []
                return [{"action": "click_ui", "args": {"name": name, "button": "left", "double": False}}]
            if act == "click_id":
                cid = int(item.get("id") or 0)
                if not (1 <= cid <= len(self._active_ui_elements)):
                    return []
                el = self._active_ui_elements[cid - 1]
                r = el.get("norm_rect")
                if not isinstance(r, (list, tuple)) or len(r) != 4:
                    return []
                cx = (int(r[0]) + int(r[2])) // 2
                cy = (int(r[1]) + int(r[3])) // 2
                px, py = _norm_to_px(cx, w), _norm_to_px(cy, h)
                return [{
                    "action": "click",
                    "args": {
                        "x": px,
                        "y": py,
                        "button": "left",
                        "double": bool(item.get("double", False)),
                        "fast": True,
                    },
                }]
            if act == "move" and "x" in item and "y" in item:
                return [{"action": "move_mouse", "args": {"x": _norm_to_px(item["x"], w), "y": _norm_to_px(item["y"], h)}}]
            if act == "drag" and all(k in item for k in ("x1", "y1", "x2", "y2")):
                return [
                    {
                        "action": "drag_mouse",
                        "args": {
                            "x1": _norm_to_px(item["x1"], w),
                            "y1": _norm_to_px(item["y1"], h),
                            "x2": _norm_to_px(item["x2"], w),
                            "y2": _norm_to_px(item["y2"], h),
                            "button": str(item.get("button") or "left").lower(),
                            "steps": int(item.get("steps", 14)),
                        },
                    }
                ]
            if act == "draw" and isinstance(item.get("points"), list):
                pts = [
                    [_norm_to_px(p[0], w), _norm_to_px(p[1], h)]
                    for p in item["points"][:256]
                    if isinstance(p, (list, tuple)) and len(p) == 2
                ]
                if len(pts) < 2:
                    return []
                return [{"action": "draw_path", "args": {"points": pts, "button": "left", "steps_per_segment": 10}}]
            if act == "scroll":
                return [
                    {
                        "action": "scroll",
                        "args": {
                            "direction": str(item.get("direction") or "down").lower(),
                            "amount": max(1, min(20, int(item.get("amount", 3)))),
                        },
                    }
                ]
            if act == "type" and isinstance(item.get("text"), str) and item["text"]:
                steps: list[dict[str, Any]] = [
                    {
                        "action": "type_text",
                        "args": {
                            "text": item["text"],
                            "paste_fast": len(item["text"]) >= 128 and "\n" in item["text"],
                        },
                    }
                ]
                if item.get("press_enter"):
                    steps.append({"action": "press_key", "args": {"keys": "enter"}})
                return steps
            if act == "key" and (item.get("keys") or item.get("chord")):
                return [{"action": "press_key", "args": {"keys": str(item.get("keys") or item.get("chord"))}}]
            if act == "wait":
                return [{"action": "sleep_ms", "args": {"ms": max(50, min(2000, int(item.get("ms", 300))))}}]
            if act == "launch":
                return self._launch_steps(str(item.get("name") or ""), os_name)
            if act == "focus":
                tq = str(item.get("title_query") or "").strip()
                if not tq:
                    return []
                return [{"action": "focus_window", "args": {"title_query": tq}}]
        except (TypeError, ValueError):
            return []
        return []
