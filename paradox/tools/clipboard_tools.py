"""Ubuntu Wayland/X11 clipboard read & write tools via GTK3 / wl-clipboard / xclip."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from paradox.config import DATA_DIR
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_CLIP_HISTORY_PATH = DATA_DIR / "clipboard_history.json"
_URL_RE = re.compile(r"^https?://\S+$", re.I)
_ERR_RE = re.compile(r"(traceback|exception|error:|syntaxerror|typeerror|importerror|failed|exit code)", re.I)
_CODE_RE = re.compile(r"(def |class |import |function |const |let |=>|</?[a-z]+>|\{\s*\n)", re.I)


def _classify_clip(text: str) -> str:
    s = (text or "").strip()
    if _URL_RE.match(s):
        return "url"
    if _ERR_RE.search(s):
        return "error"
    if _CODE_RE.search(s) or ("\n" in s and any(ch in s for ch in ("{", "}", "();", "def "))):
        return "code"
    return "text"


def _record_clipboard_entry(text: str, *, history_path: Path = _CLIP_HISTORY_PATH) -> None:
    clean = (text or "").strip()
    if not clean:
        return
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        if history_path.is_file():
            items = json.loads(history_path.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            items = []
        items = [it for it in items if it.get("text") != clean]
        items.insert(0, {
            "text": clean[:4000],
            "kind": _classify_clip(clean),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        history_path.write_text(json.dumps(items[:50], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

_GTK_READ_PY = """
import sys
try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, Gdk
    cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    txt = cb.wait_for_text()
    sys.stdout.write(txt or "")
except Exception as exc:
    sys.stderr.write(str(exc))
    sys.exit(1)
"""

_GTK_WRITE_PY = """
import sys, time
try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, Gdk
    text = sys.stdin.read()
    cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    cb.set_text(text, -1)
    cb.store()
    deadline = time.time() + 0.35
    while time.time() < deadline:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(0.02)
except Exception as exc:
    sys.stderr.write(str(exc))
    sys.exit(1)
"""


def _sys_python() -> str | None:
    for p in ("/usr/bin/python3", shutil.which("python3")):
        if p and Path(p).exists():
            return p
    return None


def read_clipboard_sync() -> dict[str, Any]:
    wl = shutil.which("wl-paste")
    if wl:
        r = subprocess.run([wl, "--no-newline"], capture_output=True, text=True, check=False, timeout=5)
        if r.returncode == 0:
            return {"ok": True, "text": r.stdout, "backend": "wl-paste"}

    xclip = shutil.which("xclip")
    if xclip:
        r = subprocess.run([xclip, "-o", "-selection", "clipboard"], capture_output=True, text=True, check=False, timeout=5)
        if r.returncode == 0:
            return {"ok": True, "text": r.stdout, "backend": "xclip"}

    py = _sys_python()
    if py:
        r = subprocess.run([py, "-c", _GTK_READ_PY], capture_output=True, text=True, check=False, timeout=6)
        if r.returncode == 0:
            return {"ok": True, "text": r.stdout, "backend": "gtk3"}
        return {"ok": False, "error": r.stderr.strip() or "GTK clipboard read failed."}

    return {"ok": False, "error": "No Wayland/X11 clipboard helper available."}


def write_clipboard_sync(text: str) -> dict[str, Any]:
    wl = shutil.which("wl-copy")
    if wl:
        r = subprocess.run([wl], input=text, text=True, capture_output=True, check=False, timeout=5)
        if r.returncode == 0:
            return {"ok": True, "chars": len(text), "backend": "wl-copy"}

    xclip = shutil.which("xclip")
    if xclip:
        r = subprocess.run([xclip, "-i", "-selection", "clipboard"], input=text, text=True, capture_output=True, check=False, timeout=5)
        if r.returncode == 0:
            return {"ok": True, "chars": len(text), "backend": "xclip"}

    py = _sys_python()
    if py:
        r = subprocess.run([py, "-c", _GTK_WRITE_PY], input=text, text=True, capture_output=True, check=False, timeout=6)
        if r.returncode == 0:
            return {"ok": True, "chars": len(text), "backend": "gtk3"}
        return {"ok": False, "error": r.stderr.strip() or "GTK clipboard write failed."}

    return {"ok": False, "error": "No clipboard backend available."}


def register_clipboard_tools(
    registry: ToolRegistry,
    *,
    history_path: Path = _CLIP_HISTORY_PATH,
    node_bridge: Any = None,
) -> None:
    """Register CLIPBOARD_READ, CLIPBOARD_WRITE, and CLIPBOARD_HISTORY tools (laptop-first when paired)."""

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

    async def clipboard_read() -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("CLIPBOARD_READ")
            if blocked is not None:
                return blocked
            r = await node_bridge.call_tool(None, "clipboard_get", {})
            if not r.get("ok"):
                err = str(r.get("error") or "Remote clipboard read failed.")
                return ToolResult(ok=False, tool="CLIPBOARD_READ", summary=err, error=err)
            txt = str((r.get("data") or {}).get("text") or "")
            if not txt.strip():
                return ToolResult(ok=True, tool="CLIPBOARD_READ", summary="Paired laptop clipboard is currently empty.", data={"text": "", "backend": "node_bridge", "device_id": r.get("device_id", "")})
            await asyncio.to_thread(_record_clipboard_entry, txt, history_path=history_path)
            return ToolResult(
                ok=True,
                tool="CLIPBOARD_READ",
                summary=f"Read {len(txt)} character(s) from paired laptop clipboard: {txt[:300]}" + ("..." if len(txt) > 300 else ""),
                data={"text": txt[:8000], "chars": len(txt), "kind": _classify_clip(txt), "backend": "node_bridge", "device_id": r.get("device_id", "")},
            )
        res = await asyncio.to_thread(read_clipboard_sync)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CLIPBOARD_READ", summary=str(res.get("error")), error=res.get("error"))
        txt = res.get("text") or ""
        if not txt.strip():
            return ToolResult(ok=True, tool="CLIPBOARD_READ", summary="Clipboard is currently empty.", data={"text": "", "backend": res["backend"]})
        await asyncio.to_thread(_record_clipboard_entry, txt, history_path=history_path)
        return ToolResult(
            ok=True,
            tool="CLIPBOARD_READ",
            summary=f"Read {len(txt)} character(s) from clipboard: {txt[:300]}" + ("..." if len(txt) > 300 else ""),
            data={"text": txt[:8000], "chars": len(txt), "kind": _classify_clip(txt), "backend": res["backend"]},
        )

    async def clipboard_write(text: str) -> ToolResult:
        clean = text[:20000]
        if not clean.strip():
            return ToolResult(ok=False, tool="CLIPBOARD_WRITE", summary="Cannot copy empty text to clipboard.", error="Empty text.")
        if _use_laptop():
            blocked = _require_laptop("CLIPBOARD_WRITE")
            if blocked is not None:
                return blocked
            r = await node_bridge.call_tool(None, "clipboard_set", {"text": clean})
            if not r.get("ok"):
                err = str(r.get("error") or "Remote clipboard write failed.")
                return ToolResult(ok=False, tool="CLIPBOARD_WRITE", summary=err, error=err)
            await asyncio.to_thread(_record_clipboard_entry, clean, history_path=history_path)
            return ToolResult(
                ok=True,
                tool="CLIPBOARD_WRITE",
                summary=f"Copied {len(clean)} character(s) to paired laptop clipboard.",
                data={"ok": True, "chars": len(clean), "backend": "node_bridge", "device_id": r.get("device_id", "")},
            )
        res = await asyncio.to_thread(write_clipboard_sync, clean)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CLIPBOARD_WRITE", summary=str(res.get("error")), error=res.get("error"))
        await asyncio.to_thread(_record_clipboard_entry, clean, history_path=history_path)
        return ToolResult(
            ok=True,
            tool="CLIPBOARD_WRITE",
            summary=f"Copied {res['chars']} character(s) to clipboard.",
            data=res,
        )

    async def clipboard_history(query: str = "", kind: str = "", limit: int = 10, restore_index: int | None = None) -> ToolResult:
        def _load() -> list[dict[str, Any]]:
            if not history_path.is_file():
                return []
            try:
                data = json.loads(history_path.read_text(encoding="utf-8"))
                return data if isinstance(data, list) else []
            except Exception:
                return []

        items = await asyncio.to_thread(_load)
        q = (query or "").strip().lower()
        k = (kind or "").strip().lower()
        filtered = [
            it for it in items
            if (not k or str(it.get("kind", "")).lower() == k)
            and (not q or q in str(it.get("text", "")).lower())
        ]
        if restore_index is not None:
            idx = int(restore_index)
            if idx < 0 or idx >= len(filtered):
                return ToolResult(ok=False, tool="CLIPBOARD_HISTORY", summary=f"Invalid restore_index {idx}.", error="Index out of range.")
            chosen = str(filtered[idx].get("text") or "")
            if _use_laptop():
                blocked = _require_laptop("CLIPBOARD_HISTORY")
                if blocked is not None:
                    return blocked
                r = await node_bridge.call_tool(None, "clipboard_set", {"text": chosen})
                if not r.get("ok"):
                    err = str(r.get("error") or "Remote clipboard restore failed.")
                    return ToolResult(ok=False, tool="CLIPBOARD_HISTORY", summary=err, error=err)
            else:
                res = await asyncio.to_thread(write_clipboard_sync, chosen)
                if not res.get("ok"):
                    return ToolResult(ok=False, tool="CLIPBOARD_HISTORY", summary=str(res.get("error")), error=res.get("error"))
            return ToolResult(
                ok=True,
                tool="CLIPBOARD_HISTORY",
                summary=f"Restored clipboard item #{idx} ({filtered[idx].get('kind')}): {chosen[:120]}",
                data={"restored": filtered[idx]},
            )
        shown = filtered[:max(1, min(int(limit), 25))]
        return ToolResult(
            ok=True,
            tool="CLIPBOARD_HISTORY",
            summary=f"Found {len(shown)} clipboard history item(s).",
            data={"items": shown},
        )

    registry.register(
        ToolSpec(
            name="CLIPBOARD_READ",
            category="system",
            description="Read the text currently copied to your Ubuntu clipboard so PARADOX can explain, summarize, or translate it",
            parameters={},
            handler=clipboard_read,
        )
    )
    registry.register(
        ToolSpec(
            name="CLIPBOARD_WRITE",
            category="system",
            description="Copy text, code, or a drafted message directly to your Ubuntu clipboard",
            parameters={"text": "text content to place on the clipboard"},
            required_params=("text",),
            handler=clipboard_write,
        )
    )
    registry.register(
        ToolSpec(
            name="CLIPBOARD_HISTORY",
            category="system",
            description="Search, filter (code/url/error/text), or restore previously copied clipboard items",
            parameters={
                "query": "optional keyword filter",
                "kind": "optional 'code', 'url', 'error', or 'text'",
                "limit": "max items (default 10)",
                "restore_index": "optional 0-based index to copy back to clipboard",
            },
            handler=clipboard_history,
        )
    )
