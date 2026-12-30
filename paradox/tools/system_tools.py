"""Linux system information and reminder tools."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from typing import Any

import psutil

from paradox.config import DATA_DIR
from paradox.desktop import install_gnome_hotkey, launch_tray_dock
from paradox.system.reminders import parse_due_time
from paradox.system.telemetry import collect_telemetry, format_telemetry_summary
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.voice.aec import configure_pipewire_aec, get_echo_filter_status


def register_system_tools(registry: ToolRegistry, store: Any, *, node_bridge: Any = None) -> None:
    """Register system telemetry (laptop-first when paired) and reminder tools."""

    def _use_laptop() -> bool:
        if node_bridge is None:
            return False
        if hasattr(node_bridge, "should_use_laptop"):
            return bool(node_bridge.should_use_laptop())
        return bool(node_bridge.is_remote_target_active())

    async def system_info() -> ToolResult:
        if _use_laptop():
            if not node_bridge.is_remote_target_active():
                summary = node_bridge.active_laptop_summary()
                return ToolResult(ok=False, tool="SYSTEM_INFO", summary=summary, error=summary)
            r = await node_bridge.call_tool(None, "platform_info", {})
            if not r.get("ok"):
                err = str(r.get("error") or "Failed fetching paired laptop info.")
                return ToolResult(ok=False, tool="SYSTEM_INFO", summary=err, error=err)
            info = r.get("data") or {}
            os_name = str(info.get("os") or "unknown")
            arch = str(info.get("arch") or "")
            w = int(info.get("screen_width") or 0)
            h = int(info.get("screen_height") or 0)
            backend = str(info.get("display_backend") or "")
            caps = ", ".join(str(c) for c in (info.get("capabilities") or []))
            cloud_tel = collect_telemetry()
            online_str = "online" if cloud_tel.get("online", True) else "offline"
            res_part = f", {w}x{h}" if w > 0 and h > 0 else ""
            summary = (
                f"Paired laptop '{r.get('device_id', node_bridge.default_target)}': "
                f"{os_name} {arch}{res_part} ({backend}) [capabilities: {caps}] | "
                f"Cloud brain: {online_str}."
            )
            return ToolResult(
                ok=True,
                tool="SYSTEM_INFO",
                summary=summary,
                data={"laptop": info, "device_id": r.get("device_id", ""), "cloud_brain_online": bool(cloud_tel.get("online", True))},
            )
        tel = collect_telemetry()
        summary = format_telemetry_summary(tel)
        current_user = os.environ.get("USER", "")
        procs: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "memory_percent", "username"]):
            try:
                info = proc.info
                if current_user and info.get("username") != current_user:
                    continue
                procs.append(
                    {
                        "pid": info["pid"],
                        "name": info["name"],
                        "mem_pct": round(info.get("memory_percent") or 0.0, 1),
                    }
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs.sort(key=lambda p: p["mem_pct"], reverse=True)
        tel["top_user_processes"] = procs[:8]
        return ToolResult(ok=True, tool="SYSTEM_INFO", summary=summary, data=tel)

    def set_reminder(title: str, due_at: str = "today") -> ToolResult:
        if store is None or not hasattr(store, "add_reminder"):
            return ToolResult(ok=False, tool="SET_REMINDER", summary="Reminder store unavailable.", error="No store.")
        due_iso, human_label = parse_due_time(due_at)
        item = store.add_reminder(title=title, due_at=due_iso)
        return ToolResult(
            ok=True,
            tool="SET_REMINDER",
            summary=f"Reminder saved: '{item['title']}' for {human_label}.",
            data={"reminder": item, "human_due": human_label},
        )

    def list_reminders(status: str = "pending") -> ToolResult:
        if store is None or not hasattr(store, "list_reminders"):
            return ToolResult(ok=False, tool="LIST_REMINDERS", summary="Reminder store unavailable.", error="No store.")
        items = store.list_reminders(status=status if status != "all" else None)
        return ToolResult(
            ok=True,
            tool="LIST_REMINDERS",
            summary=f"Found {len(items)} reminder(s).",
            data={"reminders": items},
        )

    async def audio_echo_filter(action: str = "status", _confirmed: bool = False) -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="AUDIO_ECHO_FILTER", summary="PipeWire AEC is a Linux-only host setting and disabled in paired-laptop mode.", error="Disabled in laptop mode.")
        act = action.strip().lower()
        if act == "status":
            st = await asyncio.to_thread(get_echo_filter_status)
            return ToolResult(
                ok=True,
                tool="AUDIO_ECHO_FILTER",
                summary=f"PipeWire AEC: installed={st['pipewire_installed']}, config_present={st['config_installed']}, active={st['aec_node_active']}.",
                data=st,
            )
        if act not in {"enable", "disable"}:
            return ToolResult(ok=False, tool="AUDIO_ECHO_FILTER", summary="Use action: 'status', 'enable', or 'disable'.", error="Invalid action.")
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="AUDIO_ECHO_FILTER",
                summary=f"Confirmation required to {act} PipeWire speaker echo-cancellation config.",
                requires_confirmation=True,
                confirmation_prompt=f"{act.capitalize()} PipeWire acoustic echo-cancel config at ~/.config/pipewire/pipewire.conf.d/?",
            )
        res = await asyncio.to_thread(configure_pipewire_aec, act == "enable")
        return ToolResult(ok=True, tool="AUDIO_ECHO_FILTER", summary=res["note"], data=res)

    async def hotkey_setup(shortcut: str = "<Super>j", _confirmed: bool = False) -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="HOTKEY_SETUP", summary="GNOME global hotkey setup is Linux-only and disabled in paired-laptop mode.", error="Disabled in laptop mode.")
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="HOTKEY_SETUP",
                summary=f"Confirmation required to bind global Ubuntu shortcut '{shortcut}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Register global GNOME keyboard shortcut '{shortcut}' to toggle PARADOX voice listening?",
            )
        res = await asyncio.to_thread(install_gnome_hotkey, shortcut)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="HOTKEY_SETUP", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="HOTKEY_SETUP",
            summary=f"Bound global shortcut {res['shortcut']} to toggle PARADOX listening.",
            data=res,
        )

    async def tray_launch() -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="TRAY_LAUNCH", summary="The Linux GTK3 Mini-Dock is disabled in paired-laptop mode (use the native desktop companion app on your laptop).", error="Disabled in laptop mode.")
        res = await asyncio.to_thread(launch_tray_dock, 8765)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="TRAY_LAUNCH", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="TRAY_LAUNCH",
            summary="Launched PARADOX floating Mini-Dock on screen (MIC / STOP / HUD).",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="SYSTEM_INFO",
            category="system",
            description="Inspect live Linux CPU, RAM, disk, battery, network status, and top running user apps",
            parameters={},
            handler=system_info,
        )
    )
    registry.register(
        ToolSpec(
            name="SET_REMINDER",
            category="reminder",
            description="Save a reminder with title and due time/date",
            parameters={"title": "reminder text", "due_at": "due time or date description (e.g. '6:00 PM' or '2026-12-13')"},
            required_params=("title",),
            handler=set_reminder,
        )
    )
    registry.register(
        ToolSpec(
            name="LIST_REMINDERS",
            category="reminder",
            description="List saved reminders",
            parameters={"status": "'pending', 'completed', or 'all'"},
            handler=list_reminders,
        )
    )
    registry.register(
        ToolSpec(
            name="AUDIO_ECHO_FILTER",
            category="audio",
            description="Check or configure PipeWire speaker acoustic echo cancellation for hands-free voice interruption",
            parameters={"action": "'status', 'enable', or 'disable'"},
            handler=audio_echo_filter,
        )
    )
    registry.register(
        ToolSpec(
            name="HOTKEY_SETUP",
            category="system",
            description="Register a global Ubuntu GNOME keyboard shortcut (e.g. '<Super>j') to toggle PARADOX voice listening",
            parameters={"shortcut": "GNOME shortcut string (default '<Super>j')"},
            requires_confirmation=True,
            handler=hotkey_setup,
        )
    )
    registry.register(
        ToolSpec(
            name="TRAY_LAUNCH",
            category="system",
            description="Launch the floating Ubuntu GTK3 PARADOX Mini-Dock indicator (Status + MIC / STOP / HUD buttons)",
            parameters={},
            handler=tray_launch,
        )
    )

    _FOCUS_PATH = DATA_DIR / "focus_state.json"
    _PROFILES_PATH = DATA_DIR / "workspace_profiles.json"
    _DEFAULT_PROFILES: dict[str, dict[str, Any]] = {
        "coding": {"apps": ["code", "gnome-terminal", "google-chrome"], "description": "Editor + Terminal + Chrome"},
        "study": {"apps": ["google-chrome", "evince"], "description": "Browser + PDF reader"},
        "meeting": {"apps": ["google-chrome"], "description": "Browser + acoustic echo check"},
    }

    async def focus_mode(action: str = "status", minutes: int = 45) -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="FOCUS_MODE", summary="GNOME Do-Not-Disturb is disabled in paired-laptop mode. Use Windows Focus Assist on your laptop.", error="Disabled in laptop mode.")
        act = (action or "status").strip().lower()
        gsettings = shutil.which("gsettings")
        if act in {"on", "enable", "start"}:
            if gsettings:
                await asyncio.to_thread(
                    subprocess.run,
                    [gsettings, "set", "org.gnome.desktop.notifications", "show-banners", "false"],
                    check=False,
                    timeout=4,
                )
            state = {"active": True, "minutes": max(5, min(int(minutes), 240)), "started_at": datetime.now(timezone.utc).isoformat()}
            _FOCUS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _FOCUS_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="FOCUS_MODE", summary=f"Focus / Deep Work mode ON ({state['minutes']} min; desktop banners muted).", data=state)
        if act in {"off", "disable", "stop"}:
            if gsettings:
                await asyncio.to_thread(
                    subprocess.run,
                    [gsettings, "set", "org.gnome.desktop.notifications", "show-banners", "true"],
                    check=False,
                    timeout=4,
                )
            state = {"active": False, "ended_at": datetime.now(timezone.utc).isoformat()}
            _FOCUS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _FOCUS_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="FOCUS_MODE", summary="Focus mode OFF (desktop notification banners restored).", data=state)
        cur = json.loads(_FOCUS_PATH.read_text(encoding="utf-8")) if _FOCUS_PATH.is_file() else {"active": False}
        return ToolResult(ok=True, tool="FOCUS_MODE", summary=f"Focus mode is {'ON' if cur.get('active') else 'OFF'}.", data=cur)

    async def workspace_profile(profile: str = "list", apps: Any = None, urls: Any = None) -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="WORKSPACE_PROFILE", summary="Linux workspace profiles are disabled in paired-laptop mode. Use OPEN_APP / OPEN_URL directly for your laptop.", error="Disabled in laptop mode.")
        profiles = dict(_DEFAULT_PROFILES)
        if _PROFILES_PATH.is_file():
            try:
                custom = json.loads(_PROFILES_PATH.read_text(encoding="utf-8"))
                if isinstance(custom, dict):
                    profiles.update(custom)
            except Exception:
                pass
        key = (profile or "list").strip().lower()
        if key == "list":
            return ToolResult(
                ok=True,
                tool="WORKSPACE_PROFILE",
                summary="Available workspace profiles: " + ", ".join(profiles.keys()),
                data={"profiles": profiles},
            )
        if apps is not None or urls is not None:
            app_list = [str(a).strip() for a in (apps if isinstance(apps, list) else str(apps or "").split(",")) if str(a).strip()]
            url_list = [str(u).strip() for u in (urls if isinstance(urls, list) else str(urls or "").split(",")) if str(u).strip()]
            profiles[key] = {"apps": app_list, "urls": url_list, "description": f"Custom {key} workspace"}
            _PROFILES_PATH.parent.mkdir(parents=True, exist_ok=True)
            _PROFILES_PATH.write_text(json.dumps(profiles, indent=2), encoding="utf-8")
        cfg = profiles.get(key)
        if not cfg:
            return ToolResult(ok=False, tool="WORKSPACE_PROFILE", summary=f"Unknown profile '{key}'. Available: {', '.join(profiles.keys())}", error="Unknown profile.")
        launched: list[str] = []
        for app_bin in cfg.get("apps") or []:
            exe = shutil.which(app_bin)
            if exe:
                subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                launched.append(app_bin)
        opener = shutil.which("xdg-open")
        for u in cfg.get("urls") or []:
            if opener and str(u).startswith(("http://", "https://")):
                subprocess.Popen([opener, u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                launched.append(u)
        return ToolResult(
            ok=True,
            tool="WORKSPACE_PROFILE",
            summary=f"Activated '{key}' workspace profile ({len(launched)} item(s) launched: {', '.join(launched) or 'none found'}).",
            data={"profile": key, "launched": launched},
        )

    registry.register(
        ToolSpec(
            name="FOCUS_MODE",
            category="system",
            description="Toggle Focus / Deep Work mode (mutes or restores desktop notification banners)",
            parameters={"action": "'on', 'off', or 'status'", "minutes": "optional focus duration (default 45)"},
            handler=focus_mode,
        )
    )
    registry.register(
        ToolSpec(
            name="WORKSPACE_PROFILE",
            category="system",
            description="Launch or save a multi-app Workspace Profile (e.g. 'coding', 'study', 'meeting', or 'list')",
            parameters={"profile": "profile name or 'list'", "apps": "optional comma-separated apps to save", "urls": "optional comma-separated URLs"},
            handler=workspace_profile,
        )
    )
