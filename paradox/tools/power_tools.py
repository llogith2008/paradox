"""Power productivity, developer, data explorer, and backup tools for PARADOX."""

from __future__ import annotations

import asyncio
import ast
import csv
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from paradox.config import DATA_DIR, DB_PATH, SETTINGS_PATH
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_DEV_SERVERS: dict[str, dict[str, Any]] = {}


def _safe_home_path(raw: str, default_path: Path | None = None) -> Path:
    txt = (raw or "").strip()
    target = Path(os.path.expanduser(txt)).resolve() if txt else (default_path or Path.home()).resolve()
    home = Path.home().resolve()
    if target != home and home not in target.parents:
        raise ValueError("Path must be inside your home directory.")
    if target == DATA_DIR.resolve() or DATA_DIR.resolve() in target.parents:
        raise ValueError("Access to ~/.paradox saved data directory is excluded.")
    return target


def register_power_tools(registry: ToolRegistry, store: Any = None) -> None:
    """Register organizer, bookmark vault, dev server, GitHub, API tester, data explorer, project doctor, and backup tools."""

    # #9 Natural-Language File & Downloads Organizer
    _TYPE_BUCKETS = {
        "Images": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp"},
        "Documents": {".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".csv", ".txt", ".md"},
        "Archives": {".zip", ".tar", ".gz", ".7z", ".rar"},
        "Audio_Video": {".mp3", ".wav", ".m4a", ".mp4", ".mkv", ".webm"},
        "Code": {".py", ".js", ".ts", ".html", ".css", ".json", ".sh"},
    }

    async def organize_files(folder: str = "~/Downloads", mode: str = "type", _confirmed: bool = False) -> ToolResult:
        try:
            target = _safe_home_path(folder, Path.home() / "Downloads")
        except ValueError as exc:
            return ToolResult(ok=False, tool="ORGANIZE_FILES", summary=str(exc), error=str(exc))
        if not target.is_dir():
            return ToolResult(ok=False, tool="ORGANIZE_FILES", summary=f"Folder not found: {target}", error="Not a directory.")

        plan: list[tuple[Path, Path]] = []
        for item in sorted(target.iterdir()):
            if not item.is_file() or item.name.startswith("."):
                continue
            if mode.strip().lower() == "date":
                dt = datetime.fromtimestamp(item.stat().st_mtime).strftime("%Y-%m")
                bucket = dt
            else:
                ext = item.suffix.lower()
                bucket = next((b for b, exts in _TYPE_BUCKETS.items() if ext in exts), "Other")
            dest = target / bucket / item.name
            if dest != item:
                plan.append((item, dest))

        if not plan:
            return ToolResult(ok=True, tool="ORGANIZE_FILES", summary=f"No loose files to organize in {target}.", data={"moves": 0})

        if not _confirmed:
            preview = ", ".join(f"{src.name} -> {dst.parent.name}/" for src, dst in plan[:8])
            return ToolResult(
                ok=False,
                tool="ORGANIZE_FILES",
                summary=f"Preview: {len(plan)} file(s) will be organized in {target.name} ({preview}).",
                requires_confirmation=True,
                confirmation_prompt=f"Organize {len(plan)} file(s) in '{target}' by {mode} ({preview})?",
                data={"planned_moves": len(plan)},
            )

        def _do_moves() -> int:
            moved = 0
            for src, dst in plan:
                dst.parent.mkdir(parents=True, exist_ok=True)
                final = dst
                if final.exists():
                    final = dst.with_name(f"{dst.stem}_{int(time.time())}{dst.suffix}")
                shutil.move(str(src), str(final))
                moved += 1
            return moved

        count = await asyncio.to_thread(_do_moves)
        return ToolResult(ok=True, tool="ORGANIZE_FILES", summary=f"Organized {count} file(s) in {target} by {mode}.", data={"moved": count})

    # #10 Smart Bookmark & Link Vault
    _BOOKMARKS_PATH = DATA_DIR / "bookmarks.json"

    async def bookmark_save(url: str, title: str = "", tags: str = "", note: str = "") -> ToolResult:
        clean_url = (url or "").strip()
        if not clean_url.startswith(("http://", "https://")):
            return ToolResult(ok=False, tool="BOOKMARK_SAVE", summary="URL must start with http:// or https://.", error="Invalid URL.")
        items: list[dict[str, Any]] = []
        if _BOOKMARKS_PATH.is_file():
            try:
                items = json.loads(_BOOKMARKS_PATH.read_text(encoding="utf-8"))
            except Exception:
                items = []
        tag_list = [t.strip().lower() for t in tags.split(",") if t.strip()]
        items = [it for it in items if it.get("url") != clean_url]
        entry = {
            "url": clean_url,
            "title": title.strip() or clean_url,
            "tags": tag_list,
            "note": note.strip(),
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        items.insert(0, entry)
        _BOOKMARKS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _BOOKMARKS_PATH.write_text(json.dumps(items[:300], ensure_ascii=False, indent=2), encoding="utf-8")
        return ToolResult(ok=True, tool="BOOKMARK_SAVE", summary=f"Saved bookmark '{entry['title']}' ({clean_url}).", data={"bookmark": entry})

    async def bookmark_search(query: str = "", tag: str = "", limit: int = 10) -> ToolResult:
        if not _BOOKMARKS_PATH.is_file():
            return ToolResult(ok=True, tool="BOOKMARK_SEARCH", summary="No saved bookmarks yet.", data={"bookmarks": []})
        items = json.loads(_BOOKMARKS_PATH.read_text(encoding="utf-8"))
        q = (query or "").strip().lower()
        t = (tag or "").strip().lower()
        matched = [
            it for it in items
            if (not t or t in [str(x).lower() for x in (it.get("tags") or [])])
            and (not q or q in (f"{it.get('title', '')} {it.get('url', '')} {it.get('note', '')}").lower())
        ][:max(1, min(int(limit), 30))]
        return ToolResult(ok=True, tool="BOOKMARK_SEARCH", summary=f"Found {len(matched)} bookmark(s).", data={"bookmarks": matched})

    # #11 Live Local Dev Server Manager
    async def dev_server(action: str = "list", name: str = "app", command: str = "", cwd: str = "~/Downloads") -> ToolResult:
        act = (action or "list").strip().lower()
        key = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "app").strip().lower()) or "app"
        if act == "list":
            active = []
            for k, info in list(_DEV_SERVERS.items()):
                proc = info["proc"]
                active.append({"name": k, "running": proc.poll() is None, "pid": proc.pid, "cwd": info["cwd"], "cmd": info["cmd"]})
            return ToolResult(ok=True, tool="DEV_SERVER", summary=f"{len(active)} dev server(s) tracked.", data={"servers": active})
        if act == "stop":
            info = _DEV_SERVERS.get(key)
            if not info:
                return ToolResult(ok=False, tool="DEV_SERVER", summary=f"No dev server named '{key}'.", error="Not found.")
            if info["proc"].poll() is None:
                info["proc"].terminate()
            return ToolResult(ok=True, tool="DEV_SERVER", summary=f"Stopped dev server '{key}' (PID {info['proc'].pid}).")
        if act == "logs":
            info = _DEV_SERVERS.get(key)
            if not info:
                return ToolResult(ok=False, tool="DEV_SERVER", summary=f"No dev server named '{key}'.", error="Not found.")
            log_txt = Path(info["log"]).read_text(encoding="utf-8", errors="replace")[-2500:] if Path(info["log"]).exists() else ""
            return ToolResult(ok=True, tool="DEV_SERVER", summary=f"Logs for '{key}':\n{log_txt[-600:]}", data={"logs": log_txt})
        if act == "start":
            if not command.strip():
                return ToolResult(ok=False, tool="DEV_SERVER", summary="command is required to start a dev server.", error="Missing command.")
            try:
                work_dir = _safe_home_path(cwd, Path.home() / "Downloads")
            except ValueError as exc:
                return ToolResult(ok=False, tool="DEV_SERVER", summary=str(exc), error=str(exc))
            if not work_dir.is_dir():
                return ToolResult(ok=False, tool="DEV_SERVER", summary=f"Directory not found: {work_dir}", error="Not found.")
            log_path = Path(f"/tmp/paradox_dev_{key}.log")
            log_f = open(log_path, "w", encoding="utf-8")
            proc = subprocess.Popen(command, shell=True, cwd=str(work_dir), stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
            _DEV_SERVERS[key] = {"proc": proc, "cwd": str(work_dir), "cmd": command, "log": str(log_path)}
            await asyncio.sleep(0.5)
            return ToolResult(
                ok=proc.poll() is None,
                tool="DEV_SERVER",
                summary=f"Started '{key}' (PID {proc.pid}) in {work_dir}." if proc.poll() is None else f"Server '{key}' exited immediately.",
                data={"name": key, "pid": proc.pid, "log": str(log_path)},
            )
        return ToolResult(ok=False, tool="DEV_SERVER", summary="action must be 'list', 'start', 'stop', or 'logs'.", error="Invalid action.")

    # #12 GitHub PR & Issue Tracker
    async def github_tracker(repo: str, kind: str = "issues", state: str = "open", limit: int = 8) -> ToolResult:
        clean_repo = (repo or "").strip().replace("https://github.com/", "").strip("/")
        if "/" not in clean_repo:
            return ToolResult(ok=False, tool="GITHUB_TRACKER", summary="Provide repo as 'owner/repo'.", error="Invalid repo.")
        ep = "pulls" if kind.strip().lower() in {"pr", "prs", "pulls"} else "issues"
        url = f"https://api.github.com/repos/{clean_repo}/{ep}?state={state}&per_page={max(1, min(int(limit), 20))}"

        def _fetch() -> list[dict[str, Any]]:
            req = urllib.request.Request(url, headers={"User-Agent": "PARADOX/1.0", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))

        try:
            items = await asyncio.to_thread(_fetch)
            rows = [
                {"number": it.get("number"), "title": it.get("title"), "user": (it.get("user") or {}).get("login"), "url": it.get("html_url")}
                for it in items
            ]
            return ToolResult(ok=True, tool="GITHUB_TRACKER", summary=f"Found {len(rows)} {state} {ep} in {clean_repo}.", data={"items": rows})
        except Exception as exc:
            return ToolResult(ok=False, tool="GITHUB_TRACKER", summary=f"GitHub query failed: {exc}", error=str(exc))

    # #13 API / Webhook Tester Tool
    async def api_test(url: str, method: str = "GET", body: Any = None, headers: Any = None) -> ToolResult:
        clean_url = (url or "").strip()
        if not clean_url.startswith(("http://", "https://")):
            return ToolResult(ok=False, tool="API_TEST", summary="URL must start with http:// or https://.", error="Invalid URL.")
        m = (method or "GET").strip().upper()
        hdrs = dict(headers) if isinstance(headers, dict) else {}
        data_bytes: bytes | None = None
        if body is not None and m not in {"GET", "HEAD"}:
            data_bytes = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")

        def _call() -> dict[str, Any]:
            t0 = time.perf_counter()
            req = urllib.request.Request(clean_url, data=data_bytes, headers=hdrs, method=m)
            try:
                with urllib.request.urlopen(req, timeout=12) as r:
                    raw = r.read().decode("utf-8", errors="replace")[:4000]
                    return {"status": r.status, "ms": int((time.perf_counter() - t0) * 1000), "body": raw}
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")[:2000]
                return {"status": e.code, "ms": int((time.perf_counter() - t0) * 1000), "body": raw}

        try:
            res = await asyncio.to_thread(_call)
            return ToolResult(
                ok=200 <= res["status"] < 400,
                tool="API_TEST",
                summary=f"{m} {clean_url} -> HTTP {res['status']} ({res['ms']} ms).",
                data=res,
            )
        except Exception as exc:
            return ToolResult(ok=False, tool="API_TEST", summary=f"API request failed: {exc}", error=str(exc))

    # #14 SQLite / CSV Data Explorer
    async def data_explore(path: str, query: str = "", limit: int = 10) -> ToolResult:
        try:
            fp = _safe_home_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="DATA_EXPLORE", summary=str(exc), error=str(exc))
        if not fp.is_file():
            return ToolResult(ok=False, tool="DATA_EXPLORE", summary=f"File not found: {fp}", error="Not found.")

        def _inspect() -> dict[str, Any]:
            ext = fp.suffix.lower()
            cap = max(1, min(int(limit), 30))
            if ext == ".csv":
                with fp.open("r", encoding="utf-8", errors="replace", newline="") as f:
                    reader = csv.reader(f)
                    rows = list(reader)
                headers = rows[0] if rows else []
                sample = rows[1 : 1 + cap]
                return {"type": "csv", "columns": headers, "total_rows": max(0, len(rows) - 1), "sample": sample}
            if ext in {".db", ".sqlite", ".sqlite3"}:
                conn = sqlite3.connect(f"file:{fp}?mode=ro", uri=True)
                try:
                    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                    out: dict[str, Any] = {"type": "sqlite", "tables": tables}
                    if query.strip():
                        q_low = query.strip().lower()
                        if not q_low.startswith("select "):
                            raise ValueError("Only read-only SELECT queries are allowed.")
                        cur = conn.execute(query)
                        out["columns"] = [d[0] for d in (cur.description or [])]
                        out["rows"] = cur.fetchmany(cap)
                    return out
                finally:
                    conn.close()
            raise ValueError("Supported formats: .csv, .db, .sqlite, .sqlite3")

        try:
            info = await asyncio.to_thread(_inspect)
            return ToolResult(ok=True, tool="DATA_EXPLORE", summary=f"Inspected {fp.name} ({info['type']}).", data=info)
        except Exception as exc:
            return ToolResult(ok=False, tool="DATA_EXPLORE", summary=str(exc), error=str(exc))

    # #15 One-Click Dependency & Project Doctor
    async def project_doctor(project_dir: str = "~/Downloads") -> ToolResult:
        try:
            proj = _safe_home_path(project_dir, Path.home() / "Downloads")
        except ValueError as exc:
            return ToolResult(ok=False, tool="PROJECT_DOCTOR", summary=str(exc), error=str(exc))
        if not proj.is_dir():
            return ToolResult(ok=False, tool="PROJECT_DOCTOR", summary=f"Folder not found: {proj}", error="Not found.")

        def _scan() -> dict[str, Any]:
            syntax_errors: list[str] = []
            py_files = list(proj.rglob("*.py"))[:80]
            for pf in py_files:
                if ".venv" in pf.parts or "__pycache__" in pf.parts:
                    continue
                try:
                    ast.parse(pf.read_text(encoding="utf-8", errors="replace"), filename=str(pf))
                except SyntaxError as se:
                    syntax_errors.append(f"{pf.name}:{se.lineno}: {se.msg}")
            busy_ports: list[int] = []
            for port in (3000, 5173, 8000, 8080, 8765):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    if s.connect_ex(("127.0.0.1", port)) == 0:
                        busy_ports.append(port)
            has_req = (proj / "requirements.txt").is_file() or (proj / "pyproject.toml").is_file()
            has_pkg = (proj / "package.json").is_file()
            return {"py_checked": len(py_files), "syntax_errors": syntax_errors, "busy_ports": busy_ports, "has_python_manifest": has_req, "has_node_manifest": has_pkg}

        rep = await asyncio.to_thread(_scan)
        return ToolResult(
            ok=len(rep["syntax_errors"]) == 0,
            tool="PROJECT_DOCTOR",
            summary=f"Checked {rep['py_checked']} Python file(s): {len(rep['syntax_errors'])} syntax error(s); active ports: {rep['busy_ports']}.",
            data=rep,
        )

    # #20 Scheduled Backup & Export of PARADOX Data
    async def paradox_backup(output_dir: str = "~/Downloads") -> ToolResult:
        try:
            out_dir = _safe_home_path(output_dir, Path.home() / "Downloads")
        except ValueError as exc:
            return ToolResult(ok=False, tool="PARADOX_BACKUP", summary=str(exc), error=str(exc))
        out_dir.mkdir(parents=True, exist_ok=True)
        zip_path = out_dir / f"paradox_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"

        def _make_zip() -> list[str]:
            added: list[str] = []
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for p in (DB_PATH, SETTINGS_PATH, DATA_DIR / "bookmarks.json", DATA_DIR / "clipboard_history.json", DATA_DIR / "workspace_profiles.json"):
                    if p.is_file():
                        zf.write(p, arcname=p.name)
                        added.append(p.name)
            return added

        files = await asyncio.to_thread(_make_zip)
        return ToolResult(ok=True, tool="PARADOX_BACKUP", summary=f"Created portable PARADOX backup '{zip_path.name}' ({len(files)} file(s)).", data={"path": str(zip_path), "files": files})

    registry.register(ToolSpec(name="ORGANIZE_FILES", category="file", description="Organize loose files in a folder (e.g. ~/Downloads) by file type or date (confirmation-gated)", parameters={"folder": "folder path (default ~/Downloads)", "mode": "'type' or 'date'"}, requires_confirmation=True, handler=organize_files))
    registry.register(ToolSpec(name="BOOKMARK_SAVE", category="web", description="Save a URL with title, tags, and note into PARADOX Bookmark Vault", parameters={"url": "http/https URL", "title": "optional title", "tags": "optional comma-separated tags", "note": "optional note"}, required_params=("url",), handler=bookmark_save))
    registry.register(ToolSpec(name="BOOKMARK_SEARCH", category="web", description="Search saved bookmarks by keyword or tag", parameters={"query": "keyword", "tag": "tag filter", "limit": "max results"}, handler=bookmark_search))
    registry.register(ToolSpec(name="DEV_SERVER", category="developer", description="Start, stop, list, or view logs of a local dev server", parameters={"action": "'list', 'start', 'stop', or 'logs'", "name": "server name", "command": "shell command to start", "cwd": "working folder"}, handler=dev_server))
    registry.register(ToolSpec(name="GITHUB_TRACKER", category="developer", description="List open issues or pull requests for a GitHub repository", parameters={"repo": "owner/repo", "kind": "'issues' or 'pulls'", "state": "'open' or 'closed'", "limit": "max items"}, required_params=("repo",), handler=github_tracker))
    registry.register(ToolSpec(name="API_TEST", category="developer", description="Send an HTTP GET/POST/PUT/DELETE request to test an API or webhook", parameters={"url": "endpoint URL", "method": "HTTP method", "body": "optional JSON body", "headers": "optional headers dict"}, required_params=("url",), handler=api_test))
    registry.register(ToolSpec(name="DATA_EXPLORE", category="developer", description="Inspect CSV columns/rows or run read-only SELECT queries on a SQLite database", parameters={"path": "path to .csv or .db/.sqlite", "query": "optional SELECT SQL query", "limit": "max sample rows"}, required_params=("path",), handler=data_explore))
    registry.register(ToolSpec(name="PROJECT_DOCTOR", category="developer", description="Scan a project folder for Python syntax errors, manifests, and active local ports", parameters={"project_dir": "project folder path"}, handler=project_doctor))
    _SHORTCUTS_PATH = DATA_DIR / "shortcuts.json"
    _DEFAULT_SHORTCUTS = [
        {"name": "GitHub", "target": "https://github.com"},
        {"name": "Downloads", "target": str(Path.home() / "Downloads")},
        {"name": "YouTube", "target": "https://youtube.com"},
    ]

    async def app_shortcuts(action: str = "list", name: str = "", target: str = "") -> ToolResult:
        items = json.loads(_SHORTCUTS_PATH.read_text(encoding="utf-8")) if _SHORTCUTS_PATH.is_file() else list(_DEFAULT_SHORTCUTS)
        act = (action or "list").strip().lower()
        if act == "add" and name.strip() and target.strip():
            items = [it for it in items if it.get("name", "").lower() != name.strip().lower()]
            items.append({"name": name.strip(), "target": target.strip()})
            _SHORTCUTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _SHORTCUTS_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="APP_SHORTCUTS", summary=f"Saved shortcut '{name.strip()}' -> {target.strip()}.", data={"shortcuts": items})
        if act == "remove" and name.strip():
            items = [it for it in items if it.get("name", "").lower() != name.strip().lower()]
            _SHORTCUTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _SHORTCUTS_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="APP_SHORTCUTS", summary=f"Removed shortcut '{name.strip()}'.", data={"shortcuts": items})
        if act == "open" and name.strip():
            hit = next((it for it in items if it.get("name", "").lower() == name.strip().lower()), None)
            if not hit:
                return ToolResult(ok=False, tool="APP_SHORTCUTS", summary=f"Shortcut '{name}' not found.", error="Not found.")
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen([opener, hit["target"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return ToolResult(ok=True, tool="APP_SHORTCUTS", summary=f"Opened shortcut '{hit['name']}'.", data={"shortcut": hit})
        return ToolResult(ok=True, tool="APP_SHORTCUTS", summary=f"{len(items)} shortcut(s) available.", data={"shortcuts": items})

    async def get_weather(location: str = "") -> ToolResult:
        import urllib.parse
        loc = urllib.parse.quote(location.strip())
        url = f"https://wttr.in/{loc}?format=j1"

        def _fetch() -> dict[str, Any]:
            req = urllib.request.Request(url, headers={"User-Agent": "PARADOX/1.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                raw = json.loads(r.read().decode("utf-8"))
            cur = (raw.get("current_condition") or [{}])[0]
            area = ((raw.get("nearest_area") or [{}])[0].get("areaName") or [{}])[0].get("value") or location or "Local"
            desc = (cur.get("weatherDesc") or [{}])[0].get("value") or "Clear"
            return {"area": area, "temp_c": cur.get("temp_C", "--"), "feels_c": cur.get("FeelsLikeC", "--"), "desc": desc, "humidity": cur.get("humidity", "--")}

        try:
            w = await asyncio.to_thread(_fetch)
            return ToolResult(ok=True, tool="GET_WEATHER", summary=f"{w['area']}: {w['temp_c']}°C ({w['desc']}, humidity {w['humidity']}%).", data=w)
        except Exception as exc:
            return ToolResult(ok=False, tool="GET_WEATHER", summary=f"Weather fetch failed: {exc}", error=str(exc))

    async def window_tile_preset(preset: str = "split") -> ToolResult:
        p = (preset or "split").strip().lower()
        wmctrl = shutil.which("wmctrl")
        if not wmctrl:
            return ToolResult(ok=False, tool="WINDOW_TILE_PRESET", summary="wmctrl is unavailable.", error="wmctrl missing.")
        if p == "maximize":
            await asyncio.to_thread(subprocess.run, [wmctrl, "-r", ":ACTIVE:", "-b", "add,maximized_vert,maximized_horz"], check=False, timeout=3)
            return ToolResult(ok=True, tool="WINDOW_TILE_PRESET", summary="Maximized active window.")
        if p in {"left", "right", "split"}:
            pos = "0,0,0,960,1040" if p in {"left", "split"} else "0,960,0,960,1040"
            await asyncio.to_thread(subprocess.run, [wmctrl, "-r", ":ACTIVE:", "-b", "remove,maximized_vert,maximized_horz"], check=False, timeout=3)
            await asyncio.to_thread(subprocess.run, [wmctrl, "-r", ":ACTIVE:", "-e", pos], check=False, timeout=3)
            return ToolResult(ok=True, tool="WINDOW_TILE_PRESET", summary=f"Tiled active window ({p}).")
        return ToolResult(ok=False, tool="WINDOW_TILE_PRESET", summary="preset must be 'split', 'left', 'right', or 'maximize'.", error="Invalid preset.")

    async def system_media_ctrl(action: str = "volume", value: int = 50) -> ToolResult:
        act = (action or "volume").strip().lower()
        wpctl = shutil.which("wpctl")
        if act in {"mute", "unmute", "toggle_mute"}:
            if not wpctl:
                return ToolResult(ok=False, tool="SYSTEM_MEDIA_CTRL", summary="wpctl unavailable.", error="wpctl missing.")
            flag = "1" if act == "mute" else ("0" if act == "unmute" else "toggle")
            await asyncio.to_thread(subprocess.run, [wpctl, "set-mute", "@DEFAULT_AUDIO_SINK@", flag], check=False, timeout=3)
            return ToolResult(ok=True, tool="SYSTEM_MEDIA_CTRL", summary=f"Audio sink {act} applied.")
        if act == "volume":
            if not wpctl:
                return ToolResult(ok=False, tool="SYSTEM_MEDIA_CTRL", summary="wpctl unavailable.", error="wpctl missing.")
            pct = max(0, min(int(value), 100))
            await asyncio.to_thread(subprocess.run, [wpctl, "set-volume", "@DEFAULT_AUDIO_SINK@", f"{pct}%"], check=False, timeout=3)
            return ToolResult(ok=True, tool="SYSTEM_MEDIA_CTRL", summary=f"Set system volume to {pct}%.", data={"volume": pct})
        if act == "brightness":
            pct = max(10, min(int(value), 100))
            bl_dirs = list(Path("/sys/class/backlight").glob("*")) if Path("/sys/class/backlight").is_dir() else []
            if bl_dirs:
                bdir = bl_dirs[0]
                try:
                    max_b = int((bdir / "max_brightness").read_text().strip())
                    target_b = max(1, int(max_b * pct / 100))
                    (bdir / "brightness").write_text(str(target_b))
                    return ToolResult(ok=True, tool="SYSTEM_MEDIA_CTRL", summary=f"Set screen brightness to {pct}%.", data={"brightness": pct})
                except PermissionError:
                    pass
            xrandr = shutil.which("xrandr")
            if xrandr:
                out_res = await asyncio.to_thread(subprocess.run, [xrandr, "--listmonitors"], capture_output=True, text=True, check=False, timeout=3)
                lines = [ln.split()[-1] for ln in out_res.stdout.splitlines()[1:] if ln.strip()]
                if lines:
                    await asyncio.to_thread(subprocess.run, [xrandr, "--output", lines[0], "--brightness", f"{pct / 100:.2f}"], check=False, timeout=3)
                    return ToolResult(ok=True, tool="SYSTEM_MEDIA_CTRL", summary=f"Set display brightness to {pct}% via xrandr.", data={"brightness": pct})
            return ToolResult(ok=False, tool="SYSTEM_MEDIA_CTRL", summary="Brightness control requires backlight permissions or xrandr.", error="Unavailable.")
        return ToolResult(ok=False, tool="SYSTEM_MEDIA_CTRL", summary="action must be 'volume', 'mute', 'unmute', or 'brightness'.", error="Invalid action.")

    async def qr_generate(text: str, filename: str = "") -> ToolResult:
        clean = (text or "").strip()
        if not clean:
            return ToolResult(ok=False, tool="QR_GENERATE", summary="Text or URL is required.", error="Empty text.")
        from reportlab.graphics import renderSVG
        from reportlab.graphics.barcode.qr import QrCodeWidget
        from reportlab.graphics.shapes import Drawing

        raw_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", (filename or f"qr_{int(time.time())}.svg").strip())
        if not raw_name.lower().endswith(".svg"):
            raw_name = f"{raw_name}.svg"
        out_path = Path.home() / "Downloads" / raw_name

        def _render() -> None:
            qr = QrCodeWidget(clean)
            bounds = qr.getBounds()
            w = bounds[2] - bounds[0]
            h = bounds[3] - bounds[1]
            d = Drawing(180, 180, transform=[180.0 / w, 0, 0, 180.0 / h, 0, 0])
            d.add(qr)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            renderSVG.drawToFile(d, str(out_path))

        await asyncio.to_thread(_render)
        from urllib.parse import quote as _url_quote
        return ToolResult(
            ok=True,
            tool="QR_GENERATE",
            summary=f"Generated QR code at {out_path}.",
            data={"path": str(out_path), "artifact_url": f"/api/docs/view?path={_url_quote(str(out_path))}"},
        )

    _TEMPLATES_PATH = DATA_DIR / "prompt_templates.json"
    _DEFAULT_TEMPLATES = [
        {"name": "Debug Error", "prompt": "Analyze this error, find the root cause, and give the exact fix:"},
        {"name": "Tamil Summary", "prompt": "Summarize this clearly in casual Tanglish / Tamil:"},
        {"name": "Unit Tests", "prompt": "Write clean pytest unit tests for this code:"},
    ]

    async def prompt_templates(action: str = "list", name: str = "", prompt: str = "") -> ToolResult:
        items = json.loads(_TEMPLATES_PATH.read_text(encoding="utf-8")) if _TEMPLATES_PATH.is_file() else list(_DEFAULT_TEMPLATES)
        act = (action or "list").strip().lower()
        if act == "add" and name.strip() and prompt.strip():
            items = [it for it in items if it.get("name", "").lower() != name.strip().lower()]
            items.append({"name": name.strip(), "prompt": prompt.strip()})
            _TEMPLATES_PATH.parent.mkdir(parents=True, exist_ok=True)
            _TEMPLATES_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="PROMPT_TEMPLATES", summary=f"Saved template '{name.strip()}'.", data={"templates": items})
        if act == "remove" and name.strip():
            items = [it for it in items if it.get("name", "").lower() != name.strip().lower()]
            _TEMPLATES_PATH.parent.mkdir(parents=True, exist_ok=True)
            _TEMPLATES_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="PROMPT_TEMPLATES", summary=f"Removed template '{name.strip()}'.", data={"templates": items})
        return ToolResult(ok=True, tool="PROMPT_TEMPLATES", summary=f"{len(items)} prompt template(s) available.", data={"templates": items})

    async def watchdog_alert(cpu_threshold: int = 90, ram_threshold: int = 90) -> ToolResult:
        import psutil
        cpu = psutil.cpu_percent(interval=0.2)
        ram = psutil.virtual_memory().percent
        alerts: list[str] = []
        if cpu >= cpu_threshold:
            alerts.append(f"High CPU usage: {cpu:.1f}%")
        if ram >= ram_threshold:
            alerts.append(f"High RAM usage: {ram:.1f}%")
        crashed = [k for k, info in _DEV_SERVERS.items() if info["proc"].poll() not in (None, 0)]
        if crashed:
            alerts.append(f"Crashed dev server(s): {', '.join(crashed)}")
        return ToolResult(
            ok=True,
            tool="WATCHDOG_ALERT",
            summary="Alerts: " + "; ".join(alerts) if alerts else f"All healthy (CPU {cpu:.1f}%, RAM {ram:.1f}%).",
            data={"cpu": cpu, "ram": ram, "crashed_servers": crashed, "alerts": alerts},
        )

    async def pdf_toolkit(action: str, inputs: Any, output_path: str = "", page_range: str = "1-2") -> ToolResult:
        act = (action or "").strip().lower()
        in_list = inputs if isinstance(inputs, list) else [s.strip() for s in str(inputs or "").split(",") if s.strip()]
        if not in_list:
            return ToolResult(ok=False, tool="PDF_TOOLKIT", summary="Provide input file path(s).", error="Missing inputs.")
        try:
            resolved_in = [_safe_home_path(p) for p in in_list]
            for rp in resolved_in:
                if not rp.is_file():
                    return ToolResult(ok=False, tool="PDF_TOOLKIT", summary=f"File not found: {rp}", error="Not found.")
            out_p = _safe_home_path(output_path, Path.home() / "Downloads" / f"paradox_{act}_{int(time.time())}.pdf")
            if not out_p.name.lower().endswith(".pdf"):
                out_p = out_p.with_suffix(".pdf")
        except ValueError as exc:
            return ToolResult(ok=False, tool="PDF_TOOLKIT", summary=str(exc), error=str(exc))

        def _run() -> str:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if act == "merge":
                from pypdf import PdfReader, PdfWriter
                writer = PdfWriter()
                for p in resolved_in:
                    for page in PdfReader(str(p)).pages:
                        writer.add_page(page)
                with out_p.open("wb") as f:
                    writer.write(f)
                return f"Merged {len(resolved_in)} PDF(s) into {out_p}."
            if act == "split":
                from pypdf import PdfReader, PdfWriter
                reader = PdfReader(str(resolved_in[0]))
                writer = PdfWriter()
                parts = page_range.replace(" ", "").split("-")
                s = max(1, int(parts[0]))
                e = min(len(reader.pages), int(parts[1]) if len(parts) > 1 else s)
                for idx in range(s - 1, e):
                    writer.add_page(reader.pages[idx])
                with out_p.open("wb") as f:
                    writer.write(f)
                return f"Extracted pages {s}-{e} into {out_p}."
            if act == "images_to_pdf":
                from PIL import Image
                imgs = [Image.open(p).convert("RGB") for p in resolved_in]
                imgs[0].save(str(out_p), save_all=True, append_images=imgs[1:])
                return f"Converted {len(imgs)} image(s) into {out_p}."
            raise ValueError("action must be 'merge', 'split', or 'images_to_pdf'.")

        try:
            msg = await asyncio.to_thread(_run)
            return ToolResult(ok=True, tool="PDF_TOOLKIT", summary=msg, data={"path": str(out_p)})
        except Exception as exc:
            return ToolResult(ok=False, tool="PDF_TOOLKIT", summary=str(exc), error=str(exc))

    _HABITS_PATH = DATA_DIR / "habits.json"

    async def habit_tracker(action: str = "list", name: str = "") -> ToolResult:
        from datetime import timedelta
        items: dict[str, Any] = json.loads(_HABITS_PATH.read_text(encoding="utf-8")) if _HABITS_PATH.is_file() else {}
        act = (action or "list").strip().lower()
        today = datetime.now().strftime("%Y-%m-%d")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        key = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "").strip().lower()).strip("_")

        if act in {"log", "done", "check"} and key:
            rec = items.get(key) or {"name": name.strip(), "streak": 0, "total": 0, "last_date": ""}
            if rec["last_date"] == today:
                return ToolResult(ok=True, tool="HABIT_TRACKER", summary=f"Habit '{rec['name']}' already logged today (streak: {rec['streak']} day(s)).", data={"habit": rec})
            rec["streak"] = (rec["streak"] + 1) if rec["last_date"] == yesterday else 1
            rec["total"] = int(rec.get("total", 0)) + 1
            rec["last_date"] = today
            items[key] = rec
            _HABITS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _HABITS_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="HABIT_TRACKER", summary=f"Logged '{rec['name']}'! Current streak: {rec['streak']} day(s) (total: {rec['total']}).", data={"habit": rec})

        if act == "remove" and key and key in items:
            del items[key]
            _HABITS_PATH.write_text(json.dumps(items, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="HABIT_TRACKER", summary=f"Removed habit '{name.strip()}'.")

        return ToolResult(ok=True, tool="HABIT_TRACKER", summary=f"Tracking {len(items)} habit(s).", data={"habits": list(items.values())})

    _SNIPPETS_PATH = DATA_DIR / "snippets.json"

    async def snippet_save(name: str, code: str, language: str = "python", tags: str = "") -> ToolResult:
        if not name.strip() or not code.strip():
            return ToolResult(ok=False, tool="SNIPPET_SAVE", summary="name and code are required.", error="Missing fields.")
        items: list[dict[str, Any]] = json.loads(_SNIPPETS_PATH.read_text(encoding="utf-8")) if _SNIPPETS_PATH.is_file() else []
        items = [it for it in items if it.get("name", "").lower() != name.strip().lower()]
        entry = {
            "name": name.strip(),
            "language": (language or "python").strip().lower(),
            "tags": [t.strip().lower() for t in tags.split(",") if t.strip()],
            "code": code[:12000],
            "saved_at": datetime.now(timezone.utc).isoformat(),
        }
        items.insert(0, entry)
        _SNIPPETS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SNIPPETS_PATH.write_text(json.dumps(items[:200], ensure_ascii=False, indent=2), encoding="utf-8")
        return ToolResult(ok=True, tool="SNIPPET_SAVE", summary=f"Saved {entry['language']} snippet '{entry['name']}'.", data={"snippet": entry})

    async def snippet_search(query: str = "", language: str = "", limit: int = 8) -> ToolResult:
        items: list[dict[str, Any]] = json.loads(_SNIPPETS_PATH.read_text(encoding="utf-8")) if _SNIPPETS_PATH.is_file() else []
        q = (query or "").strip().lower()
        lang = (language or "").strip().lower()
        matched = [
            it for it in items
            if (not lang or it.get("language") == lang)
            and (not q or q in (f"{it.get('name', '')} {it.get('code', '')} {' '.join(it.get('tags') or [])}").lower())
        ][:max(1, min(int(limit), 20))]
        return ToolResult(ok=True, tool="SNIPPET_SEARCH", summary=f"Found {len(matched)} snippet(s).", data={"snippets": matched})

    async def temp_cleanup(older_than_days: int = 7, _confirmed: bool = False) -> ToolResult:
        uploads_dir = Path.home() / "Downloads" / "paradox_uploads"
        cutoff = time.time() - max(0, int(older_than_days)) * 86400
        candidates: list[Path] = []
        if uploads_dir.is_dir():
            for p in uploads_dir.iterdir():
                if p.is_file() and p.stat().st_mtime <= cutoff:
                    candidates.append(p)
        if not candidates:
            return ToolResult(ok=True, tool="TEMP_CLEANUP", summary="No old temporary upload files to clean.", data={"deleted": 0})
        total_kb = sum(p.stat().st_size for p in candidates) // 1024
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="TEMP_CLEANUP",
                summary=f"Confirmation required to delete {len(candidates)} old upload(s) ({total_kb} KB).",
                requires_confirmation=True,
                confirmation_prompt=f"Delete {len(candidates)} file(s) ({total_kb} KB) from paradox_uploads older than {older_than_days} day(s)?",
                data={"count": len(candidates), "kb": total_kb},
            )
        for p in candidates:
            p.unlink(missing_ok=True)
        return ToolResult(ok=True, tool="TEMP_CLEANUP", summary=f"Cleaned {len(candidates)} temporary file(s) ({total_kb} KB).", data={"deleted": len(candidates), "kb": total_kb})

    async def calc_convert(expression: str = "", value: float | None = None, from_unit: str = "", to_unit: str = "") -> ToolResult:
        import math
        import operator

        if expression.strip():
            ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod, ast.USub: operator.neg}

            def _eval(node: ast.AST) -> float:
                if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
                    return float(node.value)
                if isinstance(node, ast.BinOp) and type(node.op) in ops:
                    return ops[type(node.op)](_eval(node.left), _eval(node.right))
                if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
                    return ops[type(node.op)](_eval(node.operand))
                raise ValueError("Unsupported math expression.")

            try:
                tree = ast.parse(expression.strip(), mode="eval")
                res = _eval(tree.body)
                out = int(res) if res.is_integer() else round(res, 6)
                return ToolResult(ok=True, tool="CALC_CONVERT", summary=f"{expression.strip()} = {out}", data={"result": out})
            except Exception as exc:
                return ToolResult(ok=False, tool="CALC_CONVERT", summary=str(exc), error=str(exc))

        if value is not None and from_unit.strip() and to_unit.strip():
            v = float(value)
            fu, tu = from_unit.strip().lower(), to_unit.strip().lower()
            if {fu, tu} <= {"c", "f", "k"}:
                c = v if fu == "c" else ((v - 32) * 5 / 9 if fu == "f" else v - 273.15)
                res = c if tu == "c" else (c * 9 / 5 + 32 if tu == "f" else c + 273.15)
            else:
                factors = {
                    "b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4,
                    "m": 1, "km": 1000, "mi": 1609.344, "ft": 0.3048,
                    "g": 1, "kg": 1000, "lb": 453.592,
                    "s": 1, "min": 60, "hr": 3600, "day": 86400,
                }
                if fu not in factors or tu not in factors:
                    return ToolResult(ok=False, tool="CALC_CONVERT", summary=f"Unsupported unit conversion: {fu} -> {tu}.", error="Unsupported units.")
                res = v * factors[fu] / factors[tu]
            out = round(res, 4)
            return ToolResult(ok=True, tool="CALC_CONVERT", summary=f"{v:g} {fu} = {out:g} {tu}", data={"result": out, "unit": tu})

        return ToolResult(ok=False, tool="CALC_CONVERT", summary="Provide a math expression or value + from_unit + to_unit.", error="Missing input.")

    _EW_PATH = DATA_DIR / "emergency_watch.json"

    async def emergency_watch(
        action: str = "status",
        keyword: str = "",
        vip: str = "",
        ntfy_topic: str = "",
    ) -> ToolResult:
        cfg = (
            json.loads(_EW_PATH.read_text(encoding="utf-8"))
            if _EW_PATH.is_file()
            else {"enabled": False, "keywords": ["urgent", "emergency", "asap", "otp", "exam", "server down", "call me"], "vips": [], "ntfy_topic": ""}
        )
        act = (action or "status").strip().lower()
        if act in {"enable", "on"}:
            cfg["enabled"] = True
        elif act in {"disable", "off"}:
            cfg["enabled"] = False
        if keyword.strip():
            kw = keyword.strip().lower()
            if kw not in cfg["keywords"]:
                cfg["keywords"].append(kw)
        if vip.strip():
            v = vip.strip().lower()
            if v not in cfg["vips"]:
                cfg["vips"].append(v)
        if ntfy_topic.strip():
            cfg["ntfy_topic"] = ntfy_topic.strip()
        if act in {"enable", "on", "disable", "off"} or keyword.strip() or vip.strip() or ntfy_topic.strip():
            _EW_PATH.parent.mkdir(parents=True, exist_ok=True)
            _EW_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        if act == "check_now":
            from paradox.system.routines import check_emergency_watch_sync
            cfg["enabled"] = True
            _EW_PATH.parent.mkdir(parents=True, exist_ok=True)
            _EW_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            alerts = await asyncio.to_thread(check_emergency_watch_sync, min_interval_sec=0)
            return ToolResult(ok=True, tool="EMERGENCY_WATCH", summary=f"Checked emergency messages/emails: {len(alerts)} new alert(s).", data={"alerts": alerts, "config": cfg})
        return ToolResult(
            ok=True,
            tool="EMERGENCY_WATCH",
            summary=f"Emergency Watch is {'ON' if cfg['enabled'] else 'OFF'} ({len(cfg['vips'])} VIP(s), {len(cfg['keywords'])} keyword(s)).",
            data={"config": cfg},
        )

    registry.register(ToolSpec(name="EMERGENCY_WATCH", category="system", description="Configure or run background emergency monitoring for urgent emails/phone notifications (VIPs, keywords, ntfy phone push)", parameters={"action": "'status', 'enable', 'disable', or 'check_now'", "keyword": "optional emergency keyword to add", "vip": "optional VIP name/email to add", "ntfy_topic": "optional ntfy.sh topic to ring your phone"}, handler=emergency_watch))
    registry.register(ToolSpec(name="HABIT_TRACKER", category="reminder", description="Log daily study/coding/workout habits and track streaks", parameters={"action": "'log', 'list', or 'remove'", "name": "habit name"}, handler=habit_tracker))
    registry.register(ToolSpec(name="SNIPPET_SAVE", category="developer", description="Save a reusable code snippet with language and tags into your snippet vault", parameters={"name": "snippet title", "code": "code content", "language": "python/js/bash/sql", "tags": "optional tags"}, required_params=("name", "code"), handler=snippet_save))
    registry.register(ToolSpec(name="SNIPPET_SEARCH", category="developer", description="Search saved code snippets by keyword or language", parameters={"query": "keyword", "language": "optional language", "limit": "max items"}, handler=snippet_search))
    registry.register(ToolSpec(name="TEMP_CLEANUP", category="system", description="Preview and remove old uploaded files from ~/Downloads/paradox_uploads (confirmation-gated)", parameters={"older_than_days": "age threshold in days (default 7)"}, requires_confirmation=True, handler=temp_cleanup))
    registry.register(ToolSpec(name="CALC_CONVERT", category="system", description="Evaluate exact math expressions or convert units (data sizes, temp, length, weight, time)", parameters={"expression": "optional math expression (e.g. '2**10 * 5')", "value": "optional numeric value", "from_unit": "source unit", "to_unit": "target unit"}, handler=calc_convert))
    registry.register(ToolSpec(name="SYSTEM_MEDIA_CTRL", category="system", description="Control system audio volume, mute/unmute, or screen brightness", parameters={"action": "'volume', 'mute', 'unmute', or 'brightness'", "value": "0-100 percentage"}, handler=system_media_ctrl))
    registry.register(ToolSpec(name="QR_GENERATE", category="system", description="Generate a scannable QR code SVG image from a URL or text", parameters={"text": "URL or text to encode", "filename": "optional .svg filename"}, required_params=("text",), handler=qr_generate))
    registry.register(ToolSpec(name="PROMPT_TEMPLATES", category="system", description="List, add, or remove reusable quick prompt templates", parameters={"action": "'list', 'add', or 'remove'", "name": "template label", "prompt": "template text"}, handler=prompt_templates))
    registry.register(ToolSpec(name="WATCHDOG_ALERT", category="system", description="Check CPU/RAM spikes and crashed local dev servers", parameters={"cpu_threshold": "CPU % alert threshold", "ram_threshold": "RAM % alert threshold"}, handler=watchdog_alert))
    registry.register(ToolSpec(name="PDF_TOOLKIT", category="document", description="Merge PDFs, split a page range, or convert images to a single PDF", parameters={"action": "'merge', 'split', or 'images_to_pdf'", "inputs": "list of file paths", "output_path": "optional output PDF path", "page_range": "e.g. '1-3' for split"}, required_params=("action", "inputs"), handler=pdf_toolkit))
    registry.register(ToolSpec(name="APP_SHORTCUTS", category="system", description="List, add, open, or remove quick app/URL shortcuts", parameters={"action": "'list', 'add', 'open', or 'remove'", "name": "shortcut name", "target": "URL or path"}, handler=app_shortcuts))
    registry.register(ToolSpec(name="GET_WEATHER", category="web", description="Get live weather conditions for your location or a specified city", parameters={"location": "optional city name"}, handler=get_weather))
    registry.register(ToolSpec(name="WINDOW_TILE_PRESET", category="apps", description="Snap the active window using a tiling preset ('split', 'left', 'right', 'maximize')", parameters={"preset": "'split', 'left', 'right', or 'maximize'"}, handler=window_tile_preset))
    registry.register(ToolSpec(name="PARADOX_BACKUP", category="system", description="Export PARADOX database, settings, bookmarks, and profiles into a portable backup ZIP", parameters={"output_dir": "output folder (default ~/Downloads)"}, handler=paradox_backup))
