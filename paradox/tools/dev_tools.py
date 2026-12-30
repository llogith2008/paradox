"""Developer & Coding Helper tools (scoped to project directory; protects personal saved files)."""

from __future__ import annotations

import ast
import asyncio
import difflib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from paradox.config import DATA_DIR, PLUGINS_DIR
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_DEFAULT_PROJECT = Path(__file__).resolve().parent.parent.parent
_GITHUB_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def _resolve_safe_home_path(raw_path: str) -> Path:
    raw = (raw_path or "").strip()
    if not raw:
        raise ValueError("Path is required.")
    target = Path(os.path.expanduser(raw)).resolve()
    home = Path.home().resolve()
    if target != home and home not in target.parents:
        raise ValueError("Path must be inside your home directory.")
    if target == DATA_DIR.resolve() or DATA_DIR.resolve() in target.parents:
        raise ValueError("Access to ~/.paradox saved data directory is excluded by safety policy.")
    return target


def _resolve_project_dir(project_dir: str) -> Path:
    raw = (project_dir or "").strip()
    default_root = _DEFAULT_PROJECT.resolve()
    target = Path(os.path.expanduser(raw)).resolve() if raw else default_root
    home = Path.home().resolve()
    if target != default_root and target != home and home not in target.parents:
        raise ValueError("Project directory must be inside your home directory (or the PARADOX project root).")
    if target == DATA_DIR.resolve() or DATA_DIR.resolve() in target.parents:
        raise ValueError("Access to ~/.paradox saved data directory is excluded by safety policy.")
    if not target.is_dir():
        raise ValueError(f"Project directory not found: {target}")
    return target


def register_dev_tools(
    registry: ToolRegistry,
    *,
    plugins_dir: Path = PLUGINS_DIR,
    router: Any = None,
    node_bridge: Any | None = None,
) -> None:
    """Register developer, multi-file project, and GitHub plugin tools."""

    async def code_diagnose(project_dir: str = "") -> ToolResult:
        try:
            proj = _resolve_project_dir(project_dir)
        except ValueError as exc:
            return ToolResult(ok=False, tool="CODE_DIAGNOSE", summary=str(exc), error=str(exc))

        git = shutil.which("git")
        git_status = ""
        git_diff = ""
        if git and (proj / ".git").exists():
            st = await asyncio.to_thread(subprocess.run, [git, "status", "--short"], cwd=str(proj), capture_output=True, text=True, check=False, timeout=8)
            df = await asyncio.to_thread(subprocess.run, [git, "diff", "--stat"], cwd=str(proj), capture_output=True, text=True, check=False, timeout=8)
            git_status = st.stdout.strip()
            git_diff = df.stdout.strip()
        files_count = sum(1 for _ in proj.glob("*.py")) + sum(1 for _ in proj.glob("src/*.py"))
        return ToolResult(
            ok=True,
            tool="CODE_DIAGNOSE",
            summary=f"Project '{proj.name}': " + (f"git changes:\n{git_status}" if git_status else "working tree clean / no pending git edits."),
            data={"project_dir": str(proj), "git_status": git_status, "git_diff": git_diff, "root_py_files": files_count},
        )

    async def code_test(project_dir: str = "", test_target: str = "") -> ToolResult:
        try:
            proj = _resolve_project_dir(project_dir)
        except ValueError as exc:
            return ToolResult(ok=False, tool="CODE_TEST", summary=str(exc), error=str(exc))

        venv_pytest = proj / ".venv" / "bin" / "pytest"
        pytest_bin = str(venv_pytest) if venv_pytest.exists() else shutil.which("pytest")
        if not pytest_bin:
            return ToolResult(ok=False, tool="CODE_TEST", summary="pytest is not available in project .venv or PATH.", error="pytest missing.")

        cmd = [pytest_bin, "-q"]
        if test_target.strip():
            cmd.append(test_target.strip())

        res = await asyncio.to_thread(
            subprocess.run,
            cmd,
            cwd=str(proj),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        tail = "\n".join((res.stdout or res.stderr).splitlines()[-12:])
        return ToolResult(
            ok=res.returncode == 0,
            tool="CODE_TEST",
            summary=f"Tests {'passed' if res.returncode == 0 else 'failed'} in {proj.name}: {tail}",
            error=None if res.returncode == 0 else tail,
            data={"returncode": res.returncode, "output_tail": tail},
        )

    async def grep_files(pattern: str, project_dir: str = "", glob_ext: str = ".py") -> ToolResult:
        try:
            proj = _resolve_project_dir(project_dir)
        except ValueError as exc:
            return ToolResult(ok=False, tool="GREP_FILES", summary=str(exc), error=str(exc))
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            return ToolResult(ok=False, tool="GREP_FILES", summary=f"Invalid regex: {exc}", error=str(exc))

        matches: list[dict[str, Any]] = []
        ext = glob_ext.strip()
        for root, dirs, files in os.walk(proj):
            dirs[:] = [d for d in dirs if d not in {".git", ".venv", "__pycache__", "node_modules"}]
            for fname in files:
                if ext and not fname.endswith(ext):
                    continue
                fpath = Path(root) / fname
                try:
                    for lineno, line in enumerate(fpath.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
                        if rx.search(line):
                            matches.append({"file": str(fpath.relative_to(proj)), "line": lineno, "text": line.strip()[:140]})
                            if len(matches) >= 35:
                                break
                except Exception:
                    continue
                if len(matches) >= 35:
                    break
        preview = "\n".join(f"{m['file']}:{m['line']}: {m['text']}" for m in matches[:12])
        return ToolResult(
            ok=True,
            tool="GREP_FILES",
            summary=f"Found {len(matches)} match(es) for '{pattern}' in {proj.name}." + (f"\n{preview}" if preview else ""),
            data={"matches": matches},
        )

    async def repo_map(project_dir: str = "", max_files: int = 30) -> ToolResult:
        try:
            proj = _resolve_project_dir(project_dir)
        except ValueError as exc:
            return ToolResult(ok=False, tool="REPO_MAP", summary=str(exc), error=str(exc))

        outline: list[str] = []
        for root, dirs, files in os.walk(proj):
            dirs[:] = sorted(d for d in dirs if d not in {".git", ".venv", "__pycache__", "node_modules", "tests"})
            for fname in sorted(files):
                if not fname.endswith(".py"):
                    continue
                fpath = Path(root) / fname
                try:
                    tree = ast.parse(fpath.read_text(encoding="utf-8"))
                    syms = [
                        f"{'class' if isinstance(n, ast.ClassDef) else 'def'} {n.name}"
                        for n in tree.body
                        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    ]
                    if syms:
                        outline.append(f"{fpath.relative_to(proj)}: {', '.join(syms[:10])}")
                except Exception:
                    continue
                if len(outline) >= max_files:
                    break
            if len(outline) >= max_files:
                break
        return ToolResult(
            ok=True,
            tool="REPO_MAP",
            summary=f"Repo map ({len(outline)} Python modules) for {proj.name}:\n" + "\n".join(outline[:20]),
            data={"modules": outline},
        )

    async def code_exec(code: str, language: str = "python", project_dir: str = "", _confirmed: bool = False) -> ToolResult:
        if not code.strip():
            return ToolResult(ok=False, tool="CODE_EXEC", summary="Code snippet cannot be empty.", error="Empty code.")
        use_laptop = bool(
            node_bridge is not None
            and (node_bridge.should_use_laptop() if hasattr(node_bridge, "should_use_laptop") else node_bridge.is_remote_target_active())
        )
        if use_laptop:
            if not node_bridge.is_remote_target_active():
                msg = node_bridge.laptop_unavailable_error() if hasattr(node_bridge, "laptop_unavailable_error") else "Paired laptop is not connected."
                return ToolResult(ok=False, tool="CODE_EXEC", summary=msg, error=msg)
            if not _confirmed:
                return ToolResult(
                    ok=False,
                    tool="CODE_EXEC",
                    summary=f"Confirmation required before executing {language} snippet on paired laptop.",
                    requires_confirmation=True,
                    confirmation_prompt=f"Execute {language} code on paired laptop?",
                    data={"language": language, "preview": code[:160]},
                )
            lang_l = language.strip().lower()
            if lang_l in {"bash", "sh", "powershell", "ps", "shell", "cmd"}:
                cmd_str = code
                shell_hint = "powershell" if lang_l in {"powershell", "ps"} else ("bash" if lang_l in {"bash", "sh"} else "")
            else:
                escaped_py = code.replace('"', '\\"')
                cmd_str = f'python -c "{escaped_py}"'
                shell_hint = ""
            res = await node_bridge.terminal_exec(
                cmd_str,
                session_id="code_exec",
                cwd=project_dir.strip(),
                shell=shell_hint,
                timeout_ms=30_000,
                confirmed=True,
            )
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            out = ((str(data.get("stdout") or "")) + ("\n" + str(data.get("stderr") or "") if data.get("stderr") else "")).strip()[:2000]
            ok = bool(res.get("ok"))
            return ToolResult(
                ok=ok,
                tool="CODE_EXEC",
                summary=f"Paired laptop {language} exited ({data.get('exit_code', 0 if ok else 1)}):\n{out}" if out else f"Paired laptop {language} exited ({data.get('exit_code', 0 if ok else 1)}).",
                error=None if ok else (str(res.get("error") or out or "Execution failed.")),
                data={"device_id": res.get("device_id", ""), "returncode": data.get("exit_code"), "output": out, "remote": True},
            )
        try:
            proj = _resolve_project_dir(project_dir)
        except ValueError as exc:
            return ToolResult(ok=False, tool="CODE_EXEC", summary=str(exc), error=str(exc))
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CODE_EXEC",
                summary=f"Confirmation required before executing sandboxed {language} snippet in {proj.name}.",
                requires_confirmation=True,
                confirmation_prompt=f"Execute {language} code inside rootless bwrap sandbox ({proj.name})?",
                data={"language": language, "preview": code[:160]},
            )

        bwrap = shutil.which("bwrap")
        lang_l = language.strip().lower()
        if lang_l in {"bash", "sh"}:
            inner = ["bash", "-c", code]
        else:
            venv_py = proj / ".venv" / "bin" / "python3"
            py_bin = str(venv_py) if venv_py.exists() else "python3"
            inner = [py_bin, "-c", code]

        if bwrap:
            cmd = [
                bwrap,
                "--ro-bind", "/usr", "/usr",
                "--ro-bind-try", "/lib", "/lib",
                "--ro-bind-try", "/lib64", "/lib64",
                "--ro-bind-try", "/bin", "/bin",
                "--tmpfs", "/tmp",
                "--ro-bind", str(proj), str(proj),
                "--proc", "/proc",
                "--dev", "/dev",
                "--unshare-net",
                "--die-with-parent",
                "--chdir", str(proj),
                *inner,
            ]
        else:
            cmd = inner

        res = await asyncio.to_thread(subprocess.run, cmd, cwd=str(proj), capture_output=True, text=True, check=False, timeout=15)
        out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()[:2000]
        return ToolResult(
            ok=res.returncode == 0,
            tool="CODE_EXEC",
            summary=f"Sandboxed {language} exited ({res.returncode}):\n{out}" if out else f"Sandboxed {language} exited ({res.returncode}).",
            error=None if res.returncode == 0 else out,
            data={"returncode": res.returncode, "output": out, "sandboxed": bool(bwrap)},
        )

    async def edit_file_tool(path: str, target: str, replacement: str) -> ToolResult:
        try:
            fp = _resolve_safe_home_path(path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="EDIT_FILE", summary=str(exc), error=str(exc))
        if not fp.is_file():
            return ToolResult(ok=False, tool="EDIT_FILE", summary=f"File not found: {fp}", error="File not found.")
        if not target:
            return ToolResult(ok=False, tool="EDIT_FILE", summary="target text cannot be empty.", error="Empty target.")
        content = await asyncio.to_thread(fp.read_text, encoding="utf-8", errors="replace")
        count = content.count(target)
        if count == 0:
            return ToolResult(ok=False, tool="EDIT_FILE", summary=f"Target snippet not found in {fp.name}.", error="Target not found.")
        if count > 1:
            return ToolResult(ok=False, tool="EDIT_FILE", summary=f"Target matched {count} times in {fp.name}; provide more context.", error="Ambiguous target.")
        updated = content.replace(target, replacement, 1)
        undo_path = DATA_DIR / "edit_undo_stack.json"
        try:
            stack = json.loads(undo_path.read_text(encoding="utf-8")) if undo_path.is_file() else []
            if not isinstance(stack, list):
                stack = []
            stack.append({"path": str(fp), "previous": content})
            undo_path.parent.mkdir(parents=True, exist_ok=True)
            undo_path.write_text(json.dumps(stack[-20:], ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        diff_lines = list(difflib.unified_diff(content.splitlines(), updated.splitlines(), fromfile=fp.name, tofile=fp.name, lineterm="", n=2))
        await asyncio.to_thread(fp.write_text, updated, encoding="utf-8")
        return ToolResult(
            ok=True,
            tool="EDIT_FILE",
            summary=f"Patched {fp} (1 replacement).",
            data={"path": str(fp), "bytes": len(updated.encode("utf-8")), "diff": "\n".join(diff_lines[:30])},
        )

    async def edit_undo_tool(path: str = "") -> ToolResult:
        undo_path = DATA_DIR / "edit_undo_stack.json"
        if not undo_path.is_file():
            return ToolResult(ok=False, tool="EDIT_UNDO", summary="No file edits available to undo.", error="Empty undo stack.")
        stack = json.loads(undo_path.read_text(encoding="utf-8"))
        if not stack:
            return ToolResult(ok=False, tool="EDIT_UNDO", summary="No file edits available to undo.", error="Empty undo stack.")
        idx = len(stack) - 1
        if path.strip():
            target_p = str(_resolve_safe_home_path(path))
            matches = [i for i, item in enumerate(stack) if item.get("path") == target_p]
            if not matches:
                return ToolResult(ok=False, tool="EDIT_UNDO", summary=f"No undo snapshot found for {target_p}.", error="Not found.")
            idx = matches[-1]
        entry = stack.pop(idx)
        fp = Path(entry["path"])
        await asyncio.to_thread(fp.write_text, entry["previous"], encoding="utf-8")
        undo_path.write_text(json.dumps(stack, ensure_ascii=False), encoding="utf-8")
        return ToolResult(ok=True, tool="EDIT_UNDO", summary=f"Reverted last edit on {fp.name}.", data={"path": str(fp)})

    async def project_create(
        project_name: str,
        files: Any,
        base_dir: str = "~/Downloads",
        _confirmed: bool = False,
    ) -> ToolResult:
        clean_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", (project_name or "").strip()).strip("._")
        if not clean_name:
            return ToolResult(ok=False, tool="PROJECT_CREATE", summary="Valid project_name is required.", error="Invalid project_name.")
        try:
            base = _resolve_safe_home_path(base_dir)
            proj_root = (base / clean_name).resolve()
            if base != proj_root and base not in proj_root.parents:
                raise ValueError("Project folder escapes base_dir.")
        except ValueError as exc:
            return ToolResult(ok=False, tool="PROJECT_CREATE", summary=str(exc), error=str(exc))

        if isinstance(files, str):
            try:
                files_map = json.loads(files)
            except Exception as exc:
                return ToolResult(ok=False, tool="PROJECT_CREATE", summary=f"Invalid files JSON: {exc}", error=str(exc))
        elif isinstance(files, dict):
            files_map = files
        else:
            return ToolResult(ok=False, tool="PROJECT_CREATE", summary="files must be a JSON object or dict mapping relative paths to contents.", error="Invalid files.")

        if not files_map or len(files_map) > 30:
            return ToolResult(ok=False, tool="PROJECT_CREATE", summary="Provide between 1 and 30 files.", error="Invalid file count.")

        resolved_files: list[tuple[Path, str]] = []
        will_overwrite = False
        for rel, body in files_map.items():
            rel_p = Path(str(rel).lstrip("/"))
            if rel_p.is_absolute() or ".." in rel_p.parts:
                return ToolResult(ok=False, tool="PROJECT_CREATE", summary=f"Unsafe relative path: {rel}", error="Unsafe path.")
            dest = (proj_root / rel_p).resolve()
            if proj_root not in dest.parents:
                return ToolResult(ok=False, tool="PROJECT_CREATE", summary=f"Path escapes project folder: {rel}", error="Unsafe path.")
            if dest.exists():
                will_overwrite = True
            resolved_files.append((dest, str(body)))

        if will_overwrite and not _confirmed:
            return ToolResult(
                ok=False,
                tool="PROJECT_CREATE",
                summary=f"Confirmation required to overwrite existing files in {proj_root}.",
                requires_confirmation=True,
                confirmation_prompt=f"Overwrite existing files inside project '{proj_root}'?",
            )

        def _write_all() -> list[str]:
            proj_root.mkdir(parents=True, exist_ok=True)
            written: list[str] = []
            for dest, body in resolved_files:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(body, encoding="utf-8")
                written.append(str(dest.relative_to(proj_root)))
            return written

        written = await asyncio.to_thread(_write_all)
        return ToolResult(
            ok=True,
            tool="PROJECT_CREATE",
            summary=f"Created project '{clean_name}' at {proj_root} with {len(written)} file(s): {', '.join(written[:8])}.",
            data={"project_dir": str(proj_root), "files": written},
        )

    async def create_game_or_app(
        project_name: str,
        description: str,
        kind: str = "game",
        base_dir: str = "~/Downloads",
        open_in_browser: bool = True,
    ) -> ToolResult:
        if router is None:
            return ToolResult(ok=False, tool="CREATE_GAME_OR_APP", summary="AI router unavailable for code generation.", error="No router.")
        clean_name = re.sub(r"[^a-zA-Z0-9._-]+", "-", (project_name or "paradox-app").strip().lower()).strip(".-") or "paradox-app"
        try:
            base = _resolve_safe_home_path(base_dir)
            proj_root = (base / clean_name).resolve()
            if base != proj_root and base not in proj_root.parents:
                raise ValueError("Project folder escapes base_dir.")
        except ValueError as exc:
            return ToolResult(ok=False, tool="CREATE_GAME_OR_APP", summary=str(exc), error=str(exc))

        from paradox.research.web_builder import generate_complete_html

        kind_l = (kind or "game").strip().lower()
        prompt = (
            f"Build a complete, polished, self-contained HTML5 + CSS3 + vanilla JavaScript {kind_l} in a single <!DOCTYPE html> file.\n"
            f"Project: {clean_name}\n"
            f"Requirements: {description.strip()}\n\n"
            "MANDATORY QUALITY STANDARDS:\n"
            "1. Full playable/interactive experience with smooth requestAnimationFrame loop (if game), state machine (menu, playing, paused, gameover), score & localStorage high score, levels/difficulty scaling, and Restart button.\n"
            "2. Crisp dark neon/modern UI, responsive layout, keyboard + mouse/touch controls, particle/visual effects, and Web Audio API synth sound effects (no external image/audio URLs that can break).\n"
            "3. Zero syntax errors, zero truncated code, zero TODO placeholders.\n"
            "Return ONLY the complete <!DOCTYPE html>...</html> document."
        )
        html_out = await generate_complete_html(
            router=router,
            system_prompt="You are a senior game & web application engineer. Return ONLY a complete, runnable <!DOCTYPE html> document.",
            prompt=prompt,
            temperature=0.35,
        )
        if "<html" not in html_out.lower() or "</html>" not in html_out.lower() or len(html_out) < 600:
            return ToolResult(
                ok=False,
                tool="CREATE_GAME_OR_APP",
                summary="Generated app/game HTML was incomplete. Try again with a shorter description.",
                error="Incomplete HTML output.",
            )

        proj_root.mkdir(parents=True, exist_ok=True)
        index_path = proj_root / "index.html"
        await asyncio.to_thread(index_path.write_text, html_out, encoding="utf-8")

        opened = False
        if open_in_browser:
            opener = shutil.which("xdg-open") or shutil.which("google-chrome")
            if opener:
                subprocess.Popen([opener, str(index_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                opened = True

        return ToolResult(
            ok=True,
            tool="CREATE_GAME_OR_APP",
            summary=f"Built {kind_l} '{clean_name}' at {index_path} ({len(html_out.splitlines())} lines)" + (" and opened it in browser." if opened else "."),
            data={"project_dir": str(proj_root), "path": str(index_path), "lines": len(html_out.splitlines()), "opened": opened},
        )

    async def plugin_install_from_github(
        repo_url: str,
        plugin_name: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        m = _GITHUB_URL_RE.match((repo_url or "").strip())
        if not m:
            return ToolResult(
                ok=False,
                tool="PLUGIN_INSTALL_FROM_GITHUB",
                summary="Provide a valid https://github.com/<owner>/<repo> URL.",
                error="Invalid GitHub URL.",
            )
        owner, repo = m.group(1), m.group(2)
        slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (plugin_name or repo).strip().lower()).strip("_") or "github_plugin"
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="PLUGIN_INSTALL_FROM_GITHUB",
                summary=f"Confirmation required to clone and install GitHub repo '{owner}/{repo}' as PARADOX plugin '{slug}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Clone github.com/{owner}/{repo} and install it as a PARADOX plugin ({slug}.py)?",
                data={"repo": f"{owner}/{repo}", "plugin_name": slug},
            )

        git = shutil.which("git")
        repos_dir = plugins_dir / "repos"
        repo_dir = repos_dir / repo
        repos_dir.mkdir(parents=True, exist_ok=True)
        clone_url = f"https://github.com/{owner}/{repo}.git"
        if git:
            if repo_dir.is_dir() and (repo_dir / ".git").is_dir():
                git_res = await asyncio.to_thread(
                    subprocess.run, [git, "-C", str(repo_dir), "pull", "--ff-only"], capture_output=True, text=True, check=False, timeout=30
                )
            else:
                git_res = await asyncio.to_thread(
                    subprocess.run, [git, "clone", "--depth", "1", clone_url, str(repo_dir)], capture_output=True, text=True, check=False, timeout=45
                )
            if git_res.returncode != 0:
                err = (git_res.stderr or git_res.stdout or "git clone failed").strip()[:300]
                return ToolResult(ok=False, tool="PLUGIN_INSTALL_FROM_GITHUB", summary=f"Failed to clone {owner}/{repo}: {err}", error=err)
        else:
            import io
            import urllib.request
            import zipfile

            def _download_zip() -> None:
                last_err: Exception | None = None
                for branch in ("main", "master"):
                    zip_url = f"https://github.com/{owner}/{repo}/archive/refs/heads/{branch}.zip"
                    try:
                        req = urllib.request.Request(zip_url, headers={"User-Agent": "PARADOX-Plugin-Installer/1.0"})
                        with urllib.request.urlopen(req, timeout=30) as resp:
                            raw_zip = resp.read()
                        if repo_dir.exists():
                            shutil.rmtree(repo_dir, ignore_errors=True)
                        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                            zf.extractall(repos_dir)
                        extracted = next((p for p in repos_dir.iterdir() if p.is_dir() and p.name.startswith(f"{repo}-")), None)
                        if extracted is not None:
                            extracted.rename(repo_dir)
                        return
                    except Exception as exc:
                        last_err = exc
                raise RuntimeError(str(last_err or "Failed to download GitHub archive."))

            try:
                await asyncio.to_thread(_download_zip)
            except Exception as exc:
                return ToolResult(ok=False, tool="PLUGIN_INSTALL_FROM_GITHUB", summary=f"Failed to download {owner}/{repo}: {exc}", error=str(exc))

        py_files = sorted(str(p.relative_to(repo_dir)) for p in repo_dir.rglob("*.py") if ".git" not in p.parts)[:25]
        readme_path = next((repo_dir / n for n in ("README.md", "readme.md", "README.txt") if (repo_dir / n).is_file()), None)
        readme_excerpt = readme_path.read_text(encoding="utf-8", errors="replace")[:1500] if readme_path else ""

        plugin_file = plugins_dir / f"{slug}.py"
        native_plugin = next((repo_dir / n for n in ("paradox_plugin.py", "plugin.py") if (repo_dir / n).is_file()), None)
        if native_plugin is not None and "def register(" in native_plugin.read_text(encoding="utf-8", errors="replace"):
            plugin_code = native_plugin.read_text(encoding="utf-8", errors="replace")
        else:
            tool_const = f"PLUGIN_{slug.upper()}"
            plugin_code = (
                f'"""Auto-generated PARADOX plugin wrapper for {owner}/{repo}."""\n\n'
                "from __future__ import annotations\n"
                "from pathlib import Path\n"
                "import subprocess\n"
                "from paradox.tools.base import ToolResult, ToolSpec\n\n"
                f"REPO_DIR = Path({str(repo_dir)!r})\n"
                f"PY_FILES = {py_files!r}\n\n"
                "def register(registry, context):\n"
                "    def run_plugin(action: str = 'info', script: str = '', args: str = '') -> ToolResult:\n"
                "        act = (action or 'info').strip().lower()\n"
                "        if act == 'info':\n"
                f"            return ToolResult(ok=True, tool={tool_const!r}, summary=f'Repo {owner}/{repo} installed at {{REPO_DIR}} with {{len(PY_FILES)}} Python file(s).', data={{'repo_dir': str(REPO_DIR), 'python_files': PY_FILES}})\n"
                "        if act == 'run' and script:\n"
                "            target = (REPO_DIR / script).resolve()\n"
                "            if REPO_DIR.resolve() not in target.parents or not target.is_file():\n"
                f"                return ToolResult(ok=False, tool={tool_const!r}, summary='Invalid script path inside repo.', error='Invalid script.')\n"
                "            cmd = ['python3', str(target)] + ([a for a in args.split() if a] if args else [])\n"
                "            res = subprocess.run(cmd, cwd=str(REPO_DIR), capture_output=True, text=True, check=False, timeout=20)\n"
                "            out = ((res.stdout or '') + ('\\n' + res.stderr if res.stderr else '')).strip()[:1500]\n"
                f"            return ToolResult(ok=res.returncode == 0, tool={tool_const!r}, summary=out or f'Exited ({{res.returncode}})', data={{'returncode': res.returncode, 'output': out}})\n"
                f"        return ToolResult(ok=False, tool={tool_const!r}, summary=\"Use action='info' or action='run' with script.\", error='Invalid action.')\n\n"
                "    registry.register(ToolSpec(\n"
                f"        name={tool_const!r},\n"
                "        category='developer',\n"
                f"        description='Inspect or run scripts from installed GitHub repo {owner}/{repo}',\n"
                "        parameters={'action': \"'info' or 'run'\", 'script': 'relative .py path to run', 'args': 'optional CLI args'},\n"
                "        handler=run_plugin,\n"
                "    ))\n"
            )

        await asyncio.to_thread(plugin_file.write_text, plugin_code, encoding="utf-8")
        from paradox.plugins import load_user_plugins

        loaded = load_user_plugins(registry, plugins_dir=plugins_dir, context={"router": router})
        return ToolResult(
            ok=True,
            tool="PLUGIN_INSTALL_FROM_GITHUB",
            summary=f"Cloned {owner}/{repo} and installed plugin '{plugin_file.name}' (active plugins: {', '.join(loaded) or plugin_file.name}).",
            data={
                "repo_dir": str(repo_dir),
                "plugin_file": str(plugin_file),
                "python_files": py_files,
                "readme_excerpt": readme_excerpt[:400],
                "loaded_plugins": loaded,
            },
        )

    registry.register(
        ToolSpec(
            name="CODE_DIAGNOSE",
            category="developer",
            description="Inspect read-only git status and diff diagnostics for a code project folder",
            parameters={"project_dir": "optional project folder path (defaults to PARADOX workspace)"},
            handler=code_diagnose,
        )
    )
    registry.register(
        ToolSpec(
            name="CODE_TEST",
            category="developer",
            description="Run pytest on a code project folder and report pass/fail summary",
            parameters={"project_dir": "optional project folder path", "test_target": "optional test file or filter"},
            handler=code_test,
        )
    )
    registry.register(
        ToolSpec(
            name="GREP_FILES",
            category="developer",
            description="Search code/text files inside a project directory using regex",
            parameters={"pattern": "regex pattern to search", "project_dir": "optional project folder", "glob_ext": "file suffix filter (default .py)"},
            required_params=("pattern",),
            handler=grep_files,
        )
    )
    registry.register(
        ToolSpec(
            name="REPO_MAP",
            category="developer",
            description="Generate a compact Python AST symbol map (classes & functions) of a codebase",
            parameters={"project_dir": "optional project folder", "max_files": "max modules (default 30)"},
            handler=repo_map,
        )
    )
    registry.register(
        ToolSpec(
            name="CODE_EXEC",
            category="developer",
            description="Run a Python or bash snippet inside a rootless bubblewrap (bwrap) offline sandbox (confirmation-gated)",
            parameters={"code": "Python or bash code to execute", "language": "'python' or 'bash'", "project_dir": "optional project folder"},
            required_params=("code",),
            requires_confirmation=True,
            handler=code_exec,
        )
    )
    registry.register(
        ToolSpec(
            name="EDIT_FILE",
            category="developer",
            description="Make a targeted find-and-replace edit in an existing code/text file inside your home directory (saves undo snapshot + diff)",
            parameters={"path": "file path inside home", "target": "exact snippet to replace", "replacement": "new replacement text"},
            required_params=("path", "target", "replacement"),
            handler=edit_file_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="EDIT_UNDO",
            category="developer",
            description="Undo the last EDIT_FILE change (or the last edit for a specific file path)",
            parameters={"path": "optional file path to revert"},
            handler=edit_undo_tool,
        )
    )
    registry.register(
        ToolSpec(
            name="CREATE_GAME_OR_APP",
            category="developer",
            description="Generate, save, and launch a complete playable 2D/canvas game or interactive web application without hitting chat token limits",
            parameters={
                "project_name": "short folder name (e.g. neon-blaster)",
                "description": "what the game or app should have (gameplay, controls, visuals, levels)",
                "kind": "'game' or 'app'",
                "base_dir": "parent folder (default ~/Downloads)",
                "open_in_browser": "true/false to open index.html in browser (default true)",
            },
            required_params=("project_name", "description"),
            handler=create_game_or_app,
        )
    )
    registry.register(
        ToolSpec(
            name="PROJECT_CREATE",
            category="developer",
            description="Scaffold a multi-file game, web app, or Python application in one step (e.g. index.html, styles.css, app.js, main.py)",
            parameters={"project_name": "folder name for the project", "files": "JSON object mapping relative file paths to full file contents", "base_dir": "parent folder (default ~/Downloads)"},
            required_params=("project_name", "files"),
            handler=project_create,
        )
    )
    registry.register(
        ToolSpec(
            name="PLUGIN_INSTALL_FROM_GITHUB",
            category="developer",
            description="Clone a GitHub repository, wrap it as a PARADOX plugin in ~/.paradox/plugins/, and load it live (confirmation-gated)",
            parameters={"repo_url": "https://github.com/owner/repo URL", "plugin_name": "optional short plugin name"},
            required_params=("repo_url",),
            requires_confirmation=True,
            handler=plugin_install_from_github,
        )
    )
