"""Safe Linux mouse and keyboard automation (Wayland RemoteDesktop Portal + X11 xdotool)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

# Persistent Wayland RemoteDesktop helper executed via system python3 (/usr/bin/python3 with PyGObject)
_PORTAL_INPUT_WORKER = r"""
import json, os, sys, time
from pathlib import Path
import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

try:
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk
    _disp = Gdk.Display.get_default()
    if _disp and _disp.get_n_monitors() > 0:
        _g = _disp.get_monitor(0).get_geometry()
        _MON_W, _MON_H = int(_g.width), int(_g.height)
    else:
        _MON_W, _MON_H = 0, 0
except Exception:
    _MON_W, _MON_H = 0, 0

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
loop = GLib.MainLoop()
_TOKEN_PATH = Path(os.environ.get("PARADOX_DATA_DIR", Path.home() / ".paradox")) / "wayland_rd_token.txt"

def call_portal(method, args_var, iface="org.freedesktop.portal.RemoteDesktop"):
    box = {"code": -1, "results": {}}
    done = {"flag": False}
    def on_resp(conn, sender, path, ifc, signal, params):
        code, results = params.unpack()
        box["code"] = int(code)
        box["results"] = results
        done["flag"] = True
        loop.quit()

    sub = bus.signal_subscribe(
        "org.freedesktop.portal.Desktop",
        "org.freedesktop.portal.Request",
        "Response",
        None,
        None,
        Gio.DBusSignalFlags.NONE,
        on_resp,
    )
    try:
        bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            iface,
            method,
            args_var,
            GLib.VariantType("(o)"),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        GLib.timeout_add_seconds(25, loop.quit)
        if not done["flag"]:
            loop.run()
    finally:
        bus.signal_unsubscribe(sub)
    return box

def init_portal_session():
    saved_tok = ""
    try:
        if _TOKEN_PATH.is_file():
            saved_tok = _TOKEN_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        saved_tok = ""

    for attempt in range(2):
        tok1 = f"paradox_rd_{int(time.time()*1000)}_{attempt}"
        res1 = call_portal("CreateSession", GLib.Variant("(a{sv})", ({
            "handle_token": GLib.Variant("s", tok1),
            "session_handle_token": GLib.Variant("s", tok1 + "_s"),
        },)))
        sess = res1["results"].get("session_handle")
        if res1["code"] != 0 or not sess:
            return None, None, 0, 0, "RemoteDesktop CreateSession failed"

        rd_opts = {
            "handle_token": GLib.Variant("s", tok1 + "_d"),
            "types": GLib.Variant("u", 3),
            "persist_mode": GLib.Variant("u", 2),
        }
        if saved_tok:
            rd_opts["restore_token"] = GLib.Variant("s", saved_tok)
        res2 = call_portal("SelectDevices", GLib.Variant("(oa{sv})", (sess, rd_opts)))
        if res2["code"] != 0:
            return None, None, 0, 0, "RemoteDesktop SelectDevices failed"

        # Bind a ScreenCast monitor source to the same session so NotifyPointerMotionAbsolute has a valid stream ID
        sc_opts = {
            "handle_token": GLib.Variant("s", tok1 + "_sc"),
            "types": GLib.Variant("u", 1),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),
            "persist_mode": GLib.Variant("u", 2),
        }
        if saved_tok:
            sc_opts["restore_token"] = GLib.Variant("s", saved_tok)
        try:
            call_portal("SelectSources", GLib.Variant("(oa{sv})", (sess, sc_opts)), iface="org.freedesktop.portal.ScreenCast")
        except Exception:
            pass

        res3 = call_portal("Start", GLib.Variant("(osa{sv})", (sess, "", {
            "handle_token": GLib.Variant("s", tok1 + "_st"),
        })))
        if res3["code"] == 0:
            new_tok = str(res3["results"].get("restore_token") or "")
            if new_tok:
                try:
                    _TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
                    _TOKEN_PATH.write_text(new_tok, encoding="utf-8")
                    os.chmod(_TOKEN_PATH, 0o600)
                except Exception:
                    pass
            streams = res3["results"].get("streams") or []
            s_id, s_w, s_h = None, 0, 0
            if streams:
                s_id = int(streams[0][0])
                props = streams[0][1] if len(streams[0]) > 1 and isinstance(streams[0][1], dict) else {}
                sz = props.get("size")
                if sz and len(sz) == 2:
                    s_w, s_h = int(sz[0]), int(sz[1])
            return sess, s_id, s_w, s_h, ""

        if saved_tok:
            saved_tok = ""
            try:
                _TOKEN_PATH.unlink(missing_ok=True)
            except Exception:
                pass
            continue
        return None, None, 0, 0, "RemoteDesktop permission declined or cancelled"
    return None, None, 0, 0, "RemoteDesktop permission declined or cancelled"

session, stream_id, stream_w, stream_h, init_err = init_portal_session()
if not session:
    print(json.dumps({"ready": False, "error": init_err}), flush=True)
    sys.exit(1)

print(json.dumps({"ready": True, "session": session, "stream_id": stream_id, "stream_size": [stream_w, stream_h]}), flush=True)

# Command loop over stdin
BTN_MAP = {"left": 272, "right": 273, "middle": 274}
KEYSYM_MAP = {
    "return": 0xFF0D, "enter": 0xFF0D, "escape": 0xFF1B, "esc": 0xFF1B,
    "tab": 0xFF09, "backspace": 0xFF08, "space": 0x0020,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "home": 0xFF50, "end": 0xFF57, "delete": 0xFFFF, "pgup": 0xFF55, "pgdn": 0xFF56,
    "f1": 0xFFBE, "f2": 0xFFBF, "f3": 0xFFC0, "f4": 0xFFC1, "f5": 0xFFC2, "f6": 0xFFC3,
    "f7": 0xFFC4, "f8": 0xFFC5, "f9": 0xFFC6, "f10": 0xFFC7, "f11": 0xFFC8, "f12": 0xFFC9,
    "ctrl": 0xFFE3, "control": 0xFFE3, "alt": 0xFFE9, "shift": 0xFFE1, "super": 0xFFEB,
}

def rd_call(method, sig, vals):
    bus.call_sync(
        "org.freedesktop.portal.Desktop",
        "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.RemoteDesktop",
        method,
        GLib.Variant(sig, vals),
        None,
        Gio.DBusCallFlags.NONE,
        -1,
        None,
    )

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        cmd = json.loads(line)
        op = cmd.get("op")
        if op == "click":
            x, y = float(cmd["x"]), float(cmd["y"])
            src_w, src_h = float(cmd.get("screen_w") or 0), float(cmd.get("screen_h") or 0)
            btn = BTN_MAP.get(cmd.get("button", "left"), 272)
            count = 2 if cmd.get("button") == "double" else 1
            moved_abs = False
            if stream_id is not None:
                tx, ty = x, y
                if src_w > 0 and src_h > 0 and stream_w > 0 and stream_h > 0:
                    tx = x * (stream_w / src_w)
                    ty = y * (stream_h / src_h)
                try:
                    rd_call("NotifyPointerMotionAbsolute", "(oa{sv}udd)", (session, {}, int(stream_id), tx, ty))
                    moved_abs = True
                except Exception:
                    moved_abs = False
            if not moved_abs:
                # Relative-motion fallback when compositor does not provide a ScreenCast stream ID
                lx, ly = x, y
                if src_w > 0 and src_h > 0 and _MON_W > 0 and _MON_H > 0:
                    lx = x * (_MON_W / src_w)
                    ly = y * (_MON_H / src_h)
                rd_call("NotifyPointerMotion", "(oa{sv}dd)", (session, {}, -10000.0, -10000.0))
                time.sleep(0.02)
                rd_call("NotifyPointerMotion", "(oa{sv}dd)", (session, {}, lx, ly))
            time.sleep(0.03)
            for _ in range(count):
                rd_call("NotifyPointerButton", "(oa{sv}iu)", (session, {}, btn, 1))
                rd_call("NotifyPointerButton", "(oa{sv}iu)", (session, {}, btn, 0))
            print(json.dumps({"ok": True}), flush=True)
        elif op == "scroll":
            steps = int(cmd.get("steps", 3))
            dy = -abs(steps) * 15.0 if cmd.get("direction") == "up" else abs(steps) * 15.0
            try:
                rd_call("NotifyPointerAxis", "(oa{sv}dd)", (session, {}, 0.0, dy))
                rd_call("NotifyPointerAxisFinish", "(oa{sv})", (session, {}))
            except Exception:
                disc = -abs(steps) if cmd.get("direction") == "up" else abs(steps)
                rd_call("NotifyPointerAxisDiscrete", "(oa{sv}ui)", (session, {}, 0, disc))
            print(json.dumps({"ok": True}), flush=True)
        elif op == "type":
            delay_sec = max(0, min(int(cmd.get("delay_ms", 8)), 50)) / 1000.0
            for ch in cmd.get("text", ""):
                if ch == "\r":
                    continue
                ks = 0xFF0D if ch == "\n" else 0xFF09 if ch == "\t" else ord(ch)
                rd_call("NotifyKeyboardKeysym", "(oa{sv}iu)", (session, {}, ks, 1))
                rd_call("NotifyKeyboardKeysym", "(oa{sv}iu)", (session, {}, ks, 0))
                if delay_sec > 0:
                    time.sleep(delay_sec)
            print(json.dumps({"ok": True}), flush=True)
        elif op == "key":
            parts = [p.strip().lower() for p in cmd.get("keys", "").split("+") if p.strip()]
            syms = [KEYSYM_MAP.get(p, ord(p[0]) if len(p) == 1 else 0) for p in parts]
            syms = [s for s in syms if s]
            for s in syms:
                rd_call("NotifyKeyboardKeysym", "(oa{sv}iu)", (session, {}, s, 1))
            for s in reversed(syms):
                rd_call("NotifyKeyboardKeysym", "(oa{sv}iu)", (session, {}, s, 0))
            print(json.dumps({"ok": True}), flush=True)
        else:
            print(json.dumps({"ok": False, "error": f"Unknown op: {op}"}), flush=True)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), flush=True)
"""

_BLOCKED_SHORTCUTS = {
    "ctrl+alt+delete",
    "ctrl+alt+del",
    "ctrl+alt+backspace",
    "alt+sysrq",
    "super+l",
}


class LinuxInputController:
    """Controls mouse and keyboard via Wayland RemoteDesktop portal or X11 xdotool."""

    def __init__(self) -> None:
        self._portal_proc: subprocess.Popen[str] | None = None
        self._portal_ready: bool = False

    def is_wayland(self) -> bool:
        return os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"

    def ensure_wayland_portal(self) -> tuple[bool, str]:
        """Start/verify the GNOME Wayland RemoteDesktop portal session."""
        if self._portal_proc is not None and self._portal_proc.poll() is None and self._portal_ready:
            return True, "Wayland RemoteDesktop session active."

        sys_py = "/usr/bin/python3"
        if not Path(sys_py).exists():
            return False, "System /usr/bin/python3 missing."

        self.close()
        proc = subprocess.Popen(
            [sys_py, "-c", _PORTAL_INPUT_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        if not line:
            proc.terminate()
            return False, "Wayland RemoteDesktop portal closed without responding."
        info = json.loads(line)
        if not info.get("ready"):
            proc.terminate()
            return False, str(info.get("error") or "RemoteDesktop permission declined.")
        self._portal_proc = proc
        self._portal_ready = True
        return True, "Wayland RemoteDesktop session authorized."

    def close(self) -> None:
        self._portal_ready = False
        if self._portal_proc is not None and self._portal_proc.poll() is None:
            self._portal_proc.terminate()
        self._portal_proc = None

    def _send_portal_cmd(self, payload: dict[str, Any]) -> tuple[bool, str]:
        ok, msg = self.ensure_wayland_portal()
        if not ok or self._portal_proc is None or self._portal_proc.stdin is None or self._portal_proc.stdout is None:
            return False, msg
        try:
            self._portal_proc.stdin.write(json.dumps(payload) + "\n")
            self._portal_proc.stdin.flush()
            resp_line = self._portal_proc.stdout.readline().strip()
            if not resp_line:
                self.close()
                return False, "RemoteDesktop portal worker exited."
            data = json.loads(resp_line)
            return bool(data.get("ok")), str(data.get("error") or "")
        except Exception as exc:
            self.close()
            return False, str(exc)

    def _run_xdotool(self, args: list[str]) -> tuple[bool, str]:
        xdotool = shutil.which("xdotool")
        if not xdotool:
            return False, "xdotool is not installed."
        res = subprocess.run([xdotool, *args], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            return False, res.stderr.strip() or "xdotool command failed."
        return True, ""

    def click(
        self,
        x: int,
        y: int,
        button: str = "left",
        *,
        screen_w: int = 0,
        screen_h: int = 0,
    ) -> tuple[bool, str]:
        btn = button.strip().lower()
        if btn not in {"left", "right", "double", "middle"}:
            return False, f"Unsupported mouse button: {button}"
        if x < 0 or y < 0:
            return False, f"Invalid negative coordinates: ({x}, {y})"

        if self.is_wayland():
            payload: dict[str, Any] = {"op": "click", "x": x, "y": y, "button": btn}
            if screen_w > 0 and screen_h > 0:
                payload["screen_w"] = int(screen_w)
                payload["screen_h"] = int(screen_h)
            return self._send_portal_cmd(payload)

        ok, err = self._run_xdotool(["mousemove", "--sync", str(x), str(y)])
        if not ok:
            return False, err
        if btn == "double":
            return self._run_xdotool(["click", "--repeat", "2", "--delay", "60", "1"])
        btn_num = {"left": "1", "middle": "2", "right": "3"}[btn]
        return self._run_xdotool(["click", btn_num])

    def scroll(self, direction: str = "down", steps: int = 3) -> tuple[bool, str]:
        dir_l = direction.strip().lower()
        if dir_l not in {"up", "down"}:
            return False, "Scroll direction must be 'up' or 'down'."
        clamped = max(1, min(15, int(steps)))

        if self.is_wayland():
            return self._send_portal_cmd({"op": "scroll", "direction": dir_l, "steps": clamped})

        btn = "4" if dir_l == "up" else "5"
        return self._run_xdotool(["click", "--repeat", str(clamped), "--delay", "35", btn])

    def type_text(self, text: str, *, delay_ms: int = 8, chunk_size: int = 250) -> tuple[bool, str]:
        if not text:
            return False, "Text to type cannot be empty."
        clean = (
            text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u2018", "'")
            .replace("\u2019", "'")
            .replace("\u201c", '"')
            .replace("\u201d", '"')
            .replace("\u2013", "-")
            .replace("\u2014", "-")
            .replace("\u00a0", " ")
        )
        if len(clean) > 3000:
            return False, "Text length exceeds 3000-character safety limit."

        safe_delay = max(0, min(int(delay_ms), 50))
        if self.is_wayland():
            # Wayland XKB keysym typing cannot emit non-ASCII scripts (e.g. Tamil Unicode); paste cleanly via clipboard
            if any(ord(ch) > 127 for ch in clean):
                from paradox.tools.clipboard_tools import write_clipboard_sync

                cb = write_clipboard_sync(clean)
                if cb.get("ok"):
                    return self.press_key("ctrl+v")
            step = max(40, min(int(chunk_size), 300))
            for idx in range(0, len(clean), step):
                chunk = clean[idx : idx + step]
                ok, err = self._send_portal_cmd({"op": "type", "text": chunk, "delay_ms": safe_delay})
                if not ok:
                    return False, err
            return True, ""

        return self._run_xdotool(["type", "--delay", str(max(8, safe_delay)), "--", clean])

    def type_code_text(self, text: str, *, auto_indent_editor: bool = False, delay_ms: int = 10) -> tuple[bool, str]:
        """Type multi-line code cleanly, clearing editor auto-indent on newlines when enabled."""
        clean = (
            text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u2018", "'")
            .replace("\u2019", "'")
            .replace("\u201c", '"')
            .replace("\u201d", '"')
            .replace("\u2013", "-")
            .replace("\u2014", "-")
            .replace("\u00a0", " ")
        )
        if not auto_indent_editor or "\n" not in clean:
            return self.type_text(clean, delay_ms=delay_ms)

        lines = clean.split("\n")
        for idx, line in enumerate(lines):
            if idx > 0:
                ok, err = self.press_key("enter")
                if not ok:
                    return False, err
                time.sleep(0.03)
                # Clear leading spaces auto-inserted by smart code editors (Monaco/CodeMirror)
                self.press_key("shift+home")
                self.press_key("backspace")
            if line:
                ok, err = self.type_text(line, delay_ms=delay_ms)
                if not ok:
                    return False, err
        return True, ""

    def press_key(self, keys: str) -> tuple[bool, str]:
        norm = "+".join(p.strip().lower() for p in keys.split("+") if p.strip())
        if not norm:
            return False, "Key combination cannot be empty."
        if norm in _BLOCKED_SHORTCUTS:
            return False, f"Blocked dangerous shortcut: {keys}"

        if self.is_wayland():
            return self._send_portal_cmd({"op": "key", "keys": norm})

        # Map friendly names to xdotool keysyms
        x_map = {"enter": "Return", "esc": "Escape", "ctrl": "ctrl", "alt": "alt", "shift": "shift", "super": "Super_L"}
        parts = [x_map.get(p, p) for p in norm.split("+")]
        return self._run_xdotool(["key", "+".join(parts)])
