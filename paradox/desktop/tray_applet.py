#!/usr/bin/python3
"""PARADOX Arc-Core Holographic Glass Mini-Dock (GTK3 + Cairo + Live WebSocket)."""

from __future__ import annotations

import base64
import http.client
import io
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib  # noqa: E402

BASE_URL = os.environ.get("PARADOX_URL", "http://127.0.0.1:8765").rstrip("/")
API_TOKEN = os.environ.get("PARADOX_API_TOKEN", "").strip()
HOST = "127.0.0.1"
PORT = int(BASE_URL.rsplit(":", 1)[-1]) if ":" in BASE_URL.rsplit("/", 1)[-1] else 8765

CSS = b"""
window.paradox-dock {
  background-color: transparent;
}
box.paradox-pill-active {
  background-color: rgba(8, 18, 36, 0.92);
  border: 1.2px solid rgba(56, 216, 255, 0.68);
  border-radius: 24px;
  padding: 6px 10px;
}
.dock-title {
  color: #eef9ff;
  font-family: sans-serif;
  font-size: 12px;
  font-weight: 600;
}
.dock-sub {
  color: #7ee8ff;
  font-family: sans-serif;
  font-size: 10.5px;
}
.chat-bubble-user {
  background-color: rgba(0, 180, 230, 0.24);
  border: 1px solid rgba(0, 229, 255, 0.45);
  border-radius: 14px;
  padding: 6px 10px;
  color: #eef9ff;
}
.chat-bubble-assistant {
  background-color: rgba(16, 34, 60, 0.86);
  border: 1px solid rgba(120, 184, 216, 0.30);
  border-radius: 14px;
  padding: 6px 10px;
  color: #d8f4ff;
}
.dock-ticker {
  color: #d8f4ff;
  font-family: sans-serif;
  font-size: 12px;
}
button.hud-chip {
  background-image: none;
  background-color: rgba(255, 255, 255, 0.08);
  color: #bfefff;
  border: 1px solid rgba(120, 225, 255, 0.28);
  border-radius: 999px;
  padding: 4px 10px;
  font-family: sans-serif;
  font-size: 10.5px;
  font-weight: 600;
  min-height: 22px;
}
button.hud-chip:hover {
  background-color: rgba(0, 212, 255, 0.24);
  color: #ffffff;
  border-color: #7ee8ff;
}
button.hud-stop {
  background-color: rgba(255, 71, 87, 0.16);
  color: #ff8e9b;
  border-color: rgba(255, 107, 129, 0.45);
}
button.hud-stop:hover {
  background-color: rgba(255, 71, 87, 0.32);
}
entry.hud-input {
  background-image: none;
  background-color: rgba(255, 255, 255, 0.06);
  color: #eef9ff;
  border: 1px solid rgba(120, 225, 255, 0.30);
  border-radius: 999px;
  padding: 5px 12px;
  font-size: 12px;
  caret-color: #00e5ff;
}
"""


def _auth_headers(extra: dict | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    if API_TOKEN:
        headers["Authorization"] = f"Bearer {API_TOKEN}"
    return headers


def _http_json(path: str, method: str = "GET", body: dict | None = None, timeout: float = 4.0) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method == "POST" else None)
    headers = _auth_headers({"Content-Type": "application/json"} if body is not None else {})
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _surface_to_pixbuf(surface: cairo.ImageSurface) -> GdkPixbuf.Pixbuf:
    buf = io.BytesIO()
    surface.write_to_png(buf)
    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(buf.getvalue())
    loader.close()
    return loader.get_pixbuf()


_THEME_ACCENTS = {
    "dark": (0.0, 0.72, 1.0),
    "midnight": (0.55, 0.48, 1.0),
    "emerald": (0.18, 0.90, 0.62),
    "amber": (1.0, 0.72, 0.30),
    "crimson": (1.0, 0.23, 0.36),
    "cyberpunk": (1.0, 0.18, 0.58),
    "frost": (0.15, 0.52, 0.95),
    "slate": (0.22, 0.74, 0.97),
}


class ParadoxMiniDock:
    """Floating Arc-Core Holographic Glass Mini-Dock with live WebSocket link."""

    def __init__(self) -> None:
        self.online = False
        self.mode = "idle"
        self.ui_theme = "dark"
        self.cpu_pct = 0.0
        self.ram_pct = 0.0
        self.phase = 0.0
        self.expanded = False
        self.running = True
        self._last_bg_size = (0, 0, False)
        self._rec_proc: subprocess.Popen | None = None
        self._rec_path: str | None = None
        self._play_proc: subprocess.Popen | None = None
        self.ticker_text = "Tap orb to talk · Right-click for Circle & Scan"
        self._collapse_timer_id: int | None = None
        self._press_xy: tuple[float, float] | None = None

        self.win = Gtk.Window(title="PARADOX Floating Orb")
        self.win.get_style_context().add_class("paradox-dock")
        self.win.set_app_paintable(True)
        self.win.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_keep_above(True)
        self.win.stick()
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.connect("map-event", lambda *_: (self.win.set_keep_above(True), False)[1])

        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() if display else None
        geom = mon.get_geometry() if mon else None
        start_x = (geom.x + (geom.width - 70) // 2) if geom else 620
        start_y = (geom.y + 12) if geom else 14
        self.win.move(start_x, start_y)

        screen = self.win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None and screen.is_composited():
            self.win.set_visual(visual)

        self.win.connect("destroy", self._on_quit)
        self.win.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self.win.connect("button-press-event", self._on_pointer_press)
        self.win.connect("motion-notify-event", self._on_pointer_motion)
        self.win.connect("button-release-event", self._on_pointer_release)
        self.win.connect("key-press-event", self._on_key_press)

        self.outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.outer.set_margin_top(6)
        self.outer.set_margin_bottom(6)
        self.outer.set_margin_start(8)
        self.outer.set_margin_end(8)
        self.win.add(self.outer)
        outer = self.outer

        # --- MINIMAL FLOATING ORB + DYNAMIC ISLAND BAR ---
        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        outer.pack_start(top_row, False, False, 0)

        self.reactor_img = Gtk.Image()
        self.reactor_img.set_size_request(48, 48)
        self.reactor_img.set_from_pixbuf(self._render_reactor_pixbuf(46, 46))
        top_row.pack_start(self.reactor_img, False, False, 0)

        # Hidden in pure-orb idle mode; appears smoothly when active/expanded
        self.pill_body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.pill_body.set_valign(Gtk.Align.CENTER)
        top_row.pack_start(self.pill_body, True, True, 0)

        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        info_col.set_valign(Gtk.Align.CENTER)
        self.pill_body.pack_start(info_col, True, True, 0)

        self.lbl_state = Gtk.Label(label="PARADOX")
        self.lbl_state.set_xalign(0.0)
        self.lbl_state.get_style_context().add_class("dock-title")
        info_col.pack_start(self.lbl_state, False, False, 0)

        self.lbl_tel = Gtk.Label(label="Listening...")
        self.lbl_tel.set_xalign(0.0)
        self.lbl_tel.set_max_width_chars(32)
        self.lbl_tel.set_ellipsize(3)
        self.lbl_tel.get_style_context().add_class("dock-sub")
        info_col.pack_start(self.lbl_tel, False, False, 0)

        self.cpu_bar = Gtk.ProgressBar()
        self.btn_mic = self._make_btn("●", self._on_mic_click)
        self.btn_chat = self._make_btn("💬", lambda _b: self._on_toggle_expand(None))
        self.btn_chat.set_tooltip_text("Open Chat Box")
        self.pill_body.pack_start(self.btn_chat, False, False, 0)

        self._voice_rate = 1.1
        self._voice_muted = False
        self.btn_speed = self._make_btn("1.1x", lambda _b: self._cycle_voice_speed())
        self.btn_speed.set_tooltip_text("Cycle Voice Speed")
        self.pill_body.pack_start(self.btn_speed, False, False, 0)

        self.btn_mute = self._make_btn("🔊", lambda _b: self._toggle_voice_mute())
        self.btn_mute.set_tooltip_text("Mute / Unmute Voice Reply")
        self.pill_body.pack_start(self.btn_mute, False, False, 0)

        self.btn_tools = self._make_btn("⋯", lambda _b: self._toggle_tools_bar())
        self.btn_tools.set_tooltip_text("Tools (Circle, Scan, HUD, Quit)")
        self.pill_body.pack_start(self.btn_tools, False, False, 0)

        self.btn_stop = self._make_btn("■", self._on_stop_click, extra_class="hud-stop")
        self.btn_stop.set_tooltip_text("Stop")
        self.pill_body.pack_start(self.btn_stop, False, False, 0)

        self.btn_expand = self._make_btn("✕", lambda _b: self._collapse_to_orb())
        self.btn_expand.set_tooltip_text("Minimize to Orb")
        self.pill_body.pack_start(self.btn_expand, False, False, 0)

        self.btn_quit = self._make_btn("⏻", lambda _b: self._on_quit(), extra_class="hud-stop")
        self.btn_quit.set_tooltip_text("Close Mini-Dock")
        self.pill_body.pack_start(self.btn_quit, False, False, 0)

        # --- 5-TOOL ACTION BAR (Circle, Scan, Chat, HUD, Quit) ---
        self.tools_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.tools_bar.pack_start(self._make_btn("◎ Circle", lambda _b: self._run_async(lambda: _http_json("/api/vision/circle-overlay", "POST"))), True, True, 0)
        self.tools_bar.pack_start(self._make_btn("◈ Scan", lambda _b: self._run_quick_prompt("Scan my screen and explain what is visible concisely.")), True, True, 0)
        self.tools_bar.pack_start(self._make_btn("💬 Chat", lambda _b: self._on_toggle_expand(None)), True, True, 0)
        self.tools_bar.pack_start(self._make_btn("⊞ HUD", self._on_open_hud), True, True, 0)
        self.tools_bar.pack_start(self._make_btn("⏻ Quit", lambda _b: self._on_quit(), extra_class="hud-stop"), True, True, 0)
        outer.pack_start(self.tools_bar, False, False, 0)

        # --- INLINE CONFIRMATION BAR ---
        self.confirm_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        outer.pack_start(self.confirm_box, False, False, 0)
        self.lbl_confirm = Gtk.Label(label="")
        self.lbl_confirm.set_xalign(0.0)
        self.lbl_confirm.set_line_wrap(True)
        self.lbl_confirm.set_max_width_chars(38)
        self.lbl_confirm.get_style_context().add_class("dock-ticker")
        self.confirm_box.pack_start(self.lbl_confirm, True, True, 0)
        self.confirm_box.pack_start(
            self._make_btn("APPROVE", lambda _b: self._on_confirm_decision(True)),
            False, False, 0,
        )
        self.confirm_box.pack_start(
            self._make_btn("CANCEL", lambda _b: self._on_confirm_decision(False), extra_class="hud-stop"),
            False, False, 0,
        )

        # --- SLEEK TYPE-COMMAND DRAWER (ON DEMAND) ---
        self.drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.pack_start(self.drawer, False, False, 0)

        self.lbl_ticker = Gtk.Label(label=self.ticker_text)
        self.lbl_ticker.set_xalign(0.0)
        self.lbl_ticker.set_line_wrap(True)
        self.lbl_ticker.set_max_width_chars(46)
        self.lbl_ticker.get_style_context().add_class("dock-ticker")
        self.drawer.pack_start(self.lbl_ticker, False, False, 2)

        self.chat_scroll = Gtk.ScrolledWindow()
        self.chat_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.chat_scroll.set_size_request(330, 190)
        self.chat_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.chat_scroll.add(self.chat_box)
        self.drawer.pack_start(self.chat_scroll, True, True, 2)
        self._chat_history_loaded = False
        self._active_assistant_lbl: Gtk.Label | None = None

        cmd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.drawer.pack_start(cmd_row, False, False, 0)

        self.entry = Gtk.Entry()
        self.entry.set_placeholder_text("Ask PARADOX anything...")
        self.entry.get_style_context().add_class("hud-input")
        self.entry.connect("activate", self._on_send_entry)
        cmd_row.pack_start(self.entry, True, True, 0)
        cmd_row.pack_start(self._make_btn("Send", self._on_send_entry), False, False, 0)

        self.pill_body.set_no_show_all(True)
        self.tools_bar.set_no_show_all(True)
        self.confirm_box.set_no_show_all(True)
        self.drawer.set_no_show_all(True)
        self.win.show_all()
        self.pill_body.hide()
        self.tools_bar.hide()
        self.confirm_box.hide()
        self.drawer.hide()
        self.win.resize(1, 1)

        self._ws_thread = threading.Thread(target=self._ws_loop, daemon=True)
        self._ws_thread.start()
        GLib.timeout_add(100, self._on_anim_tick)
        GLib.timeout_add(5000, self._on_health_poll)
        self._on_health_poll()

    @staticmethod
    def _make_btn(label: str, cb, extra_class: str = "") -> Gtk.Button:
        b = Gtk.Button(label=label)
        ctx = b.get_style_context()
        ctx.add_class("hud-chip")
        if extra_class:
            ctx.add_class(extra_class)
        b.connect("clicked", cb)
        return b

    def _on_key_press(self, _w, ev) -> bool:
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and ev.keyval in (Gdk.KEY_t, Gdk.KEY_T):
            self.win.hide()
            return True
        return False

    def _on_pointer_press(self, _w, ev) -> bool:
        if ev.button == 3:
            self._expand_pill(show_drawer=False)
            self._toggle_tools_bar(force=True)
            self._show_quick_menu(ev)
            return True
        if ev.button == 1:
            self._press_xy = (ev.x_root, ev.y_root)
            self._press_time = ev.time
            self._dragging = False
        return False

    def _on_pointer_motion(self, _w, ev) -> bool:
        if getattr(self, "_press_xy", None) is not None and (ev.state & Gdk.ModifierType.BUTTON1_MASK):
            dx = abs(ev.x_root - self._press_xy[0])
            dy = abs(ev.y_root - self._press_xy[1])
            if dx >= 6 or dy >= 6:
                self._dragging = True
                self._press_xy = None
                self.win.begin_move_drag(1, int(ev.x_root), int(ev.y_root), ev.time)
                return True
        return False

    def _on_pointer_release(self, _w, ev) -> bool:
        if ev.button != 1:
            return False
        if getattr(self, "_dragging", False):
            self._dragging = False
            self._press_xy = None
            return True
        if self._press_xy is not None:
            dx = abs(ev.x_root - self._press_xy[0])
            dy = abs(ev.y_root - self._press_xy[1])
            self._press_xy = None
            if dx < 6 and dy < 6:
                if self._play_proc is not None and self._play_proc.poll() is None:
                    self._on_stop_click(None)
                else:
                    self._on_mic_click(None)
                return True
        return False

    def _sync_pill_style(self) -> None:
        ctx = self.outer.get_style_context()
        active = (
            self.pill_body.get_visible()
            or self.tools_bar.get_visible()
            or self.drawer.get_visible()
            or self.confirm_box.get_visible()
        )
        if active:
            ctx.add_class("paradox-pill-active")
        else:
            ctx.remove_class("paradox-pill-active")

    def _cycle_voice_speed(self) -> None:
        rates = [0.9, 1.1, 1.25, 1.45]
        nxt = rates[(rates.index(self._voice_rate) + 1) % len(rates)] if self._voice_rate in rates else 1.1
        self._voice_rate = nxt
        self.btn_speed.set_label(f"{nxt:.2g}x")
        self._run_async(lambda: _http_json("/api/voice/quick", "POST", {"speech_rate": nxt}))

    def _toggle_voice_mute(self) -> None:
        self._voice_muted = not self._voice_muted
        self.btn_mute.set_label("🔇" if self._voice_muted else "🔊")
        self._run_async(lambda: _http_json("/api/voice/quick", "POST", {"enabled": not self._voice_muted}))

    def _toggle_tools_bar(self, force: bool | None = None) -> None:
        show = (not self.tools_bar.get_visible()) if force is None else force
        if show:
            self.tools_bar.set_no_show_all(False)
            self.tools_bar.show_all()
        else:
            self.tools_bar.hide()
        self._sync_pill_style()
        self.win.resize(1, 1)
        self.win.queue_draw()

    def _show_quick_menu(self, ev) -> None:
        menu = Gtk.Menu()
        items = [
            ("Talk / Stop", lambda _m: self._on_mic_click(None)),
            ("Circle to Search", lambda _m: self._run_async(lambda: _http_json("/api/vision/circle-overlay", "POST"))),
            ("Scan Screen", lambda _m: self._run_quick_prompt("Scan my screen and explain what is visible concisely.")),
            ("Open Chat Box", lambda _m: self._on_toggle_expand(None)),
            ("Open Web HUD", lambda _m: self._on_open_hud(None)),
            ("Quit", lambda _m: self._on_quit()),
        ]
        for label, handler in items:
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", handler)
            menu.append(mi)
        menu.show_all()
        menu.popup_at_pointer(ev)

    def _expand_pill(self, show_drawer: bool = False) -> None:
        if self._collapse_timer_id is not None:
            GLib.source_remove(self._collapse_timer_id)
            self._collapse_timer_id = None
        self.pill_body.set_no_show_all(False)
        self.pill_body.show_all()
        if show_drawer:
            self.expanded = True
            self._load_chat_history()
            self.drawer.set_no_show_all(False)
            self.drawer.show_all()
            self.entry.grab_focus()
        self._sync_pill_style()
        self.win.resize(1, 1)
        self.win.queue_draw()

    def _collapse_to_orb(self) -> None:
        if self._collapse_timer_id is not None:
            GLib.source_remove(self._collapse_timer_id)
            self._collapse_timer_id = None
        self.expanded = False
        self.drawer.hide()
        self.tools_bar.hide()
        if not self.confirm_box.get_visible():
            self.pill_body.hide()
        self._sync_pill_style()
        self.win.resize(1, 1)
        self.win.queue_draw()

    def _schedule_auto_collapse(self, delay_ms: int = 3600) -> None:
        if self.expanded:
            return
        if self._collapse_timer_id is not None:
            GLib.source_remove(self._collapse_timer_id)
        def _cb() -> bool:
            self._collapse_timer_id = None
            if not self.expanded and self._rec_proc is None and self._play_proc is None:
                self._collapse_to_orb()
            return False
        self._collapse_timer_id = GLib.timeout_add(delay_ms, _cb)

    def _on_quit(self, *_args) -> None:
        self.running = False
        Gtk.main_quit()

    def _on_toggle_expand(self, _btn) -> None:
        self.expanded = not self.expanded
        if self.expanded:
            self._expand_pill(show_drawer=True)
        else:
            self._collapse_to_orb()

    def _on_confirm_decision(self, approved: bool) -> None:
        self.confirm_box.hide()
        self.win.resize(1, 1)
        self._run_async(lambda: _http_json("/api/tasks/confirm", "POST", {"approved": approved}, timeout=30.0))

    def _stop_local_audio(self) -> None:
        if self._play_proc is not None and self._play_proc.poll() is None:
            try:
                self._play_proc.terminate()
            except Exception:
                pass
        self._play_proc = None

    def _play_mp3_bytes(self, mp3_bytes: bytes) -> None:
        player = shutil.which("gst-play-1.0") or shutil.which("ffplay") or shutil.which("mpg123")
        if not player or not mp3_bytes:
            return
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp.write(mp3_bytes)
            path = tmp.name
        try:
            cmd = [player, "--no-interactive", path] if "gst-play" in player else ([player, "-nodisp", "-autoexit", path] if "ffplay" in player else [player, "-q", path])
            self._play_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._play_proc.wait(timeout=30)
        except Exception:
            pass
        finally:
            self._play_proc = None
            try:
                os.unlink(path)
            except Exception:
                pass

    def _on_mic_click(self, _btn) -> None:
        if self._rec_proc is not None and self._rec_proc.poll() is None:
            try:
                self._rec_proc.terminate()
            except Exception:
                pass
            return
        rec_bin = shutil.which("pw-record") or shutil.which("arecord")
        if not rec_bin:
            self._run_async(lambda: _http_json("/api/hotkey/trigger", "POST"))
            return
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            wav_path = tmp.name
        cmd = [rec_bin, "--rate", "16000", "--channels", "1", wav_path] if "pw-record" in rec_bin else [rec_bin, "-f", "S16_LE", "-r", "16000", "-c", "1", wav_path]
        self._rec_path = wav_path
        self._rec_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.mode = "listening"
        self._expand_pill(show_drawer=False)
        self.lbl_tel.set_text("Listening... tap orb to send")
        self._set_ticker("Listening... tap orb to send")

        def _wait_and_transcribe() -> None:
            assert self._rec_proc is not None
            try:
                self._rec_proc.wait(timeout=18)
            except Exception:
                try:
                    self._rec_proc.terminate()
                except Exception:
                    pass
            self._rec_proc = None
            GLib.idle_add(self.btn_mic.set_label, "MIC")
            try:
                audio_bytes = open(wav_path, "rb").read()
            except Exception:
                audio_bytes = b""
            finally:
                try:
                    os.unlink(wav_path)
                except Exception:
                    pass
            if len(audio_bytes) < 512:
                GLib.idle_add(self._set_ticker, "No audio captured.")
                return
            try:
                boundary = f"paradoxdock{int(time.time()*1000)}"
                body = (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="audio"; filename="dock.wav"\r\n'
                    f"Content-Type: audio/wav\r\n\r\n"
                ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
                hdrs = _auth_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"})
                req = urllib.request.Request(f"{BASE_URL}/api/voice/stt", data=body, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=25.0) as r:
                    stt_res = json.loads(r.read().decode("utf-8"))
                txt = (stt_res.get("text") or "").strip()
                if txt:
                    GLib.idle_add(self._run_quick_prompt, txt)
                else:
                    GLib.idle_add(self._set_ticker, "Could not recognize speech.")
            except Exception as exc:
                GLib.idle_add(self._set_ticker, f"STT error: {str(exc)[:80]}")

        threading.Thread(target=_wait_and_transcribe, daemon=True).start()

    def _on_stop_click(self, _btn) -> None:
        self._stop_local_audio()
        self._run_async(lambda: _http_json("/api/voice/stop", "POST"))

    def _on_open_hud(self, _btn) -> None:
        tok_q = f"&token={API_TOKEN}" if API_TOKEN else ""
        subprocess.Popen(["xdg-open", f"{BASE_URL}/?v=19{tok_q}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _append_chat_bubble(self, role: str, text: str) -> Gtk.Label:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        lbl = Gtk.Label(label=text)
        lbl.set_line_wrap(True)
        lbl.set_max_width_chars(36)
        lbl.set_selectable(True)
        lbl.set_xalign(0.0)
        lbl.set_margin_start(8)
        lbl.set_margin_end(8)
        lbl.set_margin_top(4)
        lbl.set_margin_bottom(4)
        lbl.get_style_context().add_class("chat-bubble-user" if role == "user" else "chat-bubble-assistant")
        if role == "user":
            row.pack_end(lbl, False, False, 0)
        else:
            row.pack_start(lbl, False, False, 0)
        self.chat_box.pack_start(row, False, False, 0)
        row.show_all()
        self._scroll_chat_bottom()
        return lbl

    def _scroll_chat_bottom(self) -> None:
        def _do() -> bool:
            adj = self.chat_scroll.get_vadjustment()
            if adj is not None:
                adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
            return False
        GLib.idle_add(_do)

    def _load_chat_history(self) -> None:
        if self._chat_history_loaded:
            return
        self._chat_history_loaded = True
        def _w() -> None:
            try:
                res = _http_json("/api/history?limit=15", "GET", timeout=3.0)
                msgs = [m for m in (res.get("messages") or []) if (m.get("content") or "").strip()]
                def _apply() -> bool:
                    for m in msgs[-15:]:
                        self._append_chat_bubble(str(m.get("role") or "assistant"), str(m.get("content") or ""))
                    return False
                GLib.idle_add(_apply)
            except Exception:
                pass
        threading.Thread(target=_w, daemon=True).start()

    def _on_send_entry(self, *_args) -> None:
        txt = self.entry.get_text().strip()
        if not txt:
            return
        self.entry.set_text("")
        self._run_quick_prompt(txt)

    def _run_quick_prompt(self, prompt: str) -> None:
        self._expand_pill(show_drawer=True)
        self._load_chat_history()
        self._append_chat_bubble("user", prompt)
        self._active_assistant_lbl = self._append_chat_bubble("assistant", "...")
        self._stop_local_audio()
        self.lbl_tel.set_text(f"{prompt[:42]}...")
        self._set_ticker(f"Processing: {prompt[:70]}...")

        def _worker() -> None:
            conn = None
            try:
                conn = http.client.HTTPConnection(HOST, PORT, timeout=60.0)
                conn.request(
                    "POST",
                    "/api/chat/stream",
                    body=json.dumps({"message": prompt, "source": "text"}).encode("utf-8"),
                    headers=_auth_headers({"Content-Type": "application/json"}),
                )
                resp = conn.getresponse()
                buf = ""
                last_ui_t = 0.0
                audio_chunks: list[bytes] = []
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    txt_line = line.decode("utf-8", errors="replace").strip()
                    if not txt_line:
                        continue
                    evt = json.loads(txt_line)
                    etype = evt.get("type")
                    if etype == "delta":
                        buf += str(evt.get("delta") or "")
                        now_t = time.monotonic()
                        if now_t - last_ui_t >= 0.06:
                            last_ui_t = now_t
                            snap = buf
                            GLib.idle_add(self.lbl_tel.set_text, snap[-64:].replace("\n", " "))
                            GLib.idle_add(self._set_ticker, snap[-180:])
                            if self._active_assistant_lbl is not None:
                                GLib.idle_add(self._active_assistant_lbl.set_text, snap)
                                GLib.idle_add(self._scroll_chat_bottom)
                    elif etype == "tts_chunk":
                        if evt.get("text") and not buf:
                            GLib.idle_add(self.lbl_tel.set_text, str(evt["text"])[:64].replace("\n", " "))
                            GLib.idle_add(self._set_ticker, str(evt["text"])[:180])
                        b64 = evt.get("audio_base64")
                        if b64:
                            audio_chunks.append(base64.b64decode(b64))
                    elif etype == "done":
                        final = ((evt.get("assistant_message") or {}).get("content") or buf or "Completed.")
                        GLib.idle_add(self.lbl_tel.set_text, final[:64].replace("\n", " "))
                        GLib.idle_add(self._set_ticker, final[:180])
                        if self._active_assistant_lbl is not None:
                            GLib.idle_add(self._active_assistant_lbl.set_text, final)
                            GLib.idle_add(self._scroll_chat_bottom)
                    elif etype == "error":
                        err = str(evt.get('detail') or '')[:100]
                        GLib.idle_add(self._set_ticker, f"Error: {err}")
                        if self._active_assistant_lbl is not None:
                            GLib.idle_add(self._active_assistant_lbl.set_text, f"Error: {err}")
                for chunk in audio_chunks:
                    self._play_mp3_bytes(chunk)
            except Exception as exc:
                GLib.idle_add(self._set_ticker, f"Error: {str(exc)[:100]}")
            finally:
                GLib.idle_add(self._schedule_auto_collapse, 4000)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def _run_async(fn) -> None:
        def _w() -> None:
            try:
                fn()
            except Exception:
                pass

        threading.Thread(target=_w, daemon=True).start()

    def _set_ticker(self, text: str) -> bool:
        self.ticker_text = text.replace("\n", " ").strip()
        self.lbl_ticker.set_text(self.ticker_text)
        return False

    def _apply_state_ui(self) -> None:
        tag = self.mode.upper() if self.online else "OFFLINE"
        dot = "●" if self.online else "○"
        self.lbl_state.set_text(f"{dot} P.A.R.A.D.O.X · {tag}")
        self.lbl_tel.set_text(f"CPU {int(round(self.cpu_pct))}% · RAM {int(round(self.ram_pct))}%")
        self.cpu_bar.set_fraction(max(0.0, min(1.0, self.cpu_pct / 100.0)))
        mic_ctx = self.btn_mic.get_style_context()
        if self.mode == "listening":
            mic_ctx.add_class("active")
        else:
            mic_ctx.remove_class("active")

    def _on_health_poll(self) -> bool:
        if not self.running:
            return False

        def _poll() -> None:
            try:
                h = _http_json("/api/health", timeout=2.0)
                t = _http_json("/api/telemetry", timeout=2.0)
                def _upd() -> bool:
                    self.online = h.get("status") == "online"
                    self.mode = str(h.get("state") or "idle")
                    self.cpu_pct = float(t.get("cpu_percent") or 0.0)
                    self.ram_pct = float(t.get("ram_percent") or 0.0)
                    self._apply_state_ui()
                    return False
                GLib.idle_add(_upd)
            except Exception:
                def _off() -> bool:
                    self.online = False
                    self._apply_state_ui()
                    return False
                GLib.idle_add(_off)

        threading.Thread(target=_poll, daemon=True).start()
        return True

    def _on_anim_tick(self) -> bool:
        if not self.running:
            return False
        speed = {"idle": 0.08, "listening": 0.16, "thinking": 0.30, "speaking": 0.22}.get(self.mode, 0.08)
        self.phase += speed
        self.reactor_img.set_from_pixbuf(self._render_reactor_pixbuf(46, 46))
        return True

    def _render_reactor_pixbuf(self, w: int, h: int) -> GdkPixbuf.Pixbuf:
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surface)
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        cx, cy = w / 2.0, h / 2.0
        active = self.mode in {"listening", "speaking", "thinking"}
        pulse = 0.5 + 0.5 * math.sin(self.phase * 1.5)
        r = (w * 0.37) if active else (w * 0.35 + pulse * 0.9)

        halo = cairo.RadialGradient(cx, cy, r * 0.2, cx, cy, r * 1.32)
        if self.mode == "thinking":
            halo.add_color_stop_rgba(0.0, 0.50, 0.55, 1.0, 0.55)
            halo.add_color_stop_rgba(0.6, 0.0, 0.83, 1.0, 0.18)
        elif self.mode == "listening":
            halo.add_color_stop_rgba(0.0, 0.0, 0.94, 1.0, 0.62)
            halo.add_color_stop_rgba(0.6, 0.24, 0.60, 1.0, 0.24)
        else:
            halo.add_color_stop_rgba(0.0, 0.0, 0.86, 1.0, 0.52 if active else 0.32)
            halo.add_color_stop_rgba(0.6, 0.38, 0.45, 1.0, 0.14)
        halo.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.0)
        cr.set_source(halo)
        cr.arc(cx, cy, r * 1.32, 0, math.pi * 2)
        cr.fill()

        sph = cairo.RadialGradient(cx - r * 0.3, cy - r * 0.3, r * 0.08, cx, cy, r)
        if self.mode == "thinking":
            sph.add_color_stop_rgba(0.0, 0.84, 0.90, 1.0, 0.98)
            sph.add_color_stop_rgba(0.55, 0.38, 0.50, 1.0, 0.92)
            sph.add_color_stop_rgba(1.0, 0.07, 0.14, 0.43, 0.96)
        else:
            r_c, g_c, b_c = _THEME_ACCENTS.get(self.ui_theme, (0.0, 0.72, 1.0))
            sph.add_color_stop_rgba(0.0, 0.76, 0.98, 1.0, 0.98)
            if self.online:
                sph.add_color_stop_rgba(0.55, r_c, g_c, b_c, 0.92)
            else:
                sph.add_color_stop_rgba(0.55, 0.35, 0.50, 0.68, 0.72)
            sph.add_color_stop_rgba(1.0, 0.03, 0.16, 0.46, 0.96)
        cr.set_source(sph)
        cr.arc(cx, cy, r, 0, math.pi * 2)
        cr.fill()

        cr.save()
        cr.arc(cx, cy, r * 0.86, 0, math.pi * 2)
        cr.clip()
        amp = r * (0.24 if active else 0.08)
        for layer in range(2):
            cr.set_source_rgba(0.90, 0.99, 1.0, 0.82 if layer == 0 else 0.45)
            cr.set_line_width(1.7 if layer == 0 else 1.1)
            for px in range(int(cx - r), int(cx + r) + 1, 2):
                nx = (px - cx) / max(1.0, r)
                py = cy + math.sin(nx * 3.4 + self.phase * 2.1 + layer * 1.6) * amp * (1.0 - abs(nx) * 0.35)
                if px == int(cx - r):
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()
        cr.restore()

        cr.set_source_rgba(1.0, 1.0, 1.0, 0.55)
        cr.arc(cx - r * 0.32, cy - r * 0.32, r * 0.17, 0, math.pi * 2)
        cr.fill()
        return _surface_to_pixbuf(surface)

    def _render_reactor_pixbuf(self, w: int, h: int) -> GdkPixbuf.Pixbuf:
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surface)
        cx, cy = w / 2.0, h / 2.0
        base_r = min(w, h) * 0.40
        active = self.mode in {"listening", "speaking", "thinking"}
        pulse = 0.5 + 0.5 * math.sin(self.phase * 1.6)
        r_orb = base_r * (0.86 + (0.12 * pulse if active else 0.04 * pulse))

        # Soft outer Gemini-style liquid aura
        halo = cairo.RadialGradient(cx, cy, r_orb * 0.2, cx, cy, base_r * 1.22)
        halo.add_color_stop_rgba(0.0, 0.20, 0.90, 1.0, 0.48 if active else 0.28)
        halo.add_color_stop_rgba(0.6, 0.30, 0.52, 1.0, 0.22 if active else 0.12)
        halo.add_color_stop_rgba(1.0, 0.0, 0.80, 1.0, 0.0)
        cr.set_source(halo)
        cr.arc(cx, cy, base_r * 1.22, 0, 2 * math.pi)
        cr.fill()

        # Flowing liquid sphere body
        sphere = cairo.RadialGradient(cx - r_orb * 0.3, cy - r_orb * 0.3, r_orb * 0.1, cx, cy, r_orb)
        if self.mode == "listening":
            sphere.add_color_stop_rgba(0.0, 0.72, 0.98, 1.0, 0.98)
            sphere.add_color_stop_rgba(0.6, 0.0, 0.82, 1.0, 0.92)
            sphere.add_color_stop_rgba(1.0, 0.05, 0.32, 0.82, 0.95)
        elif self.mode == "thinking":
            sphere.add_color_stop_rgba(0.0, 0.78, 0.88, 1.0, 0.98)
            sphere.add_color_stop_rgba(0.6, 0.35, 0.55, 1.0, 0.92)
            sphere.add_color_stop_rgba(1.0, 0.08, 0.22, 0.70, 0.95)
        else:
            sphere.add_color_stop_rgba(0.0, 0.65, 0.97, 1.0, 0.95 if self.online else 0.45)
            sphere.add_color_stop_rgba(0.65, 0.0, 0.68, 1.0, 0.88 if self.online else 0.38)
            sphere.add_color_stop_rgba(1.0, 0.02, 0.20, 0.58, 0.94 if self.online else 0.45)
        cr.set_source(sphere)
        cr.arc(cx, cy, r_orb, 0, 2 * math.pi)
        cr.fill()

        # Smooth continuous inner wave flow inside the orb
        cr.save()
        cr.arc(cx, cy, r_orb * 0.86, 0, 2 * math.pi)
        cr.clip()
        cr.set_line_width(1.6)
        amp = 4.2 if active else 1.5
        for layer, alpha in ((0.0, 0.75), (1.8, 0.45)):
            cr.set_source_rgba(0.88, 0.99, 1.0, alpha)
            for px in range(int(cx - r_orb), int(cx + r_orb) + 2, 2):
                nx = (px - cx) / max(1.0, r_orb)
                py = cy + math.sin(nx * 3.5 + self.phase * 2.2 + layer) * amp * (1.0 - abs(nx) * 0.4)
                if px == int(cx - r_orb):
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()
        cr.restore()

        # Crisp liquid-glass top specular dot
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.52)
        cr.arc(cx - r_orb * 0.32, cy - r_orb * 0.32, r_orb * 0.18, 0, 2 * math.pi)
        cr.fill()
        return _surface_to_pixbuf(surface)

    def _ws_loop(self) -> None:
        """Zero-dependency RFC6455 WebSocket listener for instant HUD sync."""
        while self.running:
            sock = None
            try:
                sock = socket.create_connection((HOST, PORT), timeout=10.0)
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                auth_line = f"Authorization: Bearer {API_TOKEN}\r\n" if API_TOKEN else ""
                req = (
                    f"GET /ws HTTP/1.1\r\n"
                    f"Host: {HOST}:{PORT}\r\n"
                    f"{auth_line}"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionError("WS handshake closed")
                    buf += chunk
                sock.settimeout(None)
                extra = buf.split(b"\r\n\r\n", 1)[1]

                def _recv_exact(n: int, _sock=sock) -> bytes:
                    nonlocal extra
                    while len(extra) < n:
                        c = _sock.recv(4096)
                        if not c:
                            raise ConnectionError("WS closed")
                        extra += c
                    out, extra = extra[:n], extra[n:]
                    return out

                while self.running:
                    hdr = _recv_exact(2)
                    opcode = hdr[0] & 0x0F
                    masked = (hdr[1] & 0x80) != 0
                    length = hdr[1] & 0x7F
                    if length == 126:
                        length = struct.unpack("!H", _recv_exact(2))[0]
                    elif length == 127:
                        length = struct.unpack("!Q", _recv_exact(8))[0]
                    mask_key = _recv_exact(4) if masked else b""
                    payload = bytearray(_recv_exact(length))
                    if masked:
                        for i in range(length):
                            payload[i] ^= mask_key[i % 4]
                    if opcode == 0x8:
                        break
                    if opcode == 0x9:
                        # Pong frame (client-masked)
                        pmask = os.urandom(4)
                        pbody = bytearray(payload)
                        for i in range(len(pbody)):
                            pbody[i] ^= pmask[i % 4]
                        sock.sendall(bytes([0x8A, 0x80 | len(pbody)]) + pmask + bytes(pbody))
                        continue
                    if opcode == 0x1:
                        msg = json.loads(payload.decode("utf-8"))
                        GLib.idle_add(self._handle_ws_event, msg)
            except Exception:
                time.sleep(2.5)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def _handle_ws_event(self, msg: dict) -> bool:
        ev = msg.get("event")
        data = msg.get("data") or {}
        self.online = True
        if ev == "state":
            self.mode = str(data.get("state") or "idle")
        elif ev == "telemetry":
            self.cpu_pct = float(data.get("cpu_percent") or 0.0)
            self.ram_pct = float(data.get("ram_percent") or 0.0)
        elif ev == "reminder_due":
            self._set_ticker(f"REMINDER: {data.get('title', 'Due now')}")
        elif ev == "routine_alert":
            self._set_ticker(f"ROUTINE: {data.get('name', '')} running")
        elif ev == "system_alert":
            self._set_ticker(f"{data.get('title', 'ALERT')}: {data.get('message', '')}")
        elif ev == "settings_updated":
            th = str(data.get("ui_theme") or "").strip().lower()
            if th in _THEME_ACCENTS:
                self.ui_theme = th
        elif ev == "dock_visibility":
            vis = bool(data.get("visible", True))
            if vis:
                self.win.show()
                self.win.set_keep_above(True)
                self.win.stick()
                self.win.present()
            else:
                self.win.hide()
        elif ev == "task_update":
            goal = data.get("goal") or "Active Task"
            st = str(data.get("status") or "")
            if st == "awaiting_confirmation":
                cp = str(data.get("confirmation_prompt") or f"Approve {goal}?")
                self.lbl_confirm.set_text(cp[:120])
                self.confirm_box.show_all()
                self.win.resize(1, 1)
                self._set_ticker(f"CONFIRM: {cp[:140]}")
            else:
                self.confirm_box.hide()
                self.win.resize(1, 1)
                self._set_ticker(f"TASK [{st.upper()}]: {goal}")
        self._apply_state_ui()
        return False


def main() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    ParadoxMiniDock()
    Gtk.main()


if __name__ == "__main__":
    main()
