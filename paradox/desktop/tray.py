"""Desktop integration helpers: GNOME global shortcut setup and LAN companion URL discovery."""

from __future__ import annotations

import ast
import shutil
import socket
import subprocess
from typing import Any


def get_lan_companion_info(port: int = 8765) -> dict[str, Any]:
    """Discover local Wi-Fi / LAN IPv4 address for opening PARADOX from a phone browser."""
    from paradox.config import get_api_token

    ip = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
    tok = get_api_token()
    suffix = f"/?token={tok}" if tok else ""
    return {
        "ok": True,
        "local_url": f"http://127.0.0.1:{port}{suffix}",
        "lan_ip": ip,
        "lan_url": f"http://{ip}:{port}{suffix}",
        "token_protected": bool(tok),
        "note": (
            f"Ensure paradox.service listens on 0.0.0.0:{port} if connecting from another device on the same Wi-Fi, "
            f"then open http://{ip}:{port}{suffix} in your phone browser."
        ),
    }


def install_gnome_hotkey(shortcut: str = "<Super>j", port: int = 8765) -> dict[str, Any]:
    """Configure a GNOME global keyboard shortcut that triggers PARADOX listen/mute via HTTP."""
    gsettings = shutil.which("gsettings")
    if not gsettings:
        return {"ok": False, "error": "gsettings is unavailable (requires GNOME desktop)."}

    schema_base = "org.gnome.settings-daemon.plugins.media-keys"
    custom_path = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/paradox-toggle/"
    custom_schema = f"{schema_base}.custom-keybinding:{custom_path}"

    cur = subprocess.run([gsettings, "get", schema_base, "custom-keybindings"], capture_output=True, text=True, check=False, timeout=5)
    raw_list = cur.stdout.strip()
    bindings: list[str] = []
    if raw_list and raw_list != "@as []":
        try:
            parsed = ast.literal_eval(raw_list)
            if isinstance(parsed, list):
                bindings = [str(x) for x in parsed]
        except Exception:
            bindings = []

    if custom_path not in bindings:
        bindings.append(custom_path)
        subprocess.run([gsettings, "set", schema_base, "custom-keybindings", str(bindings)], check=False, timeout=5)

    cmd = f"bash -c 'curl -s -X POST http://127.0.0.1:{port}/api/hotkey/trigger >/dev/null'"
    subprocess.run([gsettings, "set", custom_schema, "name", "PARADOX Voice Toggle"], check=False, timeout=5)
    subprocess.run([gsettings, "set", custom_schema, "command", cmd], check=False, timeout=5)
    subprocess.run([gsettings, "set", custom_schema, "binding", shortcut], check=False, timeout=5)
    return {"ok": True, "shortcut": shortcut, "command": cmd}


def install_dock_hotkeys(
    hide_shortcut: str = "<Control>t",
    show_shortcut: str = "<Control>y",
    port: int = 8765,
) -> dict[str, Any]:
    """Configure GNOME global shortcuts for hiding and opening the PARADOX Mini-Dock."""
    gsettings = shutil.which("gsettings")
    if not gsettings:
        return {"ok": False, "error": "gsettings is unavailable (requires GNOME desktop)."}

    schema_base = "org.gnome.settings-daemon.plugins.media-keys"
    cur = subprocess.run([gsettings, "get", schema_base, "custom-keybindings"], capture_output=True, text=True, check=False, timeout=5)
    raw_list = cur.stdout.strip()
    bindings: list[str] = []
    if raw_list and raw_list != "@as []":
        try:
            parsed = ast.literal_eval(raw_list)
            if isinstance(parsed, list):
                bindings = [str(x) for x in parsed]
        except Exception:
            bindings = []

    entries = [
        (
            "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/paradox-dock-hide/",
            "PARADOX Mini-Dock Hide",
            hide_shortcut,
            f"/usr/bin/python3 -c \"import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:{port}/api/dock/hide', data=b'{{}}', method='POST'))\"",
        ),
        (
            "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/paradox-dock-show/",
            "PARADOX Mini-Dock Open",
            show_shortcut,
            f"/usr/bin/python3 -c \"import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:{port}/api/dock/show', data=b'{{}}', method='POST'))\"",
        ),
    ]
    changed = False
    for path, _, _, _ in entries:
        if path not in bindings:
            bindings.append(path)
            changed = True
    if changed:
        subprocess.run([gsettings, "set", schema_base, "custom-keybindings", str(bindings)], check=False, timeout=5)

    for path, label, binding, cmd in entries:
        cs = f"{schema_base}.custom-keybinding:{path}"
        subprocess.run([gsettings, "set", cs, "name", label], check=False, timeout=5)
        subprocess.run([gsettings, "set", cs, "command", cmd], check=False, timeout=5)
        subprocess.run([gsettings, "set", cs, "binding", binding], check=False, timeout=5)

    return {"ok": True, "hide": hide_shortcut, "show": show_shortcut}


def launch_tray_dock(port: int = 8765) -> dict[str, Any]:
    """Launch the floating 60 FPS PyQt6 QML Liquid Orb in the background."""
    import ctypes.util
    import os
    import sys
    import time
    from pathlib import Path

    import psutil

    orb_file = Path(__file__).resolve().parent / "floating_orb.py"
    gtk_file = Path(__file__).resolve().parent / "tray_applet.py"
    use_gtk = (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        and ctypes.util.find_library("xcb-cursor") is None
        and gtk_file.is_file()
    )
    applet = gtk_file if use_gtk else (orb_file if orb_file.is_file() else gtk_file)
    if not applet.is_file():
        return {"ok": False, "error": "Mini-Dock applet not found."}

    for proc in psutil.process_iter(["cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            if "floating_orb.py" in cmd or "tray_applet.py" in cmd:
                return {"ok": True, "already_running": True, "applet": str(applet)}
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    py_bin = (
        sys.executable
        if applet == orb_file
        else ("/usr/bin/python3" if Path("/usr/bin/python3").exists() else shutil.which("python3"))
    )
    if not py_bin:
        return {"ok": False, "error": "Python interpreter unavailable for floating orb."}
    from paradox.config import get_api_token

    env = dict(os.environ)
    env["PARADOX_URL"] = f"http://127.0.0.1:{port}"
    if env.get("DISPLAY"):
        env.setdefault("GDK_BACKEND", "x11")
    tok = get_api_token()
    if tok:
        env["PARADOX_API_TOKEN"] = tok
    proc = subprocess.Popen(
        [py_bin, str(applet)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    time.sleep(0.3)
    if proc.poll() is not None:
        err = (proc.stderr.read() if proc.stderr else "").strip() or f"Exited with code {proc.returncode}"
        return {"ok": False, "error": err}
    return {"ok": True, "pid": proc.pid, "applet": str(applet)}


def launch_circle_overlay(port: int = 8765, image_path: str = "") -> dict[str, Any]:
    """Launch the fullscreen GTK3 Wayland Circle-to-Search lasso overlay."""
    import os
    from pathlib import Path

    overlay = Path(__file__).resolve().parent / "circle_overlay.py"
    if not overlay.is_file():
        return {"ok": False, "error": "circle_overlay.py not found."}
    py_bin = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else shutil.which("python3")
    if not py_bin:
        return {"ok": False, "error": "System Python unavailable for Circle overlay."}

    from paradox.config import get_api_token

    env = dict(os.environ)
    env["PARADOX_URL"] = f"http://127.0.0.1:{port}"
    if env.get("DISPLAY"):
        env.setdefault("GDK_BACKEND", "x11")
    tok = get_api_token()
    if tok:
        env["PARADOX_API_TOKEN"] = tok
    cmd = [py_bin, str(overlay)]
    if image_path and Path(image_path).is_file():
        cmd.extend(["--image", image_path])
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"ok": True, "pid": proc.pid, "overlay": str(overlay)}
