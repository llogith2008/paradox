"""Phase 4 Optional Android Device Bridge via official ADB (USB / Wireless debugging)."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from paradox.config import PHONE_DIR
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_ANDROID_APPS = {
    "youtube": "com.google.android.youtube",
    "chrome": "com.android.chrome",
    "whatsapp": "com.whatsapp",
    "camera": "com.android.camera",
    "settings": "com.android.settings",
    "spotify": "com.spotify.music",
}


def _find_adb() -> str | None:
    return shutil.which("adb")


def _parse_adb_devices(output: str) -> list[dict[str, str]]:
    devices: list[dict[str, str]] = []
    for line in output.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            serial, state = parts[0], parts[1]
            model_m = re.search(r"model:(\S+)", line)
            devices.append(
                {
                    "serial": serial,
                    "state": state,
                    "model": model_m.group(1) if model_m else "Android",
                }
            )
    return devices


def poll_phone_notifications_sync(limit: int = 8) -> dict[str, Any]:
    """Read current Android notifications via ADB if an authorized phone is connected."""
    adb = _find_adb()
    if not adb:
        return {"ok": False, "lines": [], "error": "adb missing."}
    res_dev = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, check=False, timeout=6)
    ready = [d for d in _parse_adb_devices(res_dev.stdout) if d["state"] == "device"]
    if not ready:
        return {"ok": False, "lines": [], "error": "No authorized phone connected."}
    serial = ready[0]["serial"]
    res = subprocess.run(
        [adb, "-s", serial, "shell", "dumpsys", "notification", "--noredact"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    lines = [
        ln.strip()
        for ln in (res.stdout or "").splitlines()
        if "android.title=" in ln or "android.text=" in ln
    ][: max(2, min(int(limit) * 2, 24))]
    return {"ok": True, "serial": serial, "lines": lines}


def register_phone_tools(registry: ToolRegistry, phone_dir: Path = PHONE_DIR) -> None:
    """Register PHONE_LIST, PHONE_SCREENSHOT, and PHONE_OPEN_APP."""

    def _list_authorized_devices() -> tuple[list[dict[str, str]], str | None]:
        adb = _find_adb()
        if not adb:
            return [], "ADB is not installed. Install with: sudo apt install android-tools-adb"
        res = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, check=False, timeout=8)
        if res.returncode != 0:
            return [], res.stderr.strip() or "adb devices failed."
        devs = _parse_adb_devices(res.stdout)
        ready = [d for d in devs if d["state"] == "device"]
        if not ready:
            if devs:
                return [], "Android device detected but not authorized yet — tap 'Allow USB debugging' on your phone."
            return [], "No USB/Wireless ADB Android device connected."
        return ready, None

    async def phone_list() -> ToolResult:
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_LIST", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        enriched: list[dict[str, Any]] = []
        for d in devs:
            batt = await asyncio.to_thread(
                subprocess.run,
                [adb, "-s", d["serial"], "shell", "dumpsys", "battery"],
                capture_output=True,
                text=True,
                check=False,
                timeout=6,
            )
            lvl = re.search(r"level:\s*(\d+)", batt.stdout or "")
            enriched.append({**d, "battery_percent": int(lvl.group(1)) if lvl else None})
        names = ", ".join(f"{d['model']} ({d['serial']})" for d in enriched)
        return ToolResult(ok=True, tool="PHONE_LIST", summary=f"Connected Android device(s): {names}", data={"devices": enriched})

    async def phone_screenshot(device_id: str = "") -> ToolResult:
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_SCREENSHOT", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        res = await asyncio.to_thread(
            subprocess.run,
            [adb, "-s", serial, "exec-out", "screencap", "-p"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if res.returncode != 0 or not res.stdout.startswith(b"\x89PNG"):
            return ToolResult(ok=False, tool="PHONE_SCREENSHOT", summary="Failed capturing phone screenshot via ADB.", error="screencap failed.")
        phone_dir.mkdir(parents=True, exist_ok=True)
        fname = f"phone_{time.strftime('%Y%m%d_%H%M%S')}.png"
        out_path = phone_dir / fname
        out_path.write_bytes(res.stdout)
        return ToolResult(
            ok=True,
            tool="PHONE_SCREENSHOT",
            summary=f"Captured screenshot from phone {serial}.",
            data={"serial": serial, "path": str(out_path), "filename": fname, "artifact_url": f"/api/vision/artifact/phone/{fname}"},
        )

    async def phone_open_app(app_or_url: str, device_id: str = "all") -> ToolResult:
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_OPEN_APP", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        targets = devs if device_id.strip().lower() in {"", "all"} else [d for d in devs if d["serial"] == device_id.strip()]
        if not targets:
            return ToolResult(ok=False, tool="PHONE_OPEN_APP", summary=f"Device '{device_id}' not found.", error="Device missing.")

        q = app_or_url.strip()
        is_url = q.startswith(("http://", "https://"))
        pkg = _ANDROID_APPS.get(q.lower(), q if "." in q and not is_url else "")

        launched: list[str] = []
        for d in targets:
            if is_url:
                cmd = [adb, "-s", d["serial"], "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", q]
            elif pkg:
                cmd = [adb, "-s", d["serial"], "shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"]
            else:
                yt_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
                cmd = [adb, "-s", d["serial"], "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", yt_url]
            res = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, check=False, timeout=8)
            if res.returncode == 0:
                launched.append(d["serial"])

        if not launched:
            return ToolResult(ok=False, tool="PHONE_OPEN_APP", summary=f"Could not launch '{app_or_url}' on connected device(s).", error="ADB launch failed.")
        return ToolResult(ok=True, tool="PHONE_OPEN_APP", summary=f"Launched '{app_or_url}' on {len(launched)} Android device(s).", data={"devices": launched})

    async def phone_tap(x: int | None = None, y: int | None = None, text: str = "", device_id: str = "", _confirmed: bool = False) -> ToolResult:
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="PHONE_TAP",
                summary="Confirmation required before sending tap/text input to Android phone.",
                requires_confirmation=True,
                confirmation_prompt=f"Send input to phone ({f'tap {x},{y}' if x is not None and y is not None else f'type {text[:40]}'})?",
            )
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_TAP", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        cmds: list[list[str]] = []
        if x is not None and y is not None:
            cmds.append([adb, "-s", serial, "shell", "input", "tap", str(int(x)), str(int(y))])
        if text.strip():
            safe_txt = text.strip().replace(" ", "%s")
            cmds.append([adb, "-s", serial, "shell", "input", "text", safe_txt])
        if not cmds:
            return ToolResult(ok=False, tool="PHONE_TAP", summary="Provide x,y coordinates or text.", error="No input.")
        for c in cmds:
            res = await asyncio.to_thread(subprocess.run, c, capture_output=True, text=True, check=False, timeout=8)
            if res.returncode != 0:
                return ToolResult(ok=False, tool="PHONE_TAP", summary=f"ADB input failed: {res.stderr.strip()}", error=res.stderr.strip())
        return ToolResult(ok=True, tool="PHONE_TAP", summary=f"Executed phone input on {serial}.", data={"serial": serial})

    async def phone_notifications(device_id: str = "", limit: int = 8) -> ToolResult:
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_NOTIFICATIONS", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        res = await asyncio.to_thread(
            subprocess.run,
            [adb, "-s", serial, "shell", "dumpsys", "notification", "--noredact"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        lines = [
            ln.strip()
            for ln in (res.stdout or "").splitlines()
            if "android.title=" in ln or "android.text=" in ln
        ][: max(2, min(int(limit) * 2, 24))]
        return ToolResult(
            ok=True,
            tool="PHONE_NOTIFICATIONS",
            summary=f"Read {len(lines)} notification line(s) from {serial}." + ("\n" + "\n".join(lines[:10]) if lines else ""),
            data={"serial": serial, "lines": lines},
        )

    async def phone_type(text: str, device_id: str = "") -> ToolResult:
        if not text:
            return ToolResult(ok=False, tool="PHONE_TYPE", summary="text is required.", error="Empty text.")
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_TYPE", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        escaped = text.replace(" ", "%s").replace("'", "\\'")
        await asyncio.to_thread(subprocess.run, [adb, "-s", serial, "shell", "input", "text", escaped], check=False, timeout=8)
        return ToolResult(ok=True, tool="PHONE_TYPE", summary=f"Typed {len(text)} char(s) on phone {serial}.")

    async def phone_swipe(x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300, device_id: str = "") -> ToolResult:
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_SWIPE", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        dur = max(100, min(int(duration_ms), 2000))
        await asyncio.to_thread(subprocess.run, [adb, "-s", serial, "shell", "input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(dur)], check=False, timeout=8)
        return ToolResult(ok=True, tool="PHONE_SWIPE", summary=f"Swiped ({x1},{y1}) -> ({x2},{y2}) on {serial}.")

    async def phone_key(key: str, device_id: str = "") -> ToolResult:
        key_map = {"home": "3", "back": "4", "call": "5", "endcall": "6", "volume_up": "24", "volume_down": "25", "power": "26", "enter": "66", "recents": "187"}
        code = key_map.get((key or "").strip().lower())
        if not code:
            return ToolResult(ok=False, tool="PHONE_KEY", summary=f"Unsupported key '{key}'. Use: {', '.join(key_map)}.", error="Invalid key.")
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_KEY", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        await asyncio.to_thread(subprocess.run, [adb, "-s", serial, "shell", "input", "keyevent", code], check=False, timeout=6)
        return ToolResult(ok=True, tool="PHONE_KEY", summary=f"Pressed '{key}' on {serial}.")

    async def phone_call(number: str, device_id: str = "", _confirmed: bool = False) -> ToolResult:
        clean = re.sub(r"[^0-9+*#]", "", (number or "").strip())
        if not clean:
            return ToolResult(ok=False, tool="PHONE_CALL", summary="Valid phone number is required.", error="Invalid number.")
        if not _confirmed:
            return ToolResult(ok=False, tool="PHONE_CALL", summary=f"Confirmation required before calling {clean}.", requires_confirmation=True, confirmation_prompt=f"Dial {clean} on your connected Android phone?")
        devs, err = await asyncio.to_thread(_list_authorized_devices)
        if err:
            return ToolResult(ok=False, tool="PHONE_CALL", summary=err, error=err)
        adb = _find_adb()
        assert adb is not None
        serial = device_id.strip() or devs[0]["serial"]
        await asyncio.to_thread(subprocess.run, [adb, "-s", serial, "shell", "am", "start", "-a", "android.intent.action.CALL", "-d", f"tel:{clean}"], check=False, timeout=8)
        return ToolResult(ok=True, tool="PHONE_CALL", summary=f"Dialing {clean} on {serial}.")

    registry.register(
        ToolSpec(
            name="PHONE_LIST",
            category="phone",
            description="List authorized USB/Wi-Fi ADB Android phones and battery levels",
            parameters={},
            handler=phone_list,
        )
    )
    registry.register(
        ToolSpec(
            name="PHONE_SCREENSHOT",
            category="phone",
            description="Capture a screenshot from an authorized Android device via ADB",
            parameters={"device_id": "optional ADB serial (defaults to first device)"},
            handler=phone_screenshot,
        )
    )
    registry.register(
        ToolSpec(
            name="PHONE_OPEN_APP",
            category="phone",
            description="Open an app or URL on one or all authorized Android phones via ADB",
            parameters={"app_or_url": "app name (youtube, chrome, whatsapp, settings), package name, or URL", "device_id": "optional serial or 'all'"},
            required_params=("app_or_url",),
            handler=phone_open_app,
        )
    )
    registry.register(
        ToolSpec(
            name="PHONE_TAP",
            category="phone",
            description="Tap screen coordinates or type text on an authorized Android phone via ADB (confirmation-gated)",
            parameters={"x": "optional tap x pixel", "y": "optional tap y pixel", "text": "optional text to type", "device_id": "optional serial"},
            requires_confirmation=True,
            handler=phone_tap,
        )
    )
    registry.register(
        ToolSpec(
            name="PHONE_NOTIFICATIONS",
            category="phone",
            description="Read recent Android phone notifications via ADB",
            parameters={"device_id": "optional ADB serial", "limit": "max notifications (default 8)"},
            handler=phone_notifications,
        )
    )
    registry.register(ToolSpec(name="PHONE_TYPE", category="phone", description="Type text into the active input field on a connected Android phone", parameters={"text": "text to type", "device_id": "optional ADB serial"}, required_params=("text",), handler=phone_type))
    registry.register(ToolSpec(name="PHONE_SWIPE", category="phone", description="Swipe or scroll on a connected Android phone screen", parameters={"x1": "start x", "y1": "start y", "x2": "end x", "y2": "end y", "duration_ms": "swipe ms (default 300)", "device_id": "optional ADB serial"}, required_params=("x1", "y1", "x2", "y2"), handler=phone_swipe))
    registry.register(ToolSpec(name="PHONE_KEY", category="phone", description="Press Android navigation/hardware keys (home, back, recents, enter, volume_up, volume_down, power)", parameters={"key": "key name", "device_id": "optional ADB serial"}, required_params=("key",), handler=phone_key))
    registry.register(ToolSpec(name="PHONE_CALL", category="phone", description="Dial a phone number on a connected Android phone (confirmation-gated)", parameters={"number": "phone number", "device_id": "optional ADB serial"}, required_params=("number",), requires_confirmation=True, handler=phone_call))
