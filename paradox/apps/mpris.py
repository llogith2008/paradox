"""D-Bus MPRIS2 media player inspection and playback control for Ubuntu."""

from __future__ import annotations

import asyncio
import ast
import re
import shutil
import subprocess
from typing import Any

_ACTION_METHODS = {
    "play": "Play",
    "pause": "Pause",
    "toggle": "PlayPause",
    "playpause": "PlayPause",
    "play_pause": "PlayPause",
    "next": "Next",
    "skip": "Next",
    "previous": "Previous",
    "prev": "Previous",
    "stop": "Stop",
}


def _find_gdbus() -> str | None:
    return shutil.which("gdbus")


def _parse_dbus_names(output: str) -> list[str]:
    names = re.findall(r"org\.mpris\.MediaPlayer2\.[A-Za-z0-9._-]+", output or "")
    return sorted(set(names))


def _extract_mpris_props(bus_name: str, gdbus_bin: str) -> dict[str, Any]:
    res = subprocess.run(
        [
            gdbus_bin,
            "call",
            "--session",
            "--dest",
            bus_name,
            "--object-path",
            "/org/mpris/MediaPlayer2",
            "--method",
            "org.freedesktop.DBus.Properties.GetAll",
            "org.mpris.MediaPlayer2.Player",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    raw = res.stdout or ""
    status_m = re.search(r"'PlaybackStatus':\s*<'([^']+)'>", raw)
    title_m = re.search(r"'xesam:title':\s*<'([^']*)'>", raw)
    artist_m = re.search(r"'xesam:artist':\s*<\[([^\]]*)\]>", raw)

    artists: list[str] = []
    if artist_m:
        try:
            parsed = ast.literal_eval("[" + artist_m.group(1) + "]")
            artists = [str(a) for a in parsed if str(a).strip()]
        except Exception:
            pass

    ident = subprocess.run(
        [
            gdbus_bin,
            "call",
            "--session",
            "--dest",
            bus_name,
            "--object-path",
            "/org/mpris/MediaPlayer2",
            "--method",
            "org.freedesktop.DBus.Properties.Get",
            "org.mpris.MediaPlayer2",
            "Identity",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=4,
    )
    id_m = re.search(r"<'([^']+)'>", ident.stdout or "")
    player_label = id_m.group(1) if id_m else bus_name.replace("org.mpris.MediaPlayer2.", "")

    return {
        "bus_name": bus_name,
        "player": player_label,
        "status": status_m.group(1) if status_m else "Unknown",
        "title": title_m.group(1) if title_m else "",
        "artist": ", ".join(artists),
    }


def _list_players_sync() -> dict[str, Any]:
    gdbus = _find_gdbus()
    if not gdbus:
        return {"ok": False, "error": "gdbus utility is not installed."}
    res = subprocess.run(
        [
            gdbus,
            "call",
            "--session",
            "--dest",
            "org.freedesktop.DBus",
            "--object-path",
            "/org/freedesktop/DBus",
            "--method",
            "org.freedesktop.DBus.ListNames",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or "D-Bus ListNames failed").strip()}

    bus_names = _parse_dbus_names(res.stdout)
    players = [_extract_mpris_props(name, gdbus) for name in bus_names]
    return {"ok": True, "players": players}


async def list_media_players() -> dict[str, Any]:
    """List all active MPRIS2 desktop media players (Spotify, VLC, Chrome, etc.)."""
    return await asyncio.to_thread(_list_players_sync)


async def control_media(action: str = "status", player_query: str = "") -> dict[str, Any]:
    """Inspect status or send Play/Pause/Next/Previous/Stop to an MPRIS2 media player."""
    act = action.strip().lower()
    listed = await list_media_players()
    if not listed.get("ok"):
        return listed
    players: list[dict[str, Any]] = listed.get("players") or []
    if not players:
        return {"ok": False, "error": "No active MPRIS2 media player found (open Spotify, VLC, or play browser media)."}

    if act == "status":
        return {"ok": True, "players": players}

    method = _ACTION_METHODS.get(act)
    if not method:
        return {"ok": False, "error": f"Unsupported media action '{action}'. Use: status, play, pause, toggle, next, previous, stop."}

    q = player_query.strip().lower()
    target = next((p for p in players if q and (q in p["player"].lower() or q in p["bus_name"].lower())), None)
    if target is None:
        if q:
            return {"ok": False, "error": f"No active player matching '{player_query}'."}
        target = next((p for p in players if p["status"] == "Playing"), players[0])

    gdbus = _find_gdbus()
    assert gdbus is not None
    res = await asyncio.to_thread(
        subprocess.run,
        [
            gdbus,
            "call",
            "--session",
            "--dest",
            target["bus_name"],
            "--object-path",
            "/org/mpris/MediaPlayer2",
            "--method",
            f"org.mpris.MediaPlayer2.Player.{method}",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or f"MPRIS {method} failed").strip()}

    return {"ok": True, "action": method, "player": target["player"], "bus_name": target["bus_name"]}
