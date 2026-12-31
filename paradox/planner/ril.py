"""PARADOX-RIL: Compact Real-Time Interaction Language inspired by FlashCUA.

Compresses single-step GUI/desktop commands from ~40-120 JSON tokens down to
<10 tokens (e.g. ``«click 512,340»``, ``«type! "hello"»``, ``«key ctrl+l»``)
and provides an incremental streaming parser so typing/actions can dispatch
token-by-token instead of waiting for end-of-turn generation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_RIL_CMD_RE = re.compile(r"«\s*([^«»]+?)\s*»")
_COORD_RE = re.compile(r"^\(?\s*(-?\d+)\s*,\s*(-?\d+)\s*\)?$")

_SUPPORTED_VERBS = frozenset(
    {
        "click",
        "click_ui",
        "click_id",
        "dclick_id",
        "rclick",
        "dclick",
        "doubleclick",
        "type",
        "type!",
        "key",
        "scroll",
        "open",
        "focus",
        "url",
        "shot",
        "wait",
        "move",
        "drag",
        "draw",
        "done",
    }
)

_POINT_RE = re.compile(r"(-?\d+)\s*,\s*(-?\d+)")


def _parse_points(arg_str: str) -> list[list[int]]:
    return [[int(m.group(1)), int(m.group(2))] for m in _POINT_RE.finditer(arg_str or "")]


def _strip_quotes(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {'"', "'"}:
        return s[1:-1].replace('\\"', '"').replace("\\'", "'")
    return s


def parse_ril_command(body: str) -> dict[str, Any] | None:
    """Parse the inside of a single ``«...»`` RIL command into a TaskPlanner step."""
    text = (body or "").strip()
    if not text:
        return None
    parts = text.split(None, 1)
    verb = parts[0].lower()
    arg_str = parts[1].strip() if len(parts) > 1 else ""
    if verb not in _SUPPORTED_VERBS:
        return None

    if verb in {"click", "rclick", "dclick", "doubleclick"}:
        button = "right" if verb == "rclick" else "left"
        clicks = 2 if verb in {"dclick", "doubleclick"} else 1
        tokens = arg_str.split()
        if len(tokens) == 2 and tokens[0].lower() in {"left", "right", "middle"}:
            button = tokens[0].lower()
            coord_raw = tokens[1]
        else:
            coord_raw = arg_str
        m = _COORD_RE.match(coord_raw)
        if not m:
            return None
        args: dict[str, Any] = {"x": int(m.group(1)), "y": int(m.group(2)), "button": button}
        if clicks == 2:
            args["double"] = True
        return {"tool": "CLICK_SCREEN", "args": args, "reason": f"RIL {verb}"}

    if verb == "click_ui":
        target = _strip_quotes(arg_str)
        if not target:
            return None
        return {"tool": "CLICK_UI", "args": {"name": target}, "reason": "RIL click_ui"}

    if verb in {"click_id", "dclick_id"}:
        raw_id = arg_str.strip().strip("[]#()., ")
        if not re.fullmatch(r"\d+", raw_id):
            return None
        cid = int(raw_id)
        if not (1 <= cid <= 200):
            return None
        id_args: dict[str, Any] = {"id": cid}
        if verb == "dclick_id":
            id_args["double"] = True
        return {"tool": "CLICK_ID", "args": id_args, "reason": f"RIL {verb}"}

    if verb in {"type", "type!"}:
        if not arg_str:
            return None
        val = _strip_quotes(arg_str)
        if not val:
            return None
        step_args: dict[str, Any] = {"text": val}
        if verb == "type!":
            step_args["press_enter"] = True
        return {"tool": "TYPE_TEXT", "args": step_args, "reason": f"RIL {verb}"}

    if verb == "key":
        if not arg_str:
            return None
        return {"tool": "PRESS_KEY", "args": {"key": _strip_quotes(arg_str)}, "reason": "RIL key"}

    if verb == "scroll":
        tokens = arg_str.split()
        direction = "down"
        amount = 3
        for tok in tokens:
            low = tok.lower()
            if low in {"up", "down", "left", "right"}:
                direction = low
            elif re.fullmatch(r"\d+", tok):
                amount = max(1, min(20, int(tok)))
        return {"tool": "SCROLL", "args": {"direction": direction, "clicks": amount}, "reason": "RIL scroll"}

    if verb == "open":
        target = _strip_quotes(arg_str)
        if not target:
            return None
        return {"tool": "OPEN_APP", "args": {"app_name": target}, "reason": "RIL open"}

    if verb == "focus":
        target = _strip_quotes(arg_str)
        if not target:
            return None
        return {"tool": "FOCUS_WINDOW", "args": {"title_query": target}, "reason": "RIL focus"}

    if verb == "url":
        target = _strip_quotes(arg_str)
        if not target.startswith(("http://", "https://")):
            return None
        return {"tool": "OPEN_URL", "args": {"url": target}, "reason": "RIL url"}

    if verb == "shot":
        return {"tool": "SCREENSHOT", "args": {}, "reason": "RIL screenshot"}

    if verb == "move":
        pts = _parse_points(arg_str)
        if len(pts) != 1:
            return None
        return {"tool": "MOVE_MOUSE", "args": {"x": pts[0][0], "y": pts[0][1]}, "reason": "RIL move"}

    if verb == "drag":
        pts = _parse_points(arg_str)
        if len(pts) != 2:
            return None
        return {
            "tool": "DRAG_MOUSE",
            "args": {"x1": pts[0][0], "y1": pts[0][1], "x2": pts[1][0], "y2": pts[1][1]},
            "reason": "RIL drag",
        }

    if verb == "draw":
        pts = _parse_points(arg_str)
        if len(pts) < 2:
            return None
        return {"tool": "DRAW_PATH", "args": {"points": pts[:256]}, "reason": "RIL draw"}

    if verb == "done":
        return {"tool": "DONE", "args": {"summary": _strip_quotes(arg_str)}, "reason": "RIL done"}

    if verb == "wait":
        ms = 250
        if arg_str and re.fullmatch(r"\d+", arg_str):
            ms = max(50, min(5000, int(arg_str)))
        return {"tool": "WAIT_SETTLE", "args": {"ms": ms}, "reason": "RIL wait"}

    return None


def parse_ril_plan(text: str) -> dict[str, Any] | None:
    """Extract one or more ``«...»`` RIL commands into a standard plan dict."""
    raw = text or ""
    if "«" not in raw or "»" not in raw:
        return None
    steps: list[dict[str, Any]] = []
    for m in _RIL_CMD_RE.finditer(raw):
        step = parse_ril_command(m.group(1))
        if step is not None and step["tool"] != "DONE":
            steps.append(step)
    if not steps:
        return None
    return {"goal": f"Execute {steps[0]['tool']}", "steps": steps[:12], "format": "ril"}


def is_ril_prefix(text: str) -> bool:
    """Return True when streamed text begins with a PARADOX-RIL command."""
    return (text or "").lstrip().startswith("«")


def ril_instructions() -> str:
    """Compact system-prompt rules teaching PARADOX-RIL for single-step reflexes."""
    return (
        "\n- For ultra-fast single-step desktop reflexes (when NOT headless), you may output bare PARADOX-RIL "
        "commands on the very first character (much shorter/faster than JSON):\n"
        "  «click_id 14» | «click 512,340» | «click_ui \"Save\"» | «rclick 512,340» | «dclick 512,340» | «type \"hello\"» | «type! \"search\"» | "
        "«key ctrl+l» | «scroll down 3» | «move 512,340» | «drag 100,200 300,400» | «open chromium» | "
        "«url https://example.com» | «shot»\n"
        "  Use full ```paradox-plan``` JSON for complex multi-step DAGs or non-reflex tools."
    )


@dataclass
class StreamingRILEvent:
    """Event emitted incrementally while decoding a RIL token stream."""

    kind: str  # "type_chunk" | "action"
    text: str = ""
    step: dict[str, Any] | None = None
    submit: bool = False


@dataclass
class StreamingRILParser:
    """Incremental parser dispatching ``«type ...»`` chunks & actions before EOS."""

    _buf: str = ""
    _in_cmd: bool = False
    _emitted_type_len: int = 0
    _cmd_start_pos: int = 0
    events: list[StreamingRILEvent] = field(default_factory=list)

    def feed(self, delta: str) -> list[StreamingRILEvent]:
        if not delta:
            return []
        self._buf += delta
        out: list[StreamingRILEvent] = []

        while True:
            if not self._in_cmd:
                idx = self._buf.find("«")
                if idx < 0:
                    # Drop non-command preamble cleanly while keeping buffer bounded
                    if len(self._buf) > 128:
                        self._buf = self._buf[-16:]
                    break
                self._buf = self._buf[idx + 1 :]
                self._in_cmd = True
                self._emitted_type_len = 0

            close_idx = self._buf.find("»")

            # Stream partial text chunks for «type "..."» before closing guillemet arrives
            if self._buf.lstrip().startswith(("type ", "type! ")):
                lstrip_buf = self._buf.lstrip()
                submit = lstrip_buf.startswith("type! ")
                payload_region = lstrip_buf[6:] if submit else lstrip_buf[5:]
                if close_idx >= 0:
                    raw_inside = self._buf[:close_idx].lstrip()
                    payload_region = raw_inside[6:] if submit else raw_inside[5:]
                clean_open = payload_region.lstrip()
                quote_char = clean_open[0] if clean_open and clean_open[0] in {'"', "'"} else ""
                body = clean_open[1:] if quote_char else clean_open
                if close_idx >= 0 and quote_char and body.endswith(quote_char):
                    body = body[:-1]
                elif quote_char and close_idx < 0 and body.endswith(quote_char):
                    body = body[:-1]
                if len(body) > self._emitted_type_len:
                    chunk = body[self._emitted_type_len :]
                    self._emitted_type_len = len(body)
                    if chunk:
                        ev = StreamingRILEvent(kind="type_chunk", text=chunk, submit=False)
                        out.append(ev)
                        self.events.append(ev)

            if close_idx < 0:
                break

            raw_cmd = self._buf[:close_idx]
            self._buf = self._buf[close_idx + 1 :]
            self._in_cmd = False
            self._emitted_type_len = 0
            step = parse_ril_command(raw_cmd)
            if step is not None:
                ev = StreamingRILEvent(kind="action", step=step, submit=bool(step.get("args", {}).get("press_enter")))
                out.append(ev)
                self.events.append(ev)

        return out
