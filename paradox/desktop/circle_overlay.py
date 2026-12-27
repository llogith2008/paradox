#!/usr/bin/python3
"""Fullscreen Wayland-compatible Circle-to-Search GTK3/Cairo lasso overlay for PARADOX."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlparse

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk  # noqa: E402

BASE_URL = os.environ.get("PARADOX_URL", "http://127.0.0.1:8765").rstrip("/")
API_TOKEN = os.environ.get("PARADOX_API_TOKEN", "").strip()

CSS = b"""
window.circle-overlay {
  background-color: #020812;
}
.circle-pill {
  background-color: rgba(4, 18, 36, 0.88);
  border: 1px solid rgba(0, 212, 255, 0.55);
  border-radius: 999px;
  padding: 7px 16px;
  color: #e4f6ff;
  font-family: "JetBrains Mono", monospace;
  font-size: 12px;
  font-weight: 600;
}
.circle-bar {
  background-color: rgba(4, 18, 36, 0.94);
  border: 1px solid rgba(0, 212, 255, 0.65);
  border-radius: 14px;
  padding: 8px 10px;
}
button.circle-btn {
  background-image: none;
  background-color: rgba(0, 212, 255, 0.14);
  border: 1px solid rgba(0, 212, 255, 0.50);
  border-radius: 8px;
  color: #d6f4ff;
  font-family: "JetBrains Mono", monospace;
  font-size: 11px;
  font-weight: 700;
  padding: 6px 11px;
}
button.circle-btn:hover {
  background-color: rgba(0, 212, 255, 0.34);
  color: #ffffff;
}
button.circle-cancel {
  border-color: rgba(255, 71, 87, 0.6);
  color: #ff9aa5;
}
.circle-result {
  background-color: rgba(4, 16, 32, 0.95);
  border: 1px solid rgba(0, 212, 255, 0.55);
  border-radius: 14px;
  padding: 12px 14px;
  color: #e6f6ff;
  font-size: 13px;
}
"""


def _capture_portal_screenshot() -> str:
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    loop = GLib.MainLoop()
    box = {"code": -1, "uri": ""}

    def on_resp(_conn, _sender, _path, _iface, _signal, params):
        code, results = params.unpack()
        box["code"] = int(code)
        box["uri"] = str(results.get("uri", ""))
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
            "org.freedesktop.portal.Screenshot",
            "Screenshot",
            GLib.Variant("(sa{sv})", ("", {"handle_token": GLib.Variant("s", "paradox_circle"), "interactive": GLib.Variant("b", False)})),
            GLib.VariantType("(o)"),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
        )
        GLib.timeout_add_seconds(10, loop.quit)
        loop.run()
    finally:
        bus.signal_unsubscribe(sub)
    if box["code"] != 0 or not box["uri"]:
        return ""
    return unquote(urlparse(box["uri"]).path)


def _post_json(path: str, body: dict, timeout: float = 45.0) -> dict:
    headers = {"Content-Type": "application/json"}
    if API_TOKEN:
        headers["Authorization"] = f"Bearer {API_TOKEN}"
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class CircleOverlay:
    """Fullscreen frozen-screen lasso selector with floating action bar."""

    def __init__(self, image_path: str) -> None:
        self.image_path = image_path
        self.points: list[tuple[float, float]] = []
        self.dragging = False
        self.sel_box: tuple[int, int, int, int] | None = None
        self.last_answer = ""

        self.base_pb = GdkPixbuf.Pixbuf.new_from_file(image_path)
        self.img_w = self.base_pb.get_width()
        self.img_h = self.base_pb.get_height()

        self.win = Gtk.Window(title="PARADOX Circle to Search")
        self.win.get_style_context().add_class("circle-overlay")
        self.win.set_decorated(False)
        self.win.set_keep_above(True)
        self.win.fullscreen()
        self.win.connect("destroy", lambda *_: Gtk.main_quit())
        self.win.connect("key-press-event", self._on_key)

        disp = Gdk.Display.get_default()
        mon = disp.get_primary_monitor() or disp.get_monitor(0)
        geom = mon.get_geometry()
        self.win_w, self.win_h = int(geom.width), int(geom.height)

        self.scaled_bg = self.base_pb.scale_simple(self.win_w, self.win_h, GdkPixbuf.InterpType.BILINEAR)

        self.fixed = Gtk.Fixed()
        self.win.add(self.fixed)

        self.canvas_img = Gtk.Image.new_from_pixbuf(self.scaled_bg)
        self.ebox = Gtk.EventBox()
        self.ebox.add(self.canvas_img)
        self.ebox.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
        )
        self.ebox.connect("button-press-event", self._on_press)
        self.ebox.connect("motion-notify-event", self._on_motion)
        self.ebox.connect("button-release-event", self._on_release)
        self.fixed.put(self.ebox, 0, 0)

        self.hint_lbl = Gtk.Label(label="CIRCLE TO SEARCH // Drag a circle or box around anything · Esc to close")
        self.hint_lbl.get_style_context().add_class("circle-pill")
        self.fixed.put(self.hint_lbl, max(20, self.win_w // 2 - 280), 18)

        # Floating action bar
        self.action_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.action_bar.get_style_context().add_class("circle-bar")
        for label, act in (
            ("ASK / SOLVE", "ask"),
            ("COPY OCR", "ocr"),
            ("TRANSLATE", "translate"),
            ("WEB SEARCH", "search"),
            ("3D BLENDER", "3d"),
        ):
            btn = Gtk.Button(label=label)
            btn.get_style_context().add_class("circle-btn")
            btn.connect("clicked", lambda _b, a=act: self._run_action(a))
            self.action_bar.pack_start(btn, False, False, 0)

        btn_cancel = Gtk.Button(label="CANCEL")
        btn_cancel.get_style_context().add_class("circle-btn")
        btn_cancel.get_style_context().add_class("circle-cancel")
        btn_cancel.connect("clicked", lambda *_: self.win.destroy())
        self.action_bar.pack_start(btn_cancel, False, False, 0)
        self.fixed.put(self.action_bar, 20, 70)

        # Result popup box
        self.result_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.result_box.get_style_context().add_class("circle-result")
        self.result_lbl = Gtk.Label(label="")
        self.result_lbl.set_xalign(0.0)
        self.result_lbl.set_line_wrap(True)
        self.result_lbl.set_max_width_chars(64)
        self.result_box.pack_start(self.result_lbl, False, False, 0)
        res_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_copy = Gtk.Button(label="COPY RESULT")
        btn_copy.get_style_context().add_class("circle-btn")
        btn_copy.connect("clicked", self._on_copy_result)
        btn_done = Gtk.Button(label="CLOSE")
        btn_done.get_style_context().add_class("circle-btn")
        btn_done.connect("clicked", lambda *_: self.win.destroy())
        res_btns.pack_start(btn_copy, False, False, 0)
        res_btns.pack_start(btn_done, False, False, 0)
        self.result_box.pack_start(res_btns, False, False, 0)
        self.fixed.put(self.result_box, max(20, self.win_w // 2 - 260), 74)

        self.win.show_all()
        self.action_bar.hide()
        self.result_box.hide()

    def _on_key(self, _w, ev) -> bool:
        if ev.keyval == Gdk.KEY_Escape:
            self.win.destroy()
            return True
        return False

    def _on_press(self, _w, ev) -> bool:
        if ev.button != 1:
            return False
        self.dragging = True
        self.points = [(ev.x, ev.y)]
        self.action_bar.hide()
        self.result_box.hide()
        self._redraw_lasso()
        return True

    def _on_motion(self, _w, ev) -> bool:
        if not self.dragging:
            return False
        self.points.append((ev.x, ev.y))
        self._redraw_lasso()
        return True

    def _on_release(self, _w, ev) -> bool:
        if not self.dragging:
            return False
        self.dragging = False
        self.points.append((ev.x, ev.y))
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        x0, y0 = max(0, int(min(xs))), max(0, int(min(ys)))
        x1, y1 = min(self.win_w, int(max(xs))), min(self.win_h, int(max(ys)))
        if (x1 - x0) < 16 or (y1 - y0) < 16:
            self.points = []
            self._redraw_lasso()
            return True
        self.sel_box = (x0, y0, x1 - x0, y1 - y0)
        self._redraw_lasso()
        bx = max(16, min(self.win_w - 580, x0))
        by = min(self.win_h - 64, y1 + 10) if y1 + 70 < self.win_h else max(60, y0 - 54)
        self.fixed.move(self.action_bar, bx, by)
        self.action_bar.show_all()
        return True

    def _redraw_lasso(self) -> None:
        pb = self.scaled_bg.copy()
        if len(self.points) < 2:
            self.canvas_img.set_from_pixbuf(pb)
            return
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, self.win_w, self.win_h)
        cr = cairo.Context(surf)
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.paint()

        # Dim outside selection slightly
        cr.set_source_rgba(0.01, 0.04, 0.08, 0.36)
        cr.rectangle(0, 0, self.win_w, self.win_h)
        cr.fill()

        if self.sel_box:
            sx, sy, sw, sh = self.sel_box
            cr.save()
            cr.rectangle(sx, sy, sw, sh)
            cr.clip()
            Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
            cr.paint()
            cr.restore()
            cr.set_source_rgba(0.0, 0.83, 1.0, 0.85)
            cr.set_line_width(2.0)
            cr.set_dash([6.0, 4.0])
            cr.rectangle(sx, sy, sw, sh)
            cr.stroke()
            cr.set_dash([])

        cr.set_source_rgba(0.0, 0.92, 1.0, 0.95)
        cr.set_line_width(3.5)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.move_to(self.points[0][0], self.points[0][1])
        for px, py in self.points[1:]:
            cr.line_to(px, py)
        cr.stroke()

        buf = io.BytesIO()
        surf.write_to_png(buf)
        loader = GdkPixbuf.PixbufLoader.new_with_type("png")
        loader.write(buf.getvalue())
        loader.close()
        self.canvas_img.set_from_pixbuf(loader.get_pixbuf())

    def _run_action(self, action: str) -> None:
        if not self.sel_box:
            return
        sx, sy, sw, sh = self.sel_box
        scale_x = self.img_w / max(1, self.win_w)
        scale_y = self.img_h / max(1, self.win_h)
        payload = {
            "x": int(round(sx * scale_x)),
            "y": int(round(sy * scale_y)),
            "width": int(round(sw * scale_x)),
            "height": int(round(sh * scale_y)),
            "action": action,
            "screenshot_path": self.image_path,
        }
        self.action_bar.hide()
        self.result_lbl.set_text(f"Analyzing circled region ({action.upper()})...")
        self.result_box.show_all()

        def _worker() -> None:
            try:
                res = _post_json("/api/vision/circle-search", payload)
                txt = str(res.get("summary") or res.get("answer") or res.get("ocr_text") or res.get("error") or "Done.")
                self.last_answer = str(res.get("answer") or res.get("ocr_text") or txt)
                GLib.idle_add(self.result_lbl.set_text, txt[:1400])
            except Exception as exc:
                GLib.idle_add(self.result_lbl.set_text, f"Error: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_copy_result(self, _btn) -> None:
        if self.last_answer:
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(self.last_answer, -1)


def main() -> None:
    img_path = ""
    if len(sys.argv) >= 3 and sys.argv[1] == "--image":
        img_path = sys.argv[2]
    if not img_path or not Path(img_path).is_file():
        img_path = _capture_portal_screenshot()
    if not img_path or not Path(img_path).is_file():
        print("Could not capture desktop screenshot for Circle Overlay.", file=sys.stderr)
        sys.exit(1)

    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    CircleOverlay(img_path)
    Gtk.main()


if __name__ == "__main__":
    main()
