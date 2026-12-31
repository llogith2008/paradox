"""Encrypted remote desktop node session manager (pnp/1 over /ws/node)."""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from paradox.server.node_crypto import (
    MSG_AUDIO,
    MSG_DELTA,
    MSG_JSON,
    PnpProtocolError,
    SessionCipher,
    decode_audio_payload,
    decode_delta_payload,
    encode_audio_payload,
)
from paradox.tools.safety_probe import DEFAULT_SAFETY_PROBE, SafetyProbe

logger = logging.getLogger(__name__)

_ACTION_TO_TOOL: dict[str, str] = {
    "run_command": "RUN_COMMAND",
    "exec": "CODE_EXEC",
    "type_text": "TYPE_TEXT",
    "press_key": "PRESS_KEY",
    "write_file": "WRITE_FILE",
    "read_file": "READ_FILE",
    "list_dir": "LIST_DIR",
    "open_app": "OPEN_APP",
    "screenshot": "SCREENSHOT",
    "click": "CLICK_SCREEN",
    "click_ui": "CLICK_UI",
    "move_mouse": "MOVE_MOUSE",
    "drag_mouse": "DRAG_MOUSE",
    "draw_path": "DRAW_PATH",
    "scroll": "SCROLL",
    "clipboard_get": "CLIPBOARD_GET",
    "clipboard_set": "CLIPBOARD_SET",
    "list_windows": "LIST_WINDOWS",
    "focus_window": "SWITCH_WINDOW",
    "inspect_ui": "INSPECT_UI",
    "list_apps": "DISCOVER_APPS",
    "batch_actions": "BATCH_INPUT",
    "terminal_exec": "RUN_TERMINAL",
    "terminal_list": "TERMINAL_LIST",
    "terminal_close": "TERMINAL_CLOSE",
}

HEARTBEAT_MS = 15_000

_KEY_ALIASES: dict[str, str] = {
    "cmd": "win",
    "command": "win",
    "super": "win",
    "meta": "win",
    "win_l": "win",
    "lwin": "win",
    "control": "ctrl",
    "control_l": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "return": "enter",
    "escape": "esc",
    "bksp": "backspace",
    "del": "delete",
    "pgup": "pageup",
    "pgdn": "pagedown",
}

_WINDOWS_APP_LAUNCH: dict[str, tuple[str, ...]] = {
    "chrome": ("open", "chrome.exe"),
    "chromium": ("open", "chrome.exe"),
    "google chrome": ("open", "chrome.exe"),
    "edge": ("open", "msedge.exe"),
    "msedge": ("open", "msedge.exe"),
    "microsoft edge": ("open", "msedge.exe"),
    "firefox": ("open", "firefox.exe"),
    "brave": ("open", "brave.exe"),
    "whatsapp": ("ps_uri", "whatsapp:"),
    "files": ("open", "explorer.exe"),
    "file manager": ("open", "explorer.exe"),
    "explorer": ("open", "explorer.exe"),
    "file explorer": ("open", "explorer.exe"),
    "notepad": ("open", "notepad.exe"),
    "calc": ("open", "calc.exe"),
    "calculator": ("open", "calc.exe"),
    "cmd": ("open", "cmd.exe"),
    "command prompt": ("open", "cmd.exe"),
    "terminal": ("ps_app", "wt"),
    "powershell": ("open", "powershell.exe"),
    "vscode": ("ps_app", "code"),
    "vs code": ("ps_app", "code"),
    "code": ("ps_app", "code"),
    "spotify": ("ps_uri", "spotify:"),
    "settings": ("ps_uri", "ms-settings:"),
    "paint": ("open", "mspaint.exe"),
    "mspaint": ("open", "mspaint.exe"),
    "ms paint": ("open", "mspaint.exe"),
    "paint.exe": ("open", "mspaint.exe"),
    "winword": ("open", "winword.exe"),
    "excel": ("open", "excel.exe"),
    "powerpnt": ("open", "powerpnt.exe"),
    "snipping tool": ("ps_uri", "ms-screenclip:"),
    "task manager": ("open", "taskmgr.exe"),
}

_WINDOWS_FOCUS_TITLES: dict[str, str] = {
    "mspaint": "Paint",
    "ms paint": "Paint",
    "paint.exe": "Paint",
    "msedge": "Edge",
    "microsoft edge": "Edge",
    "google chrome": "Chrome",
    "winword": "Word",
    "excel": "Excel",
    "powerpnt": "PowerPoint",
    "calc": "Calculator",
    "files": "File Explorer",
    "file manager": "File Explorer",
    "explorer": "File Explorer",
    "cmd": "Command Prompt",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
}

_COMPOUND_OPEN_RE = re.compile(
    r"\b(?:and\s+(?:send|search|open|type|click|play|message|close|write|navigate|go\s+to))\b",
    re.IGNORECASE,
)

_WINDOWS_SETTINGS_URIS: dict[str, str] = {
    "sound": "ms-settings:sound",
    "audio": "ms-settings:sound",
    "volume": "ms-settings:sound",
    "display": "ms-settings:display",
    "screen": "ms-settings:display",
    "monitor": "ms-settings:display",
    "network": "ms-settings:network",
    "wifi": "ms-settings:network-wifi",
    "wi-fi": "ms-settings:network-wifi",
    "bluetooth": "ms-settings:bluetooth",
    "power": "ms-settings:powersleep",
    "battery": "ms-settings:batterysaver",
    "privacy": "ms-settings:privacy",
    "keyboard": "ms-settings:typing",
    "mouse": "ms-settings:mousetouchpad",
    "system": "ms-settings:about",
    "about": "ms-settings:about",
}


def _normalize_key_chord(raw: str) -> str:
    parts = [p.strip() for p in str(raw or "").split("+") if p.strip()]
    out = [_KEY_ALIASES.get(p.lower(), p.lower()) for p in parts]
    return "+".join(out)


def _normalize_node_action_args(action: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    clean_action = (action or "").strip().lower()
    clean_args = dict(args or {})
    if clean_action == "click":
        btn = str(clean_args.get("button") or "left").strip().lower()
        if btn == "double":
            clean_args["button"] = "left"
            clean_args["double"] = True
        elif btn not in {"left", "right", "middle"}:
            clean_args["button"] = "left"
    elif clean_action == "press_key":
        raw_k = clean_args.get("chord") or clean_args.get("key") or clean_args.get("keys") or ""
        norm_k = _normalize_key_chord(str(raw_k))
        if norm_k:
            clean_args["keys"] = norm_k
            clean_args["chord"] = norm_k
    elif clean_action == "scroll":
        amt = clean_args.get("amount")
        if amt is None:
            amt = clean_args.get("steps", clean_args.get("clicks", 3))
        try:
            clean_args["amount"] = max(1, min(100, int(amt)))
        except (TypeError, ValueError):
            clean_args["amount"] = 3
        direction = str(clean_args.get("direction") or clean_args.get("dir") or "down").strip().lower()
        if direction not in {"up", "down", "left", "right"}:
            direction = "down"
        clean_args["direction"] = direction
    return clean_action, clean_args


def _ps_single_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _is_safe_http_url(raw: str) -> bool:
    s = (raw or "").strip()
    return s.startswith(("http://", "https://")) and not any(
        c.isspace() or ord(c) < 32 or c in "\"'&|;^%<>`" for c in s
    )


def _check_command_ok(res: dict[str, Any]) -> dict[str, Any]:
    """Convert run_command results with non-zero exit_code or timed_out=True into ok=False."""
    if not res.get("ok"):
        return res
    data = res.get("data")
    if not isinstance(data, dict):
        return res
    timed_out = bool(data.get("timed_out", False))
    exit_code = data.get("exit_code")
    nonzero_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
    if not timed_out and not nonzero_exit:
        return res
    stderr = str(data.get("stderr") or "").strip()
    stdout = str(data.get("stdout") or "").strip()
    if timed_out:
        err_msg = stderr or "Remote command timed out."
    elif stderr:
        err_msg = stderr
    elif stdout:
        err_msg = f"Command exited with code {exit_code}: {stdout[:240]}"
    else:
        err_msg = f"Command exited with code {exit_code}."
    return {**res, "ok": False, "error": err_msg}


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class NodeSession:
    """State for one authenticated encrypted desktop node connection."""

    device_id: str
    session_id: str
    cipher: SessionCipher
    ws: Any
    metadata: dict[str, Any] = field(default_factory=dict)
    connected_at: float = field(default_factory=time.time)
    last_seen_ms: int = field(default_factory=_now_ms)
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    last_delta: dict[str, Any] | None = None
    last_full_frame_bytes: bytes = b""
    last_full_frame_width: int = 0
    last_full_frame_height: int = 0
    last_full_frame_ts: float = 0.0
    _registered: bool = False
    _audio_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    stats: dict[str, Any] = field(
        default_factory=lambda: {
            "rx_frames": 0,
            "tx_frames": 0,
            "deltas": 0,
            "audio_rx": 0,
            "audio_tx": 0,
            "rpc_calls": 0,
            "rpc_errors": 0,
            "barge_ins": 0,
        }
    )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "session_id": self.session_id,
            "metadata": dict(self.metadata),
            "connected_at": self.connected_at,
            "last_seen_ms": self.last_seen_ms,
            "pending_rpcs": len(self.pending),
            "last_delta": dict(self.last_delta) if self.last_delta else None,
            "stats": dict(self.stats),
        }


class NodeBridgeManager:
    """Tracks encrypted pnp/1 sessions, routes RPC calls with SafetyProbe gating, and handles barge-in."""

    def __init__(
        self,
        *,
        safety_probe: SafetyProbe | None = None,
        duplex: Any | None = None,
        hub: Any | None = None,
        auth_store: Any | None = None,
        auto_target_on_connect: bool = True,
        audio_handler: Callable[[NodeSession, dict[str, Any], bytes], Awaitable[None]] | None = None,
    ) -> None:
        self.safety_probe = safety_probe if safety_probe is not None else DEFAULT_SAFETY_PROBE
        self.duplex = duplex
        self.hub = hub
        self.auth_store = auth_store
        self.auto_target_on_connect = bool(auto_target_on_connect)
        self.audio_handler = audio_handler
        self.default_target: str = "cloud"
        self._explicit_cloud: bool = False
        self._sessions: dict[str, NodeSession] = {}

    async def _broadcast(self, event: str, payload: dict[str, Any]) -> None:
        if self.hub is None:
            return
        try:
            await self.hub.broadcast(event, payload)
        except Exception:
            pass

    async def _send_json(self, session: NodeSession, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        packet = session.cipher.encrypt(MSG_JSON, raw)
        await session.ws.send_bytes(packet)
        session.stats["tx_frames"] += 1

    async def send_json_message(self, payload: dict[str, Any], device_id: str | None = None) -> bool:
        """Best-effort send of an encrypted MSG_JSON control/UI frame to the active node."""
        session = self.get_session(device_id)
        if session is None:
            return False
        try:
            await self._send_json(session, payload)
            return True
        except Exception as exc:
            logger.debug("send_json_message failed for %s: %s", session.device_id, exc)
            return False

    async def send_overlay_cursor(
        self,
        x: int,
        y: int,
        label: str = "",
        action: str = "move",
        duration_ms: int = 900,
        device_id: str | None = None,
    ) -> bool:
        """Signal the desktop companion floating cursor overlay over encrypted MSG_JSON."""
        payload = {
            "type": "overlay_cursor",
            "x": int(x),
            "y": int(y),
            "label": str(label or "")[:80],
            "action": str(action or "move")[:32],
            "duration_ms": max(100, min(10_000, int(duration_ms))),
        }
        return await self.send_json_message(payload, device_id=device_id)

    async def send_window_visibility(
        self,
        visible: bool,
        reason: str = "",
        device_id: str | None = None,
    ) -> bool:
        """Signal the desktop companion window to auto-hide/restore during screen capture."""
        payload = {
            "type": "window_visibility",
            "visible": bool(visible),
            "reason": str(reason or "")[:80],
        }
        return await self.send_json_message(payload, device_id=device_id)

    async def send_audio(
        self,
        audio_bytes: bytes,
        meta: dict[str, Any],
        device_id: str | None = None,
    ) -> bool:
        """Encrypt and send a MSG_AUDIO frame to the paired node."""
        session = self.get_session(device_id)
        if session is None:
            return False
        payload = encode_audio_payload(meta, audio_bytes)
        packet = session.cipher.encrypt(MSG_AUDIO, payload)
        await session.ws.send_bytes(packet)
        session.stats["tx_frames"] += 1
        session.stats["audio_tx"] += 1
        return True

    def get_session(self, device_id: str | None = None) -> NodeSession | None:
        target = device_id or self.default_target
        if not target or target == "cloud":
            return None
        return self._sessions.get(target)

    def is_remote_target_active(self) -> bool:
        return self.default_target != "cloud" and self.default_target in self._sessions

    def has_paired_laptop(self) -> bool:
        if self.auth_store is None or not hasattr(self.auth_store, "list_devices"):
            return False
        try:
            return any(not d.get("revoked") for d in self.auth_store.list_devices())
        except Exception:
            return False

    def should_use_laptop(self) -> bool:
        """True whenever desktop/user actions belong to the paired laptop instead of the cloud VM."""
        if self.is_remote_target_active():
            return True
        if self._explicit_cloud:
            return False
        return self.default_target != "cloud" or self.has_paired_laptop()

    def laptop_unavailable_error(self) -> str:
        return (
            "Your paired laptop is not connected right now (waiting for the desktop companion on /ws/node). "
            "Refusing to run desktop actions on the cloud VM."
        )

    def active_device_os(self, device_id: str | None = None) -> str:
        sess = self.get_session(device_id)
        if sess is None:
            return ""
        return str(sess.metadata.get("os") or "").strip().lower()

    def active_laptop_summary(self) -> str:
        """Describe the cloud-brain / local-laptop execution target for AI context."""
        sess = self.get_session()
        if sess is None:
            if self._sessions:
                sess = next(iter(self._sessions.values()))
        if sess is None:
            return (
                "Architecture: Cloud Brain + Paired Laptop Body (E2EE pnp/1) | "
                "Laptop status: DISCONNECTED (waiting for desktop companion on /ws/node). "
                "Do NOT execute user desktop/app/input/file actions on the cloud VM."
            )
        meta = sess.metadata or {}
        name = str(meta.get("device_name") or sess.device_id)
        os_name = str(meta.get("os") or "unknown")
        arch = str(meta.get("arch") or "")
        w = int(meta.get("screen_width") or 0)
        h = int(meta.get("screen_height") or 0)
        res_str = f", {w}x{h}" if w > 0 and h > 0 else ""
        arch_str = f" {arch}" if arch else ""
        return (
            f"Architecture: Cloud Brain + Paired Laptop Body (E2EE pnp/1) | "
            f"Target laptop: {name} ({os_name}{arch_str}{res_str}) [CONNECTED] | "
            f"ALL cursor, keyboard, scroll, screen, app, URL, clipboard, and file actions run on {name} — NEVER on the cloud VM."
        )

    async def screenshot_bytes(
        self,
        device_id: str | None = None,
        *,
        timeout_s: float = 15.0,
        prefer_cached: bool = False,
        max_age_sec: float = 1.5,
    ) -> tuple[bool, bytes, int, int, str, str | None]:
        """Capture a live JPEG screenshot from the active paired laptop node (or fresh live-stream cache)."""
        if prefer_cached:
            sess = self.get_session(device_id)
            if (
                sess is not None
                and sess.last_full_frame_bytes
                and (time.monotonic() - sess.last_full_frame_ts) <= max_age_sec
            ):
                return (
                    True,
                    sess.last_full_frame_bytes,
                    sess.last_full_frame_width,
                    sess.last_full_frame_height,
                    f"live_stream:{sess.device_id}",
                    None,
                )
        res = await self.call_tool(device_id, "screenshot", {}, timeout_s=timeout_s)
        if not res.get("ok"):
            return False, b"", 0, 0, "", str(res.get("error") or "Remote screenshot failed.")
        data = res.get("data") or {}
        b64 = str(data.get("jpeg_b64") or "")
        if not b64:
            return False, b"", 0, 0, "", "Remote laptop returned empty screenshot payload."
        try:
            raw = base64.b64decode(b64)
        except Exception as exc:
            return False, b"", 0, 0, "", f"Invalid screenshot encoding from laptop: {exc}"
        return (
            True,
            raw,
            int(data.get("width") or 0),
            int(data.get("height") or 0),
            str(data.get("source") or f"node:{res.get('device_id', '')}"),
            None,
        )

    async def _best_effort_focus_after_launch(
        self,
        device_id: str | None,
        app_query: str,
        *,
        timeout_s: float = 2.5,
    ) -> bool:
        """Poll focus_window briefly after launching an app; never fails a successful launch."""
        raw_q = re.sub(r"\.exe$", "", (app_query or "").strip(), flags=re.IGNORECASE)
        if not raw_q:
            return False
        focus_query = _WINDOWS_FOCUS_TITLES.get(app_query.strip().lower(), raw_q)
        deadline = time.monotonic() + max(0.3, float(timeout_s))
        attempts = 0
        # Give UWP / WinUI3 apps (e.g. Windows 11 Paint) time to create a top-level window before polling.
        await asyncio.sleep(0.45)
        while attempts < 5 and time.monotonic() < deadline:
            attempts += 1
            remaining = max(0.5, min(1.0, deadline - time.monotonic()))
            try:
                res = await self.call_tool(
                    device_id,
                    "focus_window",
                    {"query": focus_query},
                    timeout_s=remaining,
                )
            except Exception:
                return False
            if res.get("ok"):
                return True
            err_l = str(res.get("error") or "").lower()
            if any(
                tok in err_l
                for tok in (
                    "unsupported",
                    "unknown action",
                    "not implemented",
                    "not connected",
                    "no remote node",
                    "cancelled",
                )
            ):
                return False
            await asyncio.sleep(0.45)
        return False

    async def _fuzzy_open_via_list_apps(
        self,
        device_id: str | None,
        query: str,
    ) -> dict[str, Any] | None:
        """Try node list_apps fuzzy match once for single app names (never compound sentences)."""
        if not query or _COMPOUND_OPEN_RE.search(query):
            return None
        try:
            res = await self.call_tool(device_id, "list_apps", {"query": query}, timeout_s=5.0)
        except Exception:
            return None
        if not res.get("ok"):
            return None
        data = res.get("data")
        raw_apps: list[Any] = []
        if isinstance(data, dict) and isinstance(data.get("apps"), list):
            raw_apps = data["apps"]
        elif isinstance(data, list):
            raw_apps = data
        if not raw_apps:
            return None
        q_low = query.strip().lower()
        best_score = 0.0
        best_target = ""
        for item in raw_apps:
            if isinstance(item, str):
                name = item.strip()
                target = name
            elif isinstance(item, dict):
                name = str(item.get("name") or item.get("title") or "").strip()
                target = str(item.get("target") or item.get("exe") or item.get("path") or name).strip()
            else:
                continue
            if not name or not target:
                continue
            n_low = name.lower()
            if q_low == n_low:
                score = 1.0
            elif n_low.startswith(q_low):
                score = 0.9
            elif q_low in n_low:
                score = 0.8
            else:
                score = difflib.SequenceMatcher(None, q_low, n_low).ratio()
            if score > best_score:
                best_score = score
                best_target = target
        if best_score < 0.72 or not best_target:
            return None
        opened = await self.call_tool(device_id, "open_app", {"target": best_target})
        return opened if opened.get("ok") else None

    async def open_target_on_node(
        self,
        app_or_url: str,
        target: str = "",
        *,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Open a URL, settings panel, or friendly app name on the paired laptop."""
        clean_app = (app_or_url or "").strip()
        clean_target = (target or "").strip()
        if not clean_app and not clean_target:
            return {"ok": False, "error": "App name or URL is required."}

        # Direct HTTP(S) URL open works natively via open_app on both Windows and Linux nodes.
        if _is_safe_http_url(clean_app) and not clean_target:
            return await self.call_tool(device_id, "open_app", {"target": clean_app})

        dev_os = self.active_device_os(device_id)
        low_app = clean_app.lower()

        if dev_os == "windows":
            if clean_target and _is_safe_http_url(clean_target) and low_app in {
                "chrome", "chromium", "google chrome", "edge", "msedge", "microsoft edge", "firefox", "brave", "browser", "default browser",
            }:
                exe_hint = {
                    "chrome": "chrome.exe",
                    "chromium": "chrome.exe",
                    "google chrome": "chrome.exe",
                    "edge": "msedge.exe",
                    "msedge": "msedge.exe",
                    "microsoft edge": "msedge.exe",
                    "firefox": "firefox.exe",
                    "brave": "brave.exe",
                }.get(low_app)
                if exe_hint:
                    ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(exe_hint)} -ArgumentList {_ps_single_quote(clean_target)}\""
                    r = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                    if r.get("ok"):
                        await self._best_effort_focus_after_launch(device_id, clean_app)
                        return r
                r_url = await self.call_tool(device_id, "open_app", {"target": clean_target})
                if r_url.get("ok"):
                    await self._best_effort_focus_after_launch(device_id, clean_app)
                return r_url

            if low_app == "settings" and clean_target:
                uri = _WINDOWS_SETTINGS_URIS.get(clean_target.lower(), "ms-settings:")
                ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(uri)}\""
                r_set = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                if r_set.get("ok"):
                    await self._best_effort_focus_after_launch(device_id, "Settings")
                return r_set

            spec = _WINDOWS_APP_LAUNCH.get(low_app)
            if spec is not None:
                mode, val = spec
                if mode == "open" and not clean_target:
                    r = await self.call_tool(device_id, "open_app", {"target": val})
                    if r.get("ok"):
                        await self._best_effort_focus_after_launch(device_id, clean_app)
                        return r
                    # Fall back to PowerShell Start-Process (finds App Paths like chrome.exe/msedge.exe!)
                    ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(val)}\""
                    r_ps = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                    if r_ps.get("ok"):
                        await self._best_effort_focus_after_launch(device_id, clean_app)
                    return r_ps
                if mode == "ps_uri":
                    ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(val)}\""
                    r_uri = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                    if r_uri.get("ok") and val != "ms-screenclip:":
                        await self._best_effort_focus_after_launch(device_id, clean_app)
                    return r_uri
                if mode == "ps_app":
                    ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(val)}\""
                    r_app = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                    if r_app.get("ok"):
                        await self._best_effort_focus_after_launch(device_id, clean_app)
                        return r_app
                    return r_app
                if clean_target and not any(c in clean_target for c in "\r\n\0"):
                    ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(val)} -ArgumentList {_ps_single_quote(clean_target)}\""
                    r_arg = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                    if r_arg.get("ok"):
                        await self._best_effort_focus_after_launch(device_id, clean_app)
                    return r_arg

            # Generic Windows app fallback: open_app -> Start-Process (checked exit_code) -> list_apps fuzzy.
            r = await self.call_tool(device_id, "open_app", {"target": clean_app})
            if r.get("ok"):
                await self._best_effort_focus_after_launch(device_id, clean_app)
                return r
            last_err = r
            if re.fullmatch(r"[A-Za-z0-9._ -]{1,48}", clean_app):
                ps = f"powershell -NoProfile -Command \"Start-Process {_ps_single_quote(clean_app)}\""
                r_ps = _check_command_ok(await self.call_tool(device_id, "run_command", {"cmd": ps, "timeout_ms": 10_000}))
                if r_ps.get("ok"):
                    await self._best_effort_focus_after_launch(device_id, clean_app)
                    return r_ps
                last_err = r_ps
            fuzzy = await self._fuzzy_open_via_list_apps(device_id, clean_app)
            if fuzzy is not None:
                await self._best_effort_focus_after_launch(device_id, clean_app)
                return fuzzy
            return last_err

        # Linux / macOS paired laptop
        if clean_target and _is_safe_http_url(clean_target):
            return await self.call_tool(device_id, "open_app", {"target": clean_target})
        r = await self.call_tool(device_id, "open_app", {"target": clean_app})
        if r.get("ok"):
            await self._best_effort_focus_after_launch(device_id, clean_app)
            return r
        fuzzy = await self._fuzzy_open_via_list_apps(device_id, clean_app)
        if fuzzy is not None:
            await self._best_effort_focus_after_launch(device_id, clean_app)
            return fuzzy
        return r

    def set_target(self, target: str) -> dict[str, Any]:
        clean = (target or "").strip()
        if not clean:
            raise ValueError("target is required ('cloud' or a paired device_id).")
        if clean == "cloud":
            self.default_target = "cloud"
            self._explicit_cloud = True
            return {"ok": True, "default_target": "cloud", "connected": True}
        if clean in self._sessions:
            self.default_target = clean
            self._explicit_cloud = False
            return {"ok": True, "default_target": clean, "connected": True}
        if self.auth_store is not None:
            dev = self.auth_store.get_device(clean)
            if dev is not None and not dev.get("revoked"):
                self.default_target = clean
                self._explicit_cloud = False
                return {"ok": True, "default_target": clean, "connected": False}
        raise ValueError(f"Unknown or revoked node target: '{clean}'.")

    def register_session(
        self,
        device_id: str,
        session_id: str,
        cipher: SessionCipher,
        ws: Any,
        metadata: dict[str, Any] | None = None,
    ) -> NodeSession:
        prev = self._sessions.get(device_id)
        if prev is not None and prev.session_id != session_id:
            for fut in list(prev.pending.values()):
                if not fut.done():
                    fut.cancel()
            prev.pending.clear()
            for at in list(prev._audio_tasks):
                if not at.done():
                    at.cancel()
            prev._audio_tasks.clear()
            if prev.ws is not None and prev.ws is not ws:
                async def _close_replaced(old_ws: Any) -> None:
                    try:
                        await old_ws.close(code=4400, reason="replaced")
                    except TypeError:
                        try:
                            await old_ws.close(code=4400)
                        except Exception:
                            pass
                    except Exception:
                        pass

                try:
                    asyncio.get_running_loop().create_task(_close_replaced(prev.ws))
                except RuntimeError:
                    pass
        session = NodeSession(
            device_id=device_id,
            session_id=session_id,
            cipher=cipher,
            ws=ws,
            metadata=dict(metadata or {}),
        )
        self._sessions[device_id] = session
        return session

    def unregister_session(self, device_id: str, session_id: str | None = None) -> None:
        current = self._sessions.get(device_id)
        if current is None:
            return
        if session_id is not None and current.session_id != session_id:
            return
        self._sessions.pop(device_id, None)
        for fut in list(current.pending.values()):
            if not fut.done():
                fut.cancel()
        current.pending.clear()
        for at in list(current._audio_tasks):
            if not at.done():
                at.cancel()
        current._audio_tasks.clear()

    def list_sessions(self) -> list[dict[str, Any]]:
        return [s.to_public_dict() for s in self._sessions.values()]

    async def revoke_disconnect(self, device_id: str) -> bool:
        """Disconnect an active node immediately with close code 4401."""
        session = self._sessions.pop(device_id, None)
        if self.default_target == device_id:
            self.default_target = "cloud"
        if session is None:
            return False
        for fut in list(session.pending.values()):
            if not fut.done():
                fut.cancel()
        session.pending.clear()
        for at in list(session._audio_tasks):
            if not at.done():
                at.cancel()
        session._audio_tasks.clear()
        try:
            await session.ws.close(code=4401)
        except Exception:
            pass
        await self._broadcast("node_disconnected", {"device_id": device_id, "reason": "revoked"})
        return True

    async def handle_encrypted_packet(self, session: NodeSession, raw: bytes) -> dict[str, Any] | None:
        """Decrypt and dispatch a single pnp/1 binary frame from a node.

        Raises PnpProtocolError on any framing, direction, replay, or AEAD failure.
        """
        msg_kind, seq, plaintext = session.cipher.decrypt(raw)
        session.last_seen_ms = _now_ms()
        session.stats["rx_frames"] += 1

        if msg_kind == MSG_DELTA:
            meta, image_bytes = decode_delta_payload(plaintext)
            session.stats["deltas"] += 1
            merged = dict(meta)
            merged["rx_seq"] = seq
            merged["bytes"] = len(image_bytes)
            if image_bytes and meta.get("full_frame"):
                session.last_full_frame_bytes = image_bytes
                session.last_full_frame_width = int(meta.get("width") or 0)
                session.last_full_frame_height = int(meta.get("height") or 0)
                session.last_full_frame_ts = time.monotonic()
            elif image_bytes and meta.get("roi_box") and session.last_full_frame_bytes:
                # Composite dirty ROI patch onto the cached full frame so the model always sees the latest screen.
                try:
                    import io as _io
                    from PIL import Image as _Image

                    roi = meta.get("roi_box")
                    if isinstance(roi, (list, tuple)) and len(roi) == 4:
                        rx0, ry0 = int(roi[0]), int(roi[1])
                        with _Image.open(_io.BytesIO(session.last_full_frame_bytes)) as base_im, _Image.open(_io.BytesIO(image_bytes)) as patch_im:
                            comp = base_im.convert("RGB")
                            comp.paste(patch_im.convert("RGB"), (rx0, ry0))
                            buf = _io.BytesIO()
                            comp.save(buf, format="JPEG", quality=82)
                            session.last_full_frame_bytes = buf.getvalue()
                            session.last_full_frame_ts = time.monotonic()
                except Exception:
                    pass
            if image_bytes and self.duplex is not None:
                try:
                    dinfo = self.duplex.ingest_frame(image_bytes)
                    merged["duplex"] = dinfo
                except Exception as exc:
                    logger.debug("Duplex frame ingest skipped: %s", exc)
            session.last_delta = merged
            await self._broadcast(
                "node_delta",
                {"device_id": session.device_id, "session_id": session.session_id, "meta": merged},
            )
            return {"type": "frame_delta", "device_id": session.device_id, "meta": merged}

        if msg_kind == MSG_AUDIO:
            meta, audio_bytes = decode_audio_payload(plaintext)
            session.stats["audio_rx"] += 1
            await self._broadcast(
                "node_audio_rx",
                {
                    "device_id": session.device_id,
                    "session_id": session.session_id,
                    "bytes": len(audio_bytes),
                    "meta": meta,
                },
            )
            if self.audio_handler is not None:
                handler = self.audio_handler

                async def _run_audio() -> None:
                    try:
                        await handler(session, meta, audio_bytes)
                    except asyncio.CancelledError:
                        logger.debug("Audio handler cancelled for device %s", session.device_id)
                    except Exception as exc:
                        logger.warning("Audio handler error for device %s: %s", session.device_id, exc)

                task = asyncio.create_task(_run_audio())
                session._audio_tasks.add(task)
                task.add_done_callback(session._audio_tasks.discard)
            return {"type": "voice_audio", "device_id": session.device_id, "meta": meta, "bytes": len(audio_bytes)}

        if msg_kind != MSG_JSON:
            raise PnpProtocolError(f"Unsupported msg_kind: {msg_kind}")

        try:
            msg = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PnpProtocolError("Malformed decrypted JSON payload.") from exc
        if not isinstance(msg, dict):
            raise PnpProtocolError("Decrypted JSON message must be an object.")

        msg_type = str(msg.get("type") or "")
        if msg_type == "node_register":
            if session._registered:
                raise PnpProtocolError("Duplicate node_register message rejected.")
            clean_meta: dict[str, Any] = {}
            for key, max_len in (("device_name", 120), ("os", 64), ("arch", 32), ("version", 32)):
                if key in msg:
                    val = msg.get(key)
                    if not isinstance(val, str):
                        raise PnpProtocolError(f"Invalid node_register field '{key}': expected string.")
                    clean_meta[key] = val.strip()[:max_len]
            for dim_key in ("screen_width", "screen_height"):
                if dim_key in msg:
                    val = msg.get(dim_key)
                    if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 32768:
                        raise PnpProtocolError(f"Invalid node_register field '{dim_key}': expected integer.")
                    clean_meta[dim_key] = val
            if "capabilities" in msg:
                raw_caps = msg.get("capabilities")
                if not isinstance(raw_caps, list) or len(raw_caps) > 64:
                    raise PnpProtocolError("Invalid node_register field 'capabilities': expected list (max 64).")
                clean_caps: list[str] = []
                for item in raw_caps:
                    if not isinstance(item, str):
                        raise PnpProtocolError("Invalid capability entry: expected string.")
                    clean_caps.append(item.strip()[:64])
                clean_meta["capabilities"] = clean_caps
            session.metadata = clean_meta
            session._registered = True
            if self.auto_target_on_connect and (self.default_target == "cloud" or self.default_target not in self._sessions):
                self.default_target = session.device_id
                self._explicit_cloud = False
            ready = {
                "type": "node_ready",
                "session_id": session.session_id,
                "heartbeat_ms": HEARTBEAT_MS,
                "safety_mode": "probe_v1",
                "default_target": self.default_target,
            }
            await self._send_json(session, ready)
            await self._broadcast(
                "node_connected",
                {"device_id": session.device_id, "session_id": session.session_id, "metadata": dict(session.metadata)},
            )
            return msg

        if msg_type == "rpc_response":
            req_id = str(msg.get("req_id") or "")
            fut = session.pending.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
            return msg

        if msg_type == "barge_in":
            reason = str(msg.get("reason") or "node_barge_in")
            session.stats["barge_ins"] += 1
            cancelled = 0
            for req_id in list(session.pending):
                fut = session.pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                    cancelled += 1
            cur_task = asyncio.current_task()
            for at in list(session._audio_tasks):
                if at is not cur_task and not at.done():
                    at.cancel()
            if self.duplex is not None:
                try:
                    await self.duplex.barge_in(reason=f"node:{session.device_id}:{reason}")
                except Exception:
                    pass
            await self._broadcast(
                "node_barge_in",
                {"device_id": session.device_id, "reason": reason, "cancelled_rpcs": cancelled},
            )
            return msg

        if msg_type == "ping":
            pong = {"type": "pong", "timestamp_ms": msg.get("timestamp_ms", _now_ms())}
            await self._send_json(session, pong)
            return msg

        return msg

    async def call_tool(
        self,
        device_id: str | None,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        timeout_s: float = 20.0,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Run SafetyProbe pre-flight, encrypt rpc_request, and await rpc_response."""
        clean_action, clean_args = _normalize_node_action_args(action, args or {})
        mapped_tool = _ACTION_TO_TOOL.get(clean_action, clean_action.upper())

        verdict = self.safety_probe.evaluate(mapped_tool, clean_args, confirmed=confirmed)
        if verdict.action == "block":
            return {
                "ok": False,
                "blocked": True,
                "error": verdict.reason,
                "risk_tier": verdict.risk_tier,
                "rule": verdict.rule,
            }

        target_id = device_id or self.default_target
        if not target_id or target_id == "cloud":
            return {"ok": False, "error": "No remote node target selected (target is 'cloud')."}
        session = self._sessions.get(target_id)
        if session is None:
            return {"ok": False, "error": f"Device '{target_id}' is not connected."}

        requires_approval = verdict.action == "confirm" and not confirmed
        req_id = str(uuid.uuid4())
        deadline_ms = _now_ms() + int(max(0.5, float(timeout_s)) * 1000)

        rpc_req = {
            "type": "rpc_request",
            "req_id": req_id,
            "action": clean_action,
            "args": clean_args,
            "requires_approval": requires_approval,
            "risk_tier": verdict.risk_tier,
            "reason": verdict.reason if requires_approval else "",
            "deadline_ms": deadline_ms,
        }

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        session.pending[req_id] = fut
        session.stats["rpc_calls"] += 1

        try:
            await self._send_json(session, rpc_req)
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.CancelledError:
            session.pending.pop(req_id, None)
            session.stats["rpc_errors"] += 1
            return {"ok": False, "cancelled": True, "req_id": req_id, "error": "RPC cancelled by barge-in."}
        except asyncio.TimeoutError:
            session.pending.pop(req_id, None)
            session.stats["rpc_errors"] += 1
            return {"ok": False, "timeout": True, "req_id": req_id, "error": f"Node RPC timed out after {timeout_s:g}s."}
        except Exception as exc:
            session.pending.pop(req_id, None)
            session.stats["rpc_errors"] += 1
            return {"ok": False, "req_id": req_id, "error": f"Node transport error: {exc}"}

        out = {
            "ok": bool(resp.get("ok")),
            "req_id": req_id,
            "device_id": session.device_id,
            "data": resp.get("data"),
            "error": resp.get("error"),
            "latency_ms": resp.get("latency_ms"),
            "denied_by_user": bool(resp.get("denied_by_user", False)),
            "risk_tier": verdict.risk_tier,
            "requires_approval": requires_approval,
        }
        if not out["ok"]:
            session.stats["rpc_errors"] += 1
        return out

    def session_has_capability(self, cap: str, device_id: str | None = None) -> bool:
        """Return True if the active target node advertised the given capability."""
        target_id = device_id or self.default_target
        if not target_id or target_id == "cloud":
            return False
        sess = self._sessions.get(target_id)
        if sess is None or not isinstance(sess.metadata, dict):
            return False
        caps = sess.metadata.get("capabilities") or []
        return cap in caps

    async def call_batch(
        self,
        steps: list[dict[str, Any]],
        *,
        device_id: str | None = None,
        stop_on_error: bool = True,
        capture_after: bool = False,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        """Execute a sequence of cursor/keyboard actions in one encrypted RPC (or sequential fallback)."""
        if not steps:
            return {"ok": True, "executed": 0, "total": 0, "results": []}
        norm_steps: list[dict[str, Any]] = []
        for raw in steps[:32]:
            act = str(raw.get("action") or "").strip().lower()
            raw_args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
            if act in {"sleep_ms", "wait_ms"}:
                norm_steps.append({"action": "sleep_ms", "args": {"ms": int(raw_args.get("ms", 50))}})
                continue
            clean_act, clean_args = _normalize_node_action_args(act, raw_args)
            mapped_tool = _ACTION_TO_TOOL.get(clean_act, clean_act.upper())
            verdict = self.safety_probe.evaluate(mapped_tool, clean_args, confirmed=False)
            if verdict.action == "block":
                return {
                    "ok": False,
                    "blocked": True,
                    "error": verdict.reason,
                    "risk_tier": verdict.risk_tier,
                    "rule": verdict.rule,
                }
            norm_steps.append({"action": clean_act, "args": clean_args})

        if self.session_has_capability("batch_actions", device_id=device_id):
            return await self.call_tool(
                device_id,
                "batch_actions",
                {
                    "steps": norm_steps,
                    "stop_on_error": bool(stop_on_error),
                    "capture_after": bool(capture_after),
                },
                timeout_s=timeout_s,
                confirmed=True,
            )

        # Sequential fallback for older clients without batch_actions capability.
        results: list[dict[str, Any]] = []
        all_ok = True
        for idx, st in enumerate(norm_steps):
            act = st["action"]
            if act == "sleep_ms":
                await asyncio.sleep(max(0.0, min(5.0, float(st["args"].get("ms", 50)) / 1000.0)))
                results.append({"index": idx, "action": act, "ok": True})
                continue
            r = await self.call_tool(device_id, act, st["args"], timeout_s=timeout_s, confirmed=True)
            ok = bool(r.get("ok"))
            results.append({"index": idx, "action": act, "ok": ok, "result": r.get("data"), "error": r.get("error")})
            if not ok:
                all_ok = False
                if stop_on_error:
                    break
        return {
            "ok": all_ok,
            "device_id": device_id or self.default_target,
            "data": {"ok": all_ok, "executed": len(results), "total": len(norm_steps), "results": results},
        }

    async def terminal_exec(
        self,
        command: str,
        *,
        session_id: str = "default",
        cwd: str = "",
        shell: str = "",
        timeout_ms: int = 15_000,
        device_id: str | None = None,
        confirmed: bool = True,
    ) -> dict[str, Any]:
        """Run a command inside the paired laptop's persistent terminal (or fallback run_command)."""
        timeout_s = max(2.0, min(float(timeout_ms) / 1000.0 + 5.0, 185.0))
        if self.session_has_capability("persistent_terminal", device_id=device_id):
            args: dict[str, Any] = {
                "cmd": command,
                "session_id": (session_id or "default").strip() or "default",
                "timeout_ms": int(timeout_ms),
            }
            if cwd.strip():
                args["cwd"] = cwd.strip()
            if shell.strip():
                args["shell"] = shell.strip()
            res = await self.call_tool(
                device_id,
                "terminal_exec",
                args,
                timeout_s=timeout_s,
                confirmed=confirmed,
            )
            return _check_command_ok(res)

        # Fallback for older paired nodes without persistent_terminal.
        effective_cmd = command
        if cwd.strip():
            os_name = self.active_device_os(device_id)
            if os_name == "windows":
                effective_cmd = f"Set-Location -LiteralPath {_ps_single_quote(cwd.strip())}; {command}"
            else:
                escaped = cwd.strip().replace("'", "'\\''")
                effective_cmd = f"cd -- '{escaped}' && {command}"
        res = await self.call_tool(
            device_id,
            "run_command",
            {"command": effective_cmd, "timeout_ms": int(timeout_ms)},
            timeout_s=timeout_s,
            confirmed=confirmed,
        )
        return _check_command_ok(res)

    async def barge_in(self, device_id: str | None = None, reason: str = "user_interrupt") -> dict[str, Any]:
        """Cancel all matching pending RPC futures immediately and send encrypted barge_in frames."""
        t0 = time.perf_counter()
        if device_id is None:
            targets = list(self._sessions.values())
        else:
            sess = self._sessions.get(device_id)
            targets = [sess] if sess is not None else []

        cancelled_rpcs = 0
        cancelled_audio = 0
        notified: list[str] = []
        frame_payload = {"type": "barge_in", "reason": reason, "timestamp_ms": _now_ms()}
        cur_task = asyncio.current_task()

        for sess in targets:
            sess.stats["barge_ins"] += 1
            for req_id in list(sess.pending):
                fut = sess.pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                    cancelled_rpcs += 1
            for at in list(sess._audio_tasks):
                if at is not cur_task and not at.done():
                    at.cancel()
                    cancelled_audio += 1

        async def _notify(sess: NodeSession) -> None:
            try:
                await asyncio.wait_for(self._send_json(sess, frame_payload), timeout=0.1)
                notified.append(sess.device_id)
            except Exception:
                pass

        if targets:
            await asyncio.gather(*(_notify(s) for s in targets))

        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        payload = {
            "ok": True,
            "reason": reason,
            "cancelled_rpcs": cancelled_rpcs,
            "cancelled_audio": cancelled_audio,
            "notified_devices": notified,
            "latency_ms": latency_ms,
        }
        await self._broadcast("node_barge_in", payload)
        return payload
