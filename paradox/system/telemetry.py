"""Read-only Linux system telemetry for the HUD and AI context."""

from __future__ import annotations

import platform
import socket
import time
from typing import Any

import psutil


_ONLINE_CACHE: tuple[bool, float] | None = None
_TELEMETRY_CACHE: tuple[dict[str, Any], float] | None = None


def is_online(timeout_sec: float = 1.2, *, max_age_sec: float = 12.0, force: bool = False) -> bool:
    """Lightweight connectivity check with short TTL cache to avoid per-turn network stalls."""
    global _ONLINE_CACHE
    now = time.monotonic()
    if not force and _ONLINE_CACHE is not None and (now - _ONLINE_CACHE[1]) <= max_age_sec:
        return _ONLINE_CACHE[0]
    ok = False
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=timeout_sec):
            ok = True
    except OSError:
        ok = False
    _ONLINE_CACHE = (ok, now)
    return ok


def collect_telemetry() -> dict[str, Any]:
    """Collect current Linux CPU, RAM, Disk, Battery, and Network status and update cache."""
    global _TELEMETRY_CACHE
    cpu_percent = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    battery = psutil.sensors_battery()

    batt_info: dict[str, Any] | None = None
    if battery is not None:
        batt_info = {
            "percent": round(battery.percent, 1),
            "plugged": bool(battery.power_plugged),
            "secs_left": battery.secsleft if battery.secsleft not in (-1, -2) else None,
        }

    net_io = psutil.net_io_counters()
    uptime_sec = int(time.time() - psutil.boot_time())

    snap = {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "cpu_percent": round(cpu_percent, 1),
        "cpu_cores": psutil.cpu_count(logical=True) or 1,
        "ram_percent": round(vm.percent, 1),
        "ram_used_gb": round(vm.used / (1024 ** 3), 2),
        "ram_total_gb": round(vm.total / (1024 ** 3), 2),
        "disk_percent": round(disk.percent, 1),
        "disk_free_gb": round(disk.free / (1024 ** 3), 1),
        "battery": batt_info,
        "online": is_online(),
        "bytes_sent_mb": round(net_io.bytes_sent / (1024 ** 2), 1),
        "bytes_recv_mb": round(net_io.bytes_recv / (1024 ** 2), 1),
        "uptime_sec": uptime_sec,
    }
    _TELEMETRY_CACHE = (snap, time.monotonic())
    return snap


def get_cached_telemetry(max_age_sec: float = 8.0) -> dict[str, Any]:
    """Return recent telemetry snapshot immediately without blocking chat turns."""
    if _TELEMETRY_CACHE is not None and (time.monotonic() - _TELEMETRY_CACHE[1]) <= max_age_sec:
        return _TELEMETRY_CACHE[0]
    return collect_telemetry()


def format_telemetry_summary(tel: dict[str, Any]) -> str:
    """Compact one-line summary injected into PARADOX system context."""
    batt = tel.get("battery")
    batt_str = f", Battery {batt['percent']}% ({'AC' if batt['plugged'] else 'DC'})" if batt else ""
    net_str = "Online" if tel.get("online") else "Offline"
    return (
        f"{tel.get('os')} on {tel.get('hostname')} | "
        f"CPU {tel.get('cpu_percent')}%, "
        f"RAM {tel.get('ram_used_gb')}/{tel.get('ram_total_gb')} GB ({tel.get('ram_percent')}%), "
        f"Disk free {tel.get('disk_free_gb')} GB{batt_str} | Net: {net_str}"
    )
