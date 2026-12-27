"""Tests for EDIT_FILE, PROJECT_CREATE, PLUGIN_INSTALL_FROM_GITHUB, and builder playbooks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from paradox.knowledge.playbooks import select_knowledge_playbooks
from paradox.memory.store import MemoryStore
from paradox.tools import build_default_registry


def test_edit_file_and_project_create(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    store = MemoryStore(tmp_path / "mem.db")
    reg = build_default_registry(store, plugins_dir=tmp_path / "plugins")

    proj_res = asyncio.run(
        reg.execute(
            "PROJECT_CREATE",
            {
                "project_name": "snake_game",
                "base_dir": str(tmp_path),
                "files": json.dumps(
                    {
                        "index.html": "<!DOCTYPE html><html><body><canvas id='c'></canvas></body></html>",
                        "game.js": "const speed = 5;\nconsole.log(speed);\n",
                    }
                ),
            },
        )
    )
    assert proj_res.ok is True
    game_js = tmp_path / "snake_game" / "game.js"
    assert game_js.is_file()

    edit_res = asyncio.run(
        reg.execute(
            "EDIT_FILE",
            {"path": str(game_js), "target": "const speed = 5;", "replacement": "const speed = 8;"},
        )
    )
    assert edit_res.ok is True
    assert "const speed = 8;" in game_js.read_text(encoding="utf-8")


def test_plugin_install_from_github_confirmation_and_hotload(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    store = MemoryStore(tmp_path / "mem.db")
    plugins_dir = tmp_path / "plugins"
    reg = build_default_registry(store, plugins_dir=plugins_dir)

    need_conf = asyncio.run(
        reg.execute("PLUGIN_INSTALL_FROM_GITHUB", {"repo_url": "https://github.com/example/demo-tool"})
    )
    assert need_conf.requires_confirmation is True

    def fake_run(cmd, **kwargs):
        dest = Path(cmd[-1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "README.md").write_text("# Demo Tool\nA sample CLI utility.", encoding="utf-8")
        (dest / "demo.py").write_text("print('hello from demo')\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="cloned", stderr="")

    monkeypatch.setattr("paradox.tools.dev_tools.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr("paradox.tools.dev_tools.subprocess.run", fake_run)
    installed = asyncio.run(
        reg.execute(
            "PLUGIN_INSTALL_FROM_GITHUB",
            {"repo_url": "https://github.com/example/demo-tool", "plugin_name": "demo_tool"},
            confirmed=True,
        )
    )
    assert installed.ok is True
    assert (plugins_dir / "demo_tool.py").is_file()
    assert reg.get("PLUGIN_DEMO_TOOL") is not None

    info_res = asyncio.run(reg.execute("PLUGIN_DEMO_TOOL", {"action": "info"}))
    assert info_res.ok is True and "example/demo-tool" in info_res.summary


def test_playbooks_inject_game_and_github_knowledge() -> None:
    game_pb = select_knowledge_playbooks("Create a snake game app")
    assert "CREATE_GAME_OR_APP" in game_pb

    gh_pb = select_knowledge_playbooks("Install https://github.com/user/repo as a plugin")
    assert "PLUGIN_INSTALL_FROM_GITHUB" in gh_pb

    web_pb = select_knowledge_playbooks("Build a modern portfolio website")
    assert "3-Second Hero Rule" in web_pb and "CREATE_WEBSITE" in web_pb
