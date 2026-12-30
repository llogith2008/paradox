"""Dynamic Linux application discovery, launching, window switching, and settings."""

from __future__ import annotations

import configparser
import difflib
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from paradox.apps import focus_desktop_window, list_desktop_windows
from paradox.system.telemetry import is_headless_env
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

DESKTOP_DIRS = (
    Path.home() / ".local" / "share" / "applications",
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
    Path("/var/lib/snapd/desktop/applications"),
    Path("/var/lib/flatpak/exports/share/applications"),
)

_PROTECTED_PROCESS_NAMES = {
    "systemd", "init", "gnome-shell", "xorg", "xwayland", "wayland",
    "pipewire", "pulseaudio", "dbus-daemon", "sshd", "uvicorn", "python3",
}

_SETTINGS_PANELS = {
    "sound": "sound",
    "audio": "sound",
    "volume": "sound",
    "display": "display",
    "screen": "display",
    "monitor": "display",
    "network": "network",
    "wifi": "wifi",
    "wi-fi": "wifi",
    "bluetooth": "bluetooth",
    "power": "power",
    "battery": "power",
    "privacy": "privacy",
    "keyboard": "keyboard",
    "mouse": "mouse",
    "system": "system",
    "about": "about",
}


@dataclass(frozen=True)
class DesktopApp:
    """Discovered Linux desktop application entry."""

    desktop_id: str
    name: str
    exec_cmd: str
    generic_name: str
    comment: str
    keywords: str
    path: Path


_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "files": ("file manager", "nautilus", "thunar", "dolphin", "nemo"),
    "file manager": ("files", "nautilus", "thunar", "dolphin", "nemo"),
    "browser": ("chromium", "google chrome", "firefox", "brave"),
    "terminal": ("terminal emulator", "gnome terminal", "xfce terminal"),
}


class AppDiscovery:
    """Scans standard XDG desktop directories to discover installed Linux apps."""

    def __init__(self, search_dirs: tuple[Path, ...] = DESKTOP_DIRS) -> None:
        self.search_dirs = search_dirs

    def scan(self) -> list[DesktopApp]:
        apps: dict[str, DesktopApp] = {}
        for directory in self.search_dirs:
            if not directory.is_dir():
                continue
            for file_path in sorted(directory.glob("*.desktop")):
                desktop_id = file_path.name
                if desktop_id in apps:
                    continue
                parsed = self._parse_desktop_file(file_path)
                if parsed is not None:
                    apps[desktop_id] = parsed
        return sorted(apps.values(), key=lambda a: a.name.lower())

    @staticmethod
    def _parse_desktop_file(path: Path) -> DesktopApp | None:
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(path, encoding="utf-8")
        except Exception:
            return None

        if not cp.has_section("Desktop Entry"):
            return None
        entry = cp["Desktop Entry"]
        if entry.get("Type", "Application") != "Application":
            return None
        if entry.get("NoDisplay", "false").lower() == "true":
            return None
        if entry.get("Hidden", "false").lower() == "true":
            return None

        name = entry.get("Name", "").strip()
        exec_cmd = entry.get("Exec", "").strip()
        if not name or not exec_cmd:
            return None

        return DesktopApp(
            desktop_id=path.name,
            name=name,
            exec_cmd=exec_cmd,
            generic_name=entry.get("GenericName", "").strip(),
            comment=entry.get("Comment", "").strip(),
            keywords=entry.get("Keywords", "").strip(),
            path=path,
        )

    def find_best(self, query: str, usage_counts: dict[str, int] | None = None) -> list[DesktopApp]:
        """Rank installed apps matching a natural-language query."""
        q = query.strip().lower()
        apps = self.scan()
        if not q:
            return apps[:25]

        usage = usage_counts or {}
        alias_targets = _APP_ALIASES.get(q, ())
        word_re = re.compile(rf"\b{re.escape(q)}\b")
        scored: list[tuple[float, DesktopApp]] = []
        for app in apps:
            name_l = app.name.lower()
            id_l = app.desktop_id.lower()
            id_stem = id_l.removesuffix(".desktop")
            generic_l = app.generic_name.lower()
            haystack = " ".join([name_l, generic_l, app.keywords.lower(), id_l])

            score = 0.0
            if q == name_l or q == id_stem:
                score = 1.0
            elif alias_targets and any(
                a == name_l or a == generic_l or a == id_stem or name_l.startswith(a + " ") or a in name_l.split()
                for a in alias_targets
            ):
                score = 0.95
            elif name_l.startswith(q + " ") or word_re.search(name_l):
                score = 0.92 if name_l.startswith(q) else 0.88
            elif name_l.startswith(q):
                score = 0.90
            elif q in name_l:
                score = 0.55
            elif word_re.search(haystack):
                score = 0.72
            elif q in haystack:
                score = 0.52
            else:
                ratio = difflib.SequenceMatcher(None, q, name_l).ratio()
                if ratio >= 0.55:
                    score = ratio * 0.7

            if score > 0:
                score += min(0.08, usage.get(app.name, 0) * 0.01)
                scored.append((score, app))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:10]]


def _clean_exec_args(exec_cmd: str) -> list[str]:
    """Strip freedesktop % placeholders cleanly without invoking a shell."""
    tokens = shlex.split(exec_cmd)
    cleaned: list[str] = []
    for tok in tokens:
        if tok.startswith("%") and len(tok) == 2:
            continue
        cleaned.append(tok)
    return cleaned


def _launch_desktop_app(app: DesktopApp) -> tuple[bool, str]:
    gtk_launch = shutil.which("gtk-launch")
    env = os.environ.copy()
    try:
        if gtk_launch:
            proc = subprocess.Popen(
                [gtk_launch, app.desktop_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
            return True, f"Launched {app.name} via gtk-launch (pid {proc.pid})"

        cmd = _clean_exec_args(app.exec_cmd)
        if not cmd:
            return False, f"No executable command found in {app.desktop_id}"
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        return True, f"Launched {app.name} (pid {proc.pid})"
    except OSError as exc:
        return False, f"Failed to launch {app.name}: {exc}"


def register_app_tools(
    registry: ToolRegistry,
    store: Any,
    *,
    input_ctrl: Any = None,
    router: Any = None,
    screen_mgr: Any = None,
    node_bridge: Any = None,
) -> None:
    """Register application, window, and system-settings tools (laptop-first when paired)."""
    from paradox.server.node_bridge import _check_command_ok

    discovery = AppDiscovery()

    _WINDOWS_COMMON_APPS = [
        "Chrome", "Edge", "Firefox", "Brave", "WhatsApp", "Files / Explorer",
        "Notepad", "Calculator", "Terminal", "PowerShell", "CMD", "VS Code",
        "Spotify", "Settings", "Paint", "Task Manager",
    ]
    _WIN_PROTECTED = {
        "explorer", "csrss", "lsass", "winlogon", "svchost", "services",
        "smss", "wininit", "system", "dwm", "paradox-node", "paradox-ui",
    }

    def _use_laptop() -> bool:
        if node_bridge is None:
            return False
        if hasattr(node_bridge, "should_use_laptop"):
            return bool(node_bridge.should_use_laptop())
        return bool(node_bridge.is_remote_target_active())

    def _require_laptop(tool_name: str) -> ToolResult | None:
        if _use_laptop() and not node_bridge.is_remote_target_active():
            msg = node_bridge.laptop_unavailable_error() if hasattr(node_bridge, "laptop_unavailable_error") else "Paired laptop is not connected."
            return ToolResult(ok=False, tool=tool_name, summary=msg, error=msg)
        return None

    def _ps_quote(val: str) -> str:
        return "'" + val.replace("'", "''") + "'"

    def _usage_map() -> dict[str, int]:
        if store is None or not hasattr(store, "get_frequent_apps"):
            return {}
        return {row["app_name"]: row["launch_count"] for row in store.get_frequent_apps(limit=50)}

    async def discover_apps(query: str = "") -> ToolResult:
        if _use_laptop():
            q = query.strip().lower()
            if node_bridge.is_remote_target_active():
                res = await node_bridge.call_tool(None, "list_apps", {"query": query.strip()}, timeout_s=10.0)
                if res.get("ok"):
                    raw_data = res.get("data")
                    raw_apps = raw_data.get("apps") if isinstance(raw_data, dict) else (raw_data if isinstance(raw_data, list) else None)
                    if isinstance(raw_apps, list) and raw_apps:
                        items: list[dict[str, Any]] = []
                        names: list[str] = []
                        for entry in raw_apps:
                            if isinstance(entry, str):
                                nm = entry.strip()
                                if nm and (not q or q in nm.lower()):
                                    items.append({"name": nm, "target": nm})
                                    names.append(nm)
                            elif isinstance(entry, dict):
                                nm = str(entry.get("name") or entry.get("title") or "").strip()
                                tgt = str(entry.get("target") or entry.get("exe") or entry.get("path") or nm).strip()
                                if nm and (not q or q in nm.lower() or q in tgt.lower()):
                                    items.append({"name": nm, "target": tgt})
                                    names.append(nm)
                        if items:
                            summary = f"Found {len(items)} app(s) on paired laptop: " + ", ".join(names[:12])
                            return ToolResult(ok=True, tool="DISCOVER_APPS", summary=summary, data={"apps": items, "laptop_mode": True, "source": "node_list_apps"})
            matched = [a for a in _WINDOWS_COMMON_APPS if not q or q in a.lower()]
            items = [{"name": a, "target": a.lower().split(" / ")[0]} for a in matched]
            note = " (any PATH executable or Start-Menu app name can also be passed to OPEN_APP)"
            summary = (
                f"Paired laptop launch targets matching '{query}': " + ", ".join(matched) + note
                if matched
                else f"No built-in alias matched '{query}', but you can try OPEN_APP('{query}') directly on the paired laptop."
            )
            return ToolResult(ok=True, tool="DISCOVER_APPS", summary=summary, data={"apps": items, "laptop_mode": True, "source": "fallback"})
        matches = discovery.find_best(query, usage_counts=_usage_map())
        items = [
            {
                "name": a.name,
                "desktop_id": a.desktop_id,
                "generic_name": a.generic_name,
            }
            for a in matches[:15]
        ]
        if not items:
            if is_headless_env():
                return ToolResult(
                    ok=True,
                    tool="DISCOVER_APPS",
                    summary="No desktop apps found (headless environment without a GUI display or .desktop entries).",
                    data={"apps": [], "headless": True},
                )
            return ToolResult(ok=True, tool="DISCOVER_APPS", summary=f"No installed apps matched '{query}'.", data={"apps": []})
        names = ", ".join(i["name"] for i in items[:8])
        return ToolResult(ok=True, tool="DISCOVER_APPS", summary=f"Found {len(items)} app(s): {names}", data={"apps": items})

    async def open_app(app_name: str) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("OPEN_APP")
            if blocked is not None:
                return blocked
            res = await node_bridge.open_target_on_node(app_name)
            if not res.get("ok"):
                err = str(res.get("error") or f"Failed to open '{app_name}' on paired laptop.")
                return ToolResult(ok=False, tool="OPEN_APP", summary=err, error=err, data=res)
            if store is not None and hasattr(store, "record_app_launch"):
                store.record_app_launch(app_name.strip())
            return ToolResult(
                ok=True,
                tool="OPEN_APP",
                summary=f"Opened '{app_name}' on paired laptop '{res.get('device_id', node_bridge.default_target)}'.",
                data={"app_name": app_name, "device_id": res.get("device_id", node_bridge.default_target), "remote": res},
            )
        if is_headless_env():
            return ToolResult(
                ok=False,
                tool="OPEN_APP",
                summary=(
                    f"Cannot open GUI app '{app_name}': PARADOX is running in a headless container "
                    "with no DISPLAY/WAYLAND_DISPLAY desktop session. Use headless tools instead "
                    "(FIND_FILE, READ_TEXT_FILE, WEB_SEARCH, READ_WEBPAGE, BROWSE_PAGE, CODE_EXEC)."
                ),
                error="Headless environment (no GUI display).",
                data={"headless": True, "app_name": app_name},
            )
        matches = discovery.find_best(app_name, usage_counts=_usage_map())
        if not matches:
            return ToolResult(
                ok=False,
                tool="OPEN_APP",
                summary=f"Could not find an installed Linux app matching '{app_name}'.",
                error="Application not found in desktop entries.",
            )
        target = matches[0]
        ok, detail = _launch_desktop_app(target)
        if not ok:
            return ToolResult(ok=False, tool="OPEN_APP", summary=detail, error=detail)
        if store is not None and hasattr(store, "record_app_launch"):
            store.record_app_launch(target.name)
        return ToolResult(
            ok=True,
            tool="OPEN_APP",
            summary=f"Opened {target.name}.",
            data={"app_name": target.name, "desktop_id": target.desktop_id, "detail": detail},
        )

    async def close_app(app_name: str, _confirmed: bool = False) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("CLOSE_APP")
            if blocked is not None:
                return blocked
            stem = re.sub(r"\.exe$", "", app_name.strip(), flags=re.IGNORECASE)
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", stem):
                return ToolResult(
                    ok=False,
                    tool="CLOSE_APP",
                    summary=f"Invalid process name '{app_name}' for remote close.",
                    error="Invalid process name.",
                )
            if stem.lower() in _WIN_PROTECTED or stem.lower() in _PROTECTED_PROCESS_NAMES:
                return ToolResult(
                    ok=False,
                    tool="CLOSE_APP",
                    summary=f"Refused to close protected process '{app_name}'.",
                    error="Protected process.",
                )
            if not _confirmed:
                return ToolResult(
                    ok=False,
                    tool="CLOSE_APP",
                    summary=f"Confirmation required before closing '{stem}' on paired laptop.",
                    requires_confirmation=True,
                    confirmation_prompt=f"Close running application '{stem}' on your paired laptop?",
                    data={"app_name": stem},
                )
            if node_bridge.active_device_os() == "windows":
                cmd = f"powershell -NoProfile -Command \"Stop-Process -Name {_ps_quote(stem)} -ErrorAction Stop\""
            else:
                cmd = f"pkill -f -- {_ps_quote(stem)}"
            res = _check_command_ok(await node_bridge.call_tool(None, "run_command", {"cmd": cmd, "timeout_ms": 10_000}, confirmed=True))
            if not res.get("ok"):
                err = str(res.get("error") or f"Failed to close '{stem}' on paired laptop.")
                return ToolResult(ok=False, tool="CLOSE_APP", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="CLOSE_APP",
                summary=f"Closed '{stem}' on paired laptop '{res.get('device_id', node_bridge.default_target)}'.",
                data={"app_name": stem, "remote": res},
            )
        q = app_name.strip().lower()
        if q in _PROTECTED_PROCESS_NAMES:
            return ToolResult(
                ok=False,
                tool="CLOSE_APP",
                summary=f"Refused to close protected system process '{app_name}'.",
                error="Protected system process.",
            )

        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CLOSE_APP",
                summary=f"Confirmation required before closing '{app_name}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Close running application '{app_name}'?",
                data={"app_name": app_name},
            )

        current_user = os.environ.get("USER", "")
        terminated: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "username", "cmdline"]):
            try:
                info = proc.info
                pname = (info.get("name") or "").lower()
                if pname in _PROTECTED_PROCESS_NAMES:
                    continue
                if current_user and info.get("username") != current_user:
                    continue
                cmdline = " ".join(info.get("cmdline") or []).lower()
                if q in pname or q in cmdline:
                    proc.terminate()
                    terminated.append({"pid": info["pid"], "name": info.get("name")})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if not terminated:
            return ToolResult(
                ok=False,
                tool="CLOSE_APP",
                summary=f"No running user application matched '{app_name}'.",
                error="No matching running process found.",
            )
        return ToolResult(
            ok=True,
            tool="CLOSE_APP",
            summary=f"Sent close signal to {len(terminated)} process(es) for '{app_name}'.",
            data={"terminated": terminated},
        )

    async def list_windows() -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("LIST_WINDOWS")
            if blocked is not None:
                return blocked
            # Try native node list_windows RPC first.
            native = await node_bridge.call_tool(None, "list_windows", {}, timeout_s=10.0)
            if native.get("ok"):
                data = native.get("data") or {}
                wins: list[dict[str, Any]] = []
                lines: list[str] = []
                if isinstance(data, dict) and isinstance(data.get("windows"), list):
                    for w in data["windows"]:
                        if isinstance(w, dict):
                            app_p = str(w.get("app") or w.get("process") or w.get("process_name") or "").strip()
                            title_p = str(w.get("title") or "").strip()
                            wins.append({**w, "app": app_p, "title": title_p})
                            lines.append(f"{app_p}: {title_p}" if app_p else title_p)
                        elif isinstance(w, str) and w.strip():
                            wins.append({"app": "", "title": w.strip()})
                            lines.append(w.strip())
                elif isinstance(data, dict) and str(data.get("stdout") or "").strip():
                    raw_out = str(data.get("stdout") or "").strip()
                    lines = [ln.strip() for ln in raw_out.splitlines() if ln.strip()]
                    for ln in lines:
                        if ": " in ln:
                            app_p, title_p = ln.split(": ", 1)
                            wins.append({"app": app_p.strip(), "title": title_p.strip()})
                        else:
                            wins.append({"app": "", "title": ln})
                summary = f"Found {len(wins)} open window(s) on paired laptop: " + (" | ".join(lines[:10]) if lines else "none visible.")
                return ToolResult(ok=True, tool="LIST_WINDOWS", summary=summary, data={"windows": wins, "device_id": native.get("device_id", ""), "source": "node_list_windows"})
            if node_bridge.active_device_os() == "windows":
                cmd = (
                    "powershell -NoProfile -Command \""
                    "Get-Process | Where-Object {$_.MainWindowTitle} | "
                    "Select-Object -First 20 ProcessName,MainWindowTitle | "
                    "ForEach-Object { $_.ProcessName + ': ' + $_.MainWindowTitle }\""
                )
                res = _check_command_ok(await node_bridge.call_tool(None, "run_command", {"cmd": cmd, "timeout_ms": 10_000}))
                if not res.get("ok"):
                    err = str(res.get("error") or "Failed listing laptop windows.")
                    return ToolResult(ok=False, tool="LIST_WINDOWS", summary=err, error=err, data=res)
                raw_out = str((res.get("data") or {}).get("stdout") or "").strip()
                lines = [ln.strip() for ln in raw_out.splitlines() if ln.strip()]
                wins = []
                for ln in lines:
                    if ": " in ln:
                        app_p, title_p = ln.split(": ", 1)
                        wins.append({"app": app_p.strip(), "title": title_p.strip()})
                    else:
                        wins.append({"app": "", "title": ln})
                summary = f"Found {len(wins)} open window(s) on paired laptop: " + (" | ".join(lines[:10]) if lines else "none visible.")
                return ToolResult(ok=True, tool="LIST_WINDOWS", summary=summary, data={"windows": wins, "device_id": res.get("device_id", ""), "source": "powershell_fallback"})
            err = str(native.get("error") or "Window listing on non-Windows paired laptops is not implemented; use VISION_ANALYSIS instead.")
            return ToolResult(ok=False, tool="LIST_WINDOWS", summary=err, error=err)
        res = await list_desktop_windows()
        wins = res.get("windows") or []
        summary_lines = [
            f"{w.get('app')}: {w.get('title')}" + (" [ACTIVE]" if w.get("active") else "")
            for w in wins[:10]
        ]
        return ToolResult(
            ok=True,
            tool="LIST_WINDOWS",
            summary=f"Found {len(wins)} open window(s): " + (" | ".join(summary_lines) if summary_lines else "none visible."),
            data={"windows": wins, "atspi_ok": res.get("atspi_ok")},
        )

    async def switch_window(title_query: str = "", query: str = "", window: str = "") -> ToolResult:
        title_query = (title_query or query or window or "").strip()
        if not title_query:
            return ToolResult(ok=False, tool="SWITCH_WINDOW", summary="Missing window title query.", error="title_query is required.")
        if _use_laptop():
            blocked = _require_laptop("SWITCH_WINDOW")
            if blocked is not None:
                return blocked
            clean_q = title_query.strip()
            # Try native node focus_window RPC first.
            native = await node_bridge.call_tool(None, "focus_window", {"query": clean_q}, timeout_s=10.0)
            if native.get("ok"):
                return ToolResult(
                    ok=True,
                    tool="SWITCH_WINDOW",
                    summary=f"Switched focus to '{clean_q}' on paired laptop.",
                    data={"title_query": clean_q, "device_id": native.get("device_id", ""), "source": "node_focus_window"},
                )
            if node_bridge.active_device_os() == "windows" and re.fullmatch(r"[A-Za-z0-9._ -]{1,48}", clean_q):
                cmd = (
                    "powershell -NoProfile -Command \""
                    f"$w = New-Object -ComObject WScript.Shell; if ($w.AppActivate({_ps_quote(clean_q)})) {{ 'OK' }} else {{ exit 1 }}\""
                )
                res = _check_command_ok(await node_bridge.call_tool(None, "run_command", {"cmd": cmd, "timeout_ms": 10_000}))
                if res.get("ok"):
                    return ToolResult(
                        ok=True,
                        tool="SWITCH_WINDOW",
                        summary=f"Switched focus to '{clean_q}' on paired laptop.",
                        data={"title_query": clean_q, "device_id": res.get("device_id", ""), "source": "powershell_fallback"},
                    )
                return ToolResult(
                    ok=False,
                    tool="SWITCH_WINDOW",
                    summary=f"Could not focus window '{clean_q}' on paired laptop ({native.get('error') or res.get('error')}). Try PRESS_KEY('alt+tab') or CLICK_SCREEN on the taskbar icon.",
                    error=str(res.get("error") or native.get("error") or "Window not found."),
                )
            return ToolResult(
                ok=False,
                tool="SWITCH_WINDOW",
                summary="Use PRESS_KEY('alt+tab') or CLICK_SCREEN on the paired laptop taskbar to switch windows.",
                error=str(native.get("error") or "Unsupported query or OS."),
            )
        res = await focus_desktop_window(
            title_query,
            input_ctrl=input_ctrl,
            router=router,
            screen_mgr=screen_mgr,
        )
        if not res.get("ok"):
            return ToolResult(
                ok=False,
                tool="SWITCH_WINDOW",
                summary=str(res.get("error") or f"Could not switch to window '{title_query}'."),
                error=str(res.get("error") or "Window switch failed."),
                data=res,
            )
        target_label = res.get("title") or res.get("app") or title_query
        return ToolResult(
            ok=True,
            tool="SWITCH_WINDOW",
            summary=f"Switched focus to '{target_label}' (via {res.get('backend', 'window')}).",
            data=res,
        )

    async def open_system_settings(section: str = "system") -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("OPEN_SYSTEM_SETTINGS")
            if blocked is not None:
                return blocked
            res = await node_bridge.open_target_on_node("settings", section)
            if not res.get("ok"):
                err = str(res.get("error") or f"Failed to open settings ({section}) on paired laptop.")
                return ToolResult(ok=False, tool="OPEN_SYSTEM_SETTINGS", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="OPEN_SYSTEM_SETTINGS",
                summary=f"Opened Settings ({section or 'system'}) on paired laptop '{res.get('device_id', node_bridge.default_target)}'.",
                data={"panel": section, "device_id": res.get("device_id", ""), "remote": res},
            )
        if is_headless_env():
            return ToolResult(
                ok=False,
                tool="OPEN_SYSTEM_SETTINGS",
                summary="Cannot open Linux GNOME Settings in a headless container (no GUI display).",
                error="Headless environment (no GUI display).",
            )
        ctrl = shutil.which("gnome-control-center")
        if not ctrl:
            return ToolResult(ok=False, tool="OPEN_SYSTEM_SETTINGS", summary="gnome-control-center not found.", error="Settings app unavailable.")
        panel = _SETTINGS_PANELS.get(section.strip().lower(), "")
        cmd = [ctrl, panel] if panel else [ctrl]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        label = panel or "main"
        return ToolResult(ok=True, tool="OPEN_SYSTEM_SETTINGS", summary=f"Opened Linux Settings ({label}).", data={"panel": label})

    registry.register(
        ToolSpec(
            name="DISCOVER_APPS",
            category="app",
            description="Search or list installed Linux desktop applications dynamically",
            parameters={"query": "optional app name or keyword to search"},
            handler=discover_apps,
        )
    )
    registry.register(
        ToolSpec(
            name="OPEN_APP",
            category="app",
            description="Discover and launch an installed Linux application by natural name",
            parameters={"app_name": "name of the app to open (e.g. Chrome, Firefox, WhatsApp, Terminal, Files)"},
            required_params=("app_name",),
            handler=open_app,
        )
    )
    registry.register(
        ToolSpec(
            name="CLOSE_APP",
            category="app",
            description="Close a running user application (requires user confirmation)",
            parameters={"app_name": "name of the running application to close"},
            required_params=("app_name",),
            requires_confirmation=True,
            handler=close_app,
        )
    )
    registry.register(
        ToolSpec(
            name="LIST_WINDOWS",
            category="app",
            description="List currently open Linux desktop windows (both Wayland AT-SPI2 and X11/XWayland)",
            parameters={},
            handler=list_windows,
        )
    )
    registry.register(
        ToolSpec(
            name="SWITCH_WINDOW",
            category="app",
            description="Focus/switch to an open Wayland or X11 window matching a window title or app name (e.g. Chrome)",
            parameters={"title_query": "part of the window title or app name (e.g. Chrome) to switch to"},
            required_params=("title_query",),
            handler=switch_window,
        )
    )
    registry.register(
        ToolSpec(
            name="OPEN_SYSTEM_SETTINGS",
            category="app",
            description="Open Ubuntu GNOME Settings (sound, display, network, wifi, bluetooth, power, system)",
            parameters={"section": "settings panel name such as sound, display, network, wifi, bluetooth, power"},
            handler=open_system_settings,
        )
    )
