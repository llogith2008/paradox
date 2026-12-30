"""Safe Linux file and document management tools scoped to user home."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from paradox.system.telemetry import is_headless_env
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.node_tools import _check_sensitive_remote_path

_BLOCKED_PARTS = {".ssh", ".gnupg", ".pki", ".aws"}
_BLOCKED_FILES = {".env", "id_rsa", "id_ed25519", "shadow", "passwd"}
_SKIP_WALK_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".cache", "snap"}


def _resolve_safe_path(raw_path: str, *, default_base: Path | None = None) -> Path:
    """Resolve path safely inside the user's home directory, blocking sensitive paths."""
    home = Path.home().resolve()
    text = raw_path.strip()
    if text == "~":
        candidate = home
    elif text.startswith("~/"):
        candidate = home / text[2:]
    elif text.startswith("~"):
        candidate = Path(text).expanduser()
    else:
        p = Path(text)
        candidate = p if p.is_absolute() else (default_base or home) / p

    resolved = candidate.resolve()
    if resolved != home and home not in resolved.parents:
        raise ValueError(f"Access outside user home directory is blocked: {resolved}")

    parts_lower = {part.lower() for part in resolved.parts}
    if parts_lower & _BLOCKED_PARTS or resolved.name.lower() in _BLOCKED_FILES:
        raise ValueError(f"Access to sensitive file/directory is blocked: {resolved.name}")
    return resolved


def register_file_tools(registry: ToolRegistry, *, node_bridge: Any = None) -> None:
    """Register safe file and note/document tools (routed to paired laptop when active)."""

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

    async def find_file(query: str, folder: str = "~") -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("FIND_FILE")
            if blocked is not None:
                return blocked
            target_dir = "." if folder.strip() in {"", "~"} else folder.strip()
            sens = _check_sensitive_remote_path(target_dir)
            if sens:
                return ToolResult(ok=False, tool="FIND_FILE", summary=sens, error=sens)
            r = await node_bridge.call_tool(None, "list_dir", {"path": target_dir})
            if not r.get("ok"):
                err = str(r.get("error") or f"Failed listing '{target_dir}' on paired laptop.")
                return ToolResult(ok=False, tool="FIND_FILE", summary=err, error=err)
            entries = (r.get("data") or {}).get("entries") or []
            q = query.strip().lower()
            matches = [
                str(e.get("name") or e.get("path") or e) if isinstance(e, dict) else str(e)
                for e in entries
                if not q or q in (str(e.get("name") or e.get("path") or e) if isinstance(e, dict) else str(e)).lower()
            ][:25]
            return ToolResult(
                ok=True,
                tool="FIND_FILE",
                summary=f"Found {len(matches)} item(s) matching '{query}' in '{target_dir}' on paired laptop.",
                data={"matches": matches, "root": target_dir, "device_id": r.get("device_id", "")},
            )
        try:
            root = _resolve_safe_path(folder)
        except ValueError as exc:
            return ToolResult(ok=False, tool="FIND_FILE", summary=str(exc), error=str(exc))

        if not root.exists():
            return ToolResult(ok=False, tool="FIND_FILE", summary=f"Folder does not exist: {root}", error="Folder not found.")

        q = query.strip().lower()
        matches: list[str] = []
        root_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            # Prune noisy/protected directories and cap recursion depth to 5
            dirnames[:] = [
                d for d in dirnames
                if d not in _SKIP_WALK_DIRS and d.lower() not in _BLOCKED_PARTS and not d.startswith(".")
            ]
            if len(cur.parts) - root_depth >= 5:
                dirnames[:] = []

            for d in dirnames:
                if q in d.lower():
                    matches.append(str(cur / d))
            for fname in filenames:
                if fname.lower() in _BLOCKED_FILES:
                    continue
                if q in fname.lower():
                    matches.append(str(cur / fname))
            if len(matches) >= 25:
                break

        matches = matches[:25]
        return ToolResult(
            ok=True,
            tool="FIND_FILE",
            summary=f"Found {len(matches)} item(s) matching '{query}' in {root}.",
            data={"matches": matches, "root": str(root)},
        )

    async def open_file(path: str) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("OPEN_FILE")
            if blocked is not None:
                return blocked
            clean = path.strip()
            sens = _check_sensitive_remote_path(clean)
            if sens:
                return ToolResult(ok=False, tool="OPEN_FILE", summary=sens, error=sens)
            if not clean or any(c in clean for c in "\r\n\0"):
                return ToolResult(ok=False, tool="OPEN_FILE", summary="Invalid remote file path.", error="Invalid path.")
            if node_bridge.active_device_os() == "windows":
                quoted = "'" + clean.replace("'", "''") + "'"
                ps = f"powershell -NoProfile -Command \"Start-Process {quoted}\""
                r = await node_bridge.call_tool(None, "run_command", {"cmd": ps, "timeout_ms": 10_000})
            else:
                r = await node_bridge.open_target_on_node(clean)
            if not r.get("ok"):
                err = str(r.get("error") or f"Failed opening '{clean}' on paired laptop.")
                return ToolResult(ok=False, tool="OPEN_FILE", summary=err, error=err)
            return ToolResult(ok=True, tool="OPEN_FILE", summary=f"Opened '{clean}' on paired laptop.", data={"path": clean, "device_id": r.get("device_id", "")})
        try:
            target = _resolve_safe_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="OPEN_FILE", summary=str(exc), error=str(exc))

        if not target.exists():
            return ToolResult(ok=False, tool="OPEN_FILE", summary=f"Path not found: {target}", error="Path does not exist.")
        if is_headless_env():
            return ToolResult(
                ok=False,
                tool="OPEN_FILE",
                summary="Cannot open files in a GUI app inside a headless container (no DISPLAY). Use READ_TEXT_FILE or READ_PDF instead.",
                error="Headless environment (no GUI display).",
            )
        opener = shutil.which("xdg-open")
        if not opener:
            return ToolResult(ok=False, tool="OPEN_FILE", summary="xdg-open is unavailable.", error="Missing xdg-open.")
        subprocess.Popen([opener, str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return ToolResult(ok=True, tool="OPEN_FILE", summary=f"Opened {target}.", data={"path": str(target)})

    def create_folder(path: str) -> ToolResult:
        if _use_laptop():
            return ToolResult(
                ok=False,
                tool="CREATE_FOLDER",
                summary="Folder creation on paired laptop uses NODE_RUN_COMMAND (confirmation-gated); refusing to create folders on the cloud VM.",
                error="Cloud VM filesystem disabled in laptop mode.",
            )
        try:
            target = _resolve_safe_path(path, default_base=Path.home() / "Documents")
        except ValueError as exc:
            return ToolResult(ok=False, tool="CREATE_FOLDER", summary=str(exc), error=str(exc))

        existed = target.exists()
        target.mkdir(parents=True, exist_ok=True)
        return ToolResult(
            ok=True,
            tool="CREATE_FOLDER",
            summary=f"{'Folder already exists' if existed else 'Created folder'}: {target}",
            data={"path": str(target), "created": not existed},
        )

    async def read_text_file(
        path: str,
        max_chars: int = 4000,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("READ_TEXT_FILE")
            if blocked is not None:
                return blocked
            clean = path.strip()
            sens = _check_sensitive_remote_path(clean)
            if sens:
                return ToolResult(ok=False, tool="READ_TEXT_FILE", summary=sens, error=sens)
            r = await node_bridge.call_tool(None, "read_file", {"path": clean})
            if not r.get("ok"):
                err = str(r.get("error") or f"Failed reading '{clean}' on paired laptop.")
                return ToolResult(ok=False, tool="READ_TEXT_FILE", summary=err, error=err)
            raw_text = str((r.get("data") or {}).get("content") or "")
            if start_line is not None or end_line is not None:
                lines = raw_text.splitlines()
                s = max(1, int(start_line or 1))
                e = min(len(lines), int(end_line or (s + 149)))
                content = "\n".join(f"{s + idx}: {ln}" for idx, ln in enumerate(lines[s - 1 : e]))[: max(200, min(max_chars, 12000))]
                return ToolResult(
                    ok=True,
                    tool="READ_TEXT_FILE",
                    summary=f"Read lines {s}-{e} of {len(lines)} from '{clean}' on paired laptop.",
                    data={"path": clean, "start_line": s, "end_line": e, "total_lines": len(lines), "content": content, "device_id": r.get("device_id", "")},
                )
            content = raw_text[: max(100, min(max_chars, 12000))]
            return ToolResult(
                ok=True,
                tool="READ_TEXT_FILE",
                summary=f"Read {len(content)} characters from '{clean}' on paired laptop.",
                data={"path": clean, "total_lines": len(raw_text.splitlines()), "content": content, "device_id": r.get("device_id", "")},
            )
        try:
            target = _resolve_safe_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="READ_TEXT_FILE", summary=str(exc), error=str(exc))

        if not target.is_file():
            return ToolResult(ok=False, tool="READ_TEXT_FILE", summary=f"File not found: {target}", error="Not a file.")
        try:
            raw_text = target.read_text(encoding="utf-8", errors="replace")
            if start_line is not None or end_line is not None:
                lines = raw_text.splitlines()
                s = max(1, int(start_line or 1))
                e = min(len(lines), int(end_line or (s + 149)))
                sliced = lines[s - 1 : e]
                content = "\n".join(f"{s + idx}: {ln}" for idx, ln in enumerate(sliced))
                content = content[: max(200, min(max_chars, 12000))]
                return ToolResult(
                    ok=True,
                    tool="READ_TEXT_FILE",
                    summary=f"Read lines {s}-{e} of {len(lines)} from {target.name}.",
                    data={"path": str(target), "start_line": s, "end_line": e, "total_lines": len(lines), "content": content},
                )
            content = raw_text[: max(100, min(max_chars, 12000))]
            return ToolResult(
                ok=True,
                tool="READ_TEXT_FILE",
                summary=f"Read {len(content)} characters from {target.name}.",
                data={"path": str(target), "total_lines": len(raw_text.splitlines()), "content": content},
            )
        except Exception as exc:
            return ToolResult(ok=False, tool="READ_TEXT_FILE", summary=f"Failed reading {target}: {exc}", error=str(exc))

    async def create_document(
        filename: str,
        content: str,
        folder: str = "~/Documents",
        _confirmed: bool = False,
    ) -> ToolResult:
        if _use_laptop():
            blocked = _require_laptop("CREATE_DOCUMENT")
            if blocked is not None:
                return blocked
            safe_name = Path(filename.strip()).name
            if not safe_name:
                return ToolResult(ok=False, tool="CREATE_DOCUMENT", summary="Filename cannot be empty.", error="Empty filename.")
            if "." not in safe_name:
                safe_name += ".md"
            remote_path = safe_name if folder.strip() in {"", ".", "~", "~/Documents"} else f"{folder.strip().rstrip('/\\\\')}/{safe_name}"
            sens = _check_sensitive_remote_path(remote_path)
            if sens:
                return ToolResult(ok=False, tool="CREATE_DOCUMENT", summary=sens, error=sens)
            if not _confirmed:
                return ToolResult(
                    ok=False,
                    tool="CREATE_DOCUMENT",
                    summary=f"Confirmation required before saving '{remote_path}' on paired laptop.",
                    requires_confirmation=True,
                    confirmation_prompt=f"Write {len(content)} byte(s) to '{remote_path}' on your paired laptop?",
                    data={"path": remote_path},
                )
            r = await node_bridge.call_tool(None, "write_file", {"path": remote_path, "content": content}, confirmed=True)
            if not r.get("ok"):
                err = str(r.get("error") or f"Failed writing '{remote_path}' on paired laptop.")
                return ToolResult(ok=False, tool="CREATE_DOCUMENT", summary=err, error=err)
            return ToolResult(
                ok=True,
                tool="CREATE_DOCUMENT",
                summary=f"Saved document '{remote_path}' ({len(content)} chars) on paired laptop.",
                data={"path": remote_path, "bytes": len(content.encode("utf-8")), "device_id": r.get("device_id", "")},
            )
        try:
            base = _resolve_safe_path(folder, default_base=Path.home() / "Documents")
            safe_name = Path(filename.strip()).name
            if not safe_name:
                raise ValueError("Filename cannot be empty.")
            if "." not in safe_name:
                safe_name += ".md"
            target = _resolve_safe_path(str(base / safe_name))
        except ValueError as exc:
            return ToolResult(ok=False, tool="CREATE_DOCUMENT", summary=str(exc), error=str(exc))

        if target.exists() and not _confirmed:
            return ToolResult(
                ok=False,
                tool="CREATE_DOCUMENT",
                summary=f"File already exists: {target}. Confirmation required to overwrite.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing document '{target}'?",
                data={"path": str(target)},
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        size_bytes = target.stat().st_size
        return ToolResult(
            ok=True,
            tool="CREATE_DOCUMENT",
            summary=f"Saved document '{target}' ({size_bytes} bytes).",
            data={"path": str(target), "bytes": size_bytes},
        )

    def copy_or_move(
        source: str,
        destination: str,
        *,
        move: bool,
        confirmed: bool,
    ) -> ToolResult:
        tool_name = "MOVE_FILE" if move else "COPY_FILE"
        try:
            src = _resolve_safe_path(source)
            dst = _resolve_safe_path(destination)
        except ValueError as exc:
            return ToolResult(ok=False, tool=tool_name, summary=str(exc), error=str(exc))

        if not src.exists():
            return ToolResult(ok=False, tool=tool_name, summary=f"Source not found: {src}", error="Source missing.")

        final_dst = dst / src.name if dst.is_dir() else dst
        if final_dst.exists() and not confirmed:
            return ToolResult(
                ok=False,
                tool=tool_name,
                summary=f"Destination already exists: {final_dst}. Confirmation required.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing file '{final_dst}'?",
                data={"source": str(src), "destination": str(final_dst)},
            )

        final_dst.parent.mkdir(parents=True, exist_ok=True)
        if move:
            shutil.move(str(src), str(final_dst))
            verb = "Moved"
        else:
            if src.is_dir():
                shutil.copytree(src, final_dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, final_dst)
            verb = "Copied"
        return ToolResult(
            ok=True,
            tool=tool_name,
            summary=f"{verb} '{src.name}' to '{final_dst}'.",
            data={"source": str(src), "destination": str(final_dst)},
        )

    def copy_file(source: str, destination: str, _confirmed: bool = False) -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="COPY_FILE", summary="Use NODE_RUN_COMMAND (confirmation-gated) to copy files on your paired laptop; refusing to touch the cloud VM filesystem.", error="Cloud VM filesystem disabled in laptop mode.")
        return copy_or_move(source, destination, move=False, confirmed=_confirmed)

    def move_file(source: str, destination: str, _confirmed: bool = False) -> ToolResult:
        if _use_laptop():
            return ToolResult(ok=False, tool="MOVE_FILE", summary="Use NODE_RUN_COMMAND (confirmation-gated) to move files on your paired laptop; refusing to touch the cloud VM filesystem.", error="Cloud VM filesystem disabled in laptop mode.")
        return copy_or_move(source, destination, move=True, confirmed=_confirmed)

    registry.register(
        ToolSpec(
            name="FIND_FILE",
            category="file",
            description="Search for files or folders inside the user's home directory",
            parameters={"query": "filename or partial name", "folder": "starting folder (default ~)"},
            required_params=("query",),
            handler=find_file,
        )
    )
    registry.register(
        ToolSpec(
            name="OPEN_FILE",
            category="file",
            description="Open a file or folder in its default Linux application",
            parameters={"path": "path inside user home (e.g. ~/Documents/notes.md or ~/Downloads)"},
            required_params=("path",),
            handler=open_file,
        )
    )
    registry.register(
        ToolSpec(
            name="CREATE_FOLDER",
            category="file",
            description="Create a new folder inside the user's home directory",
            parameters={"path": "folder path (e.g. ~/Documents/Projects)"},
            required_params=("path",),
            handler=create_folder,
        )
    )
    registry.register(
        ToolSpec(
            name="READ_TEXT_FILE",
            category="file",
            description="Read contents (or a specific start_line..end_line range) of a text/markdown/code file inside user home",
            parameters={
                "path": "path to text file",
                "start_line": "optional 1-based start line",
                "end_line": "optional 1-based end line",
            },
            required_params=("path",),
            handler=read_text_file,
        )
    )
    registry.register(
        ToolSpec(
            name="CREATE_DOCUMENT",
            category="file",
            description="Create and save a formatted text or markdown document/note (asks confirmation before overwriting)",
            parameters={"filename": "file name (e.g. study_plan.md)", "content": "full text or markdown content", "folder": "target folder (default ~/Documents)"},
            required_params=("filename", "content"),
            handler=create_document,
        )
    )
    registry.register(
        ToolSpec(
            name="COPY_FILE",
            category="file",
            description="Copy a file or folder within user home (asks confirmation before overwriting)",
            parameters={"source": "source path", "destination": "destination path or folder"},
            required_params=("source", "destination"),
            handler=copy_file,
        )
    )
    registry.register(
        ToolSpec(
            name="MOVE_FILE",
            category="file",
            description="Move or rename a file/folder within user home (asks confirmation before overwriting)",
            parameters={"source": "source path", "destination": "destination path or folder"},
            required_params=("source", "destination"),
            handler=move_file,
        )
    )
