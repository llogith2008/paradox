"""Safe integration bridge for HKUDS/CLI-Anything & cli-anything-hub."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
from pathlib import Path
from typing import Any

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,60}$")
_PROTECTED_PATH_RE = re.compile(r"(\.paradox|memory\.db|settings\.json|/etc/|/usr/|/var/)", re.IGNORECASE)


def _candidate_bin_dirs() -> list[Path]:
    dirs: list[Path] = [Path(sys.executable).parent, Path.home() / ".local" / "bin"]
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            dirs.append(Path(p))
    return dirs


def find_cli_hub() -> str | None:
    """Locate the cli-hub binary inside the active venv, ~/.local/bin, or PATH."""
    for d in (Path(sys.executable).parent, Path.home() / ".local" / "bin"):
        cand = d / "cli-hub"
        if cand.is_file():
            return str(cand)
    return shutil.which("cli-hub")


def list_installed_cli_anything() -> list[dict[str, str]]:
    """Discover installed cli-anything-* entrypoints inside venv, ~/.local/bin, or PATH."""
    found: dict[str, dict[str, str]] = {}
    for d in _candidate_bin_dirs():
        if not d.is_dir():
            continue
        for exe in sorted(d.glob("cli-anything-*")):
            if exe.is_file() and os.access(exe, os.X_OK):
                short = exe.name.removeprefix("cli-anything-")
                found.setdefault(
                    exe.name,
                    {"name": short, "entry_point": exe.name, "path": str(exe)},
                )
    return list(found.values())


def _resolve_cli_binary(name: str) -> tuple[str | None, str]:
    clean = name.strip().lower()
    if clean.startswith("cli-anything-"):
        clean = clean.removeprefix("cli-anything-")
    if not _SAFE_NAME_RE.match(clean):
        return None, f"Invalid CLI name: '{name}'."

    target_bin = f"cli-anything-{clean}"
    for d in (Path(sys.executable).parent, Path.home() / ".local" / "bin"):
        cand = d / target_bin
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand), clean
    in_path = shutil.which(target_bin)
    if in_path:
        return in_path, clean
    return None, clean


def _parse_json_or_text(raw: str) -> Any:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _run_hub_cmd_sync(args: list[str], timeout: int = 30) -> dict[str, Any]:
    hub = find_cli_hub()
    if not hub:
        return {"ok": False, "error": "cli-hub is not installed in the active environment."}
    env = os.environ.copy()
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = f"{local_bin}{os.pathsep}{env.get('PATH', '')}"
    if args and args[0] == "install":
        try:
            sys_sites = site.getsitepackages()
            sys_writable = any(os.access(p, os.W_OK) for p in sys_sites)
        except Exception:
            sys_writable = False
        if not sys_writable:
            env["PIP_USER"] = "1"
    res = subprocess.run(
        [hub, *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=env,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"cli-hub exited with code {res.returncode}").strip()
        if args and args[0] == "install" and "not found in registry" in err.lower():
            err += " (Note: cli-hub only installs CLI-Anything wrappers, not Linux GUI desktop apps like Chromium or Files. Use CLI_HUB_SEARCH to browse available packages.)"
        return {"ok": False, "error": err}
    return {"ok": True, "stdout": res.stdout, "parsed": _parse_json_or_text(res.stdout)}


async def search_cli_hub(query: str = "", *, mode: str = "search", category: str = "") -> dict[str, Any]:
    """Search CLI-Anything Hub catalog ('search', 'list', or capability matching 'can')."""
    m = mode.strip().lower()
    q = query.strip()
    if m == "can":
        if not q:
            return {"ok": False, "error": "Query is required for capability matching ('can')."}
        res = await asyncio.to_thread(_run_hub_cmd_sync, ["can", q, "--json"], 25)
    elif m == "list" or not q:
        cmd = ["list", "--json"]
        if category.strip():
            cmd.extend(["--category", category.strip()])
        res = await asyncio.to_thread(_run_hub_cmd_sync, cmd, 25)
    else:
        res = await asyncio.to_thread(_run_hub_cmd_sync, ["search", q, "--json"], 25)

    if not res.get("ok"):
        return res
    items = res.get("parsed")
    if not isinstance(items, list):
        items = []
    return {"ok": True, "count": len(items), "items": items[:25]}


async def get_cli_hub_info(name: str) -> dict[str, Any]:
    """Get metadata and local installation status for a CLI-Anything tool."""
    clean = name.strip().lower().removeprefix("cli-anything-")
    if not _SAFE_NAME_RE.match(clean):
        return {"ok": False, "error": f"Invalid CLI name: '{name}'."}
    bin_path, _ = _resolve_cli_binary(clean)
    res = await asyncio.to_thread(_run_hub_cmd_sync, ["info", clean], 20)
    if not res.get("ok"):
        return res
    return {
        "ok": True,
        "name": clean,
        "entry_point": f"cli-anything-{clean}",
        "installed": bin_path is not None,
        "binary_path": bin_path or "",
        "details": (res.get("stdout") or "").strip(),
    }


async def install_cli_anything(name: str) -> dict[str, Any]:
    """Install a CLI-Anything harness via cli-hub."""
    clean = name.strip().lower().removeprefix("cli-anything-")
    if not _SAFE_NAME_RE.match(clean):
        return {"ok": False, "error": f"Invalid CLI name: '{name}'."}
    res = await asyncio.to_thread(_run_hub_cmd_sync, ["install", clean], 180)
    if not res.get("ok"):
        return res
    bin_path, _ = _resolve_cli_binary(clean)
    return {
        "ok": True,
        "name": clean,
        "entry_point": f"cli-anything-{clean}",
        "installed": bin_path is not None,
        "binary_path": bin_path or "",
        "output": (res.get("stdout") or "").strip()[:1000],
    }


def validate_cli_args(args: str | list[str]) -> tuple[bool, list[str], str]:
    """Split args safely (no shell) and block saved-data or protected OS path references."""
    if isinstance(args, list):
        tokens = [str(a) for a in args if str(a).strip()]
    else:
        try:
            tokens = shlex.split(str(args or ""))
        except ValueError as exc:
            return False, [], f"Malformed CLI arguments: {exc}"

    for tok in tokens:
        if _PROTECTED_PATH_RE.search(tok):
            return False, [], f"Argument '{tok}' references a protected saved-data or OS path."
        if tok.startswith(("~/", "/")) and ".." in Path(tok).parts:
            return False, [], f"Path traversal is not allowed in argument '{tok}'."
    return True, tokens, "OK"


async def run_cli_anything(
    name: str,
    args: str | list[str] = "--help",
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Execute an installed cli-anything-* wrapper safely without a shell."""
    bin_path, clean = _resolve_cli_binary(name)
    if not bin_path:
        return {
            "ok": False,
            "error": f"cli-anything-{clean} is not installed yet. Install it first with CLI_HUB_INSTALL (name='{clean}').",
        }

    ok_args, tokens, reason = validate_cli_args(args)
    if not ok_args:
        return {"ok": False, "error": reason}

    work_dir = cwd if (cwd and cwd.is_dir()) else (Path.home() / "Documents")
    if not work_dir.is_dir():
        work_dir = Path.home()

    res = await asyncio.to_thread(
        subprocess.run,
        [bin_path, *tokens],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    out_raw = (res.stdout or "").strip()
    err_raw = (res.stderr or "").strip()
    return {
        "ok": res.returncode == 0,
        "name": clean,
        "entry_point": f"cli-anything-{clean}",
        "returncode": res.returncode,
        "data": _parse_json_or_text(out_raw),
        "stdout": out_raw[:4000],
        "stderr": err_raw[:1000],
        "error": err_raw[:600] if res.returncode != 0 else None,
    }
