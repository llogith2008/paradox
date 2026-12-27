"""CLI-Anything Hub integration tools for structured control of Blender, GIMP, LibreOffice, Audacity, etc."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from paradox.apps.cli_anything import (
    find_cli_hub,
    get_cli_hub_info,
    install_cli_anything,
    list_installed_cli_anything,
    run_cli_anything,
    search_cli_hub,
    validate_cli_args,
)
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_DESTRUCTIVE_ARGS_RE = re.compile(
    r"\b(delete|remove|rm|wipe|reset|overwrite|uninstall|purge)\b",
    re.IGNORECASE,
)


def register_cli_anything_tools(registry: ToolRegistry) -> None:
    """Register CLI_HUB_SEARCH, CLI_HUB_INFO, CLI_HUB_INSTALL, CLI_HUB_INSTALLED, and CLI_APP_RUN."""

    async def cli_hub_search(query: str = "", mode: str = "search", category: str = "") -> ToolResult:
        res = await search_cli_hub(query=query, mode=mode, category=category)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CLI_HUB_SEARCH", summary=str(res.get("error")), error=res.get("error"))
        items = res.get("items") or []
        names = ", ".join(f"{it.get('name')} ({it.get('category', 'app')})" for it in items[:10])
        return ToolResult(
            ok=True,
            tool="CLI_HUB_SEARCH",
            summary=f"Found {len(items)} CLI-Anything package(s)" + (f": {names}." if names else "."),
            data=res,
        )

    async def cli_hub_info(name: str) -> ToolResult:
        res = await get_cli_hub_info(name)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CLI_HUB_INFO", summary=str(res.get("error")), error=res.get("error"))
        status = "INSTALLED" if res["installed"] else "not installed"
        return ToolResult(
            ok=True,
            tool="CLI_HUB_INFO",
            summary=f"{res['entry_point']} ({status}). {res['details'][:260]}",
            data=res,
        )

    async def cli_hub_install(name: str, _confirmed: bool = False) -> ToolResult:
        clean = name.strip().lower().removeprefix("cli-anything-")
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CLI_HUB_INSTALL",
                summary=f"Confirmation required before installing cli-anything-{clean}.",
                requires_confirmation=True,
                confirmation_prompt=f"Install CLI-Anything wrapper '{clean}' (`cli-hub install {clean}`) into PARADOX's environment?",
                data={"name": clean},
            )
        res = await install_cli_anything(clean)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CLI_HUB_INSTALL", summary=str(res.get("error")), error=res.get("error"), data=res)
        return ToolResult(
            ok=True,
            tool="CLI_HUB_INSTALL",
            summary=f"Installed {res['entry_point']} cleanly.",
            data=res,
        )

    async def cli_hub_installed() -> ToolResult:
        items = await asyncio.to_thread(list_installed_cli_anything)
        hub_ready = find_cli_hub() is not None
        names = ", ".join(i["entry_point"] for i in items)
        return ToolResult(
            ok=True,
            tool="CLI_HUB_INSTALLED",
            summary=f"cli-hub ready={hub_ready}; {len(items)} installed bridge(s)" + (f": {names}." if names else "."),
            data={"hub_ready": hub_ready, "installed": items},
        )

    async def cli_app_run(name: str, args: str = "--help", _confirmed: bool = False) -> ToolResult:
        ok_args, _, reason = validate_cli_args(args)
        if not ok_args:
            return ToolResult(ok=False, tool="CLI_APP_RUN", summary=reason, error=reason)
        if _DESTRUCTIVE_ARGS_RE.search(args) and not _confirmed:
            return ToolResult(
                ok=False,
                tool="CLI_APP_RUN",
                summary=f"Confirmation required before running '{args}' on cli-anything-{name}.",
                requires_confirmation=True,
                confirmation_prompt=f"Run `cli-anything-{name} {args}`?",
                data={"name": name, "args": args},
            )
        res = await run_cli_anything(name, args)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="CLI_APP_RUN", summary=str(res.get("error") or "CLI command failed"), error=res.get("error"), data=res)
        preview = (res.get("stdout") or "Done.")[:280]
        return ToolResult(
            ok=True,
            tool="CLI_APP_RUN",
            summary=f"Executed {res['entry_point']}: {preview}",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="CLI_HUB_SEARCH",
            category="apps",
            description="Search HKUDS/CLI-Anything Hub for structured app CLIs (blender, gimp, libreoffice, audacity, inkscape, shotcut, etc.)",
            parameters={"query": "app name or capability task", "mode": "'search', 'can', or 'list'", "category": "optional category filter"},
            handler=cli_hub_search,
        )
    )
    registry.register(
        ToolSpec(
            name="CLI_HUB_INFO",
            category="apps",
            description="Inspect requirements, installation status, and capabilities of a CLI-Anything wrapper",
            parameters={"name": "CLI package name (e.g. blender, gimp, libreoffice)"},
            required_params=("name",),
            handler=cli_hub_info,
        )
    )
    registry.register(
        ToolSpec(
            name="CLI_HUB_INSTALL",
            category="apps",
            description="Install a CLI-Anything app harness via cli-hub (confirmation-gated)",
            parameters={"name": "CLI package name (e.g. blender, gimp, audacity)"},
            required_params=("name",),
            requires_confirmation=True,
            handler=cli_hub_install,
        )
    )
    registry.register(
        ToolSpec(
            name="CLI_HUB_INSTALLED",
            category="apps",
            description="List locally installed cli-anything-* application bridges",
            parameters={},
            handler=cli_hub_installed,
        )
    )
    registry.register(
        ToolSpec(
            name="CLI_APP_RUN",
            category="apps",
            description="Execute an installed cli-anything-* app harness safely without a shell (saved personal data paths blocked)",
            parameters={"name": "app name (e.g. blender, gimp, libreoffice)", "args": "subcommand & arguments string"},
            required_params=("name",),
            handler=cli_app_run,
        )
    )
