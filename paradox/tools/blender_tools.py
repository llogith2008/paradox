"""Phase 7 Blender 3D Studio tools: create, preview, live-edit, and add-on installer."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from paradox.blender import (
    create_blender_model,
    generate_ai_3d_model,
    import_polyhaven_model,
    install_blender_addon,
    render_blend_preview,
    search_polyhaven_models,
    send_live_blender_command,
)
from paradox.config import BLENDER_DIR
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec


def register_blender_tools(
    registry: ToolRegistry,
    *,
    router: Any = None,
    output_dir: Path = BLENDER_DIR,
) -> None:
    """Register BLENDER_CREATE, BLENDER_LIVE, BLENDER_RENDER_PREVIEW, and BLENDER_INSTALL_ADDON."""
    _last_search_ids: list[str] = []

    async def blender_create(
        prompt: str,
        bpy_script: str = "",
        export_format: str = "",
        open_in_blender: bool = True,
    ) -> ToolResult:
        res = await create_blender_model(
            prompt,
            router=router,
            bpy_script=bpy_script,
            export_format=export_format,
            open_in_blender=bool(open_in_blender),
            output_dir=output_dir,
        )
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BLENDER_CREATE", summary=str(res.get("error")), error=res.get("error"), data=res)
        return ToolResult(
            ok=True,
            tool="BLENDER_CREATE",
            summary=(
                f"Created Blender 3D model at {res['blend_path']}"
                + (f" (exported {res['export_path']})" if res.get("export_path") else "")
                + (" and opened it in Blender." if res.get("opened_in_blender") else ".")
            ),
            data=res,
        )

    async def blender_live(instruction: str) -> ToolResult:
        res = await send_live_blender_command(instruction, router=router)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BLENDER_LIVE", summary=str(res.get("error")), error=res.get("error"), data=res)
        return ToolResult(
            ok=True,
            tool="BLENDER_LIVE",
            summary=f"Executed live Blender edit. Scene objects ({res.get('count', 0)}): {', '.join(res.get('objects', [])[:10])}",
            data=res,
        )

    async def blender_render_preview(blend_path: str) -> ToolResult:
        res = await render_blend_preview(Path(blend_path).expanduser().resolve(), output_dir=output_dir)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BLENDER_RENDER_PREVIEW", summary=str(res.get("error")), error=res.get("error"))
        return ToolResult(
            ok=True,
            tool="BLENDER_RENDER_PREVIEW",
            summary=f"Rendered preview PNG at {res['preview_path']}.",
            data=res,
        )

    async def blender_install_addon(_confirmed: bool = False) -> ToolResult:
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="BLENDER_INSTALL_ADDON",
                summary="Confirmation required before installing PARADOX Live 3D Bridge add-on into Blender.",
                requires_confirmation=True,
                confirmation_prompt="Install the PARADOX Live 3D Bridge add-on into Blender's addons folder?",
            )
        res = await asyncio.to_thread(install_blender_addon)
        return ToolResult(
            ok=True,
            tool="BLENDER_INSTALL_ADDON",
            summary=f"Installed Blender add-on to {res['addon_path']}. {res['instructions']}",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="BLENDER_CREATE",
            category="blender",
            description="Build simple geometric/parametric CAD shapes or scenes using Blender Python (bpy) code. Do NOT use for realistic objects, plants, trees, cars, teapots, animals, characters, or complex props — use BLENDER_SEARCH_ASSET + BLENDER_IMPORT_ASSET or BLENDER_GENERATE_3D instead.",
            parameters={
                "prompt": "description of the 3D object/scene to model",
                "bpy_script": "optional direct Blender Python code",
                "export_format": "optional 'glb', 'stl', or 'obj'",
                "open_in_blender": "true/false open result in Blender GUI (default true)",
            },
            required_params=("prompt",),
            handler=blender_create,
        )
    )
    registry.register(
        ToolSpec(
            name="BLENDER_LIVE",
            category="blender",
            description="Send live 3D edits to an ALREADY OPEN Blender GUI window with PARADOX Live Bridge add-on running (fails if Blender GUI is not open — use BLENDER_GENERATE_3D with count>1 or BLENDER_CREATE for offline scenes)",
            parameters={"instruction": "natural 3D edit instruction or bpy code"},
            required_params=("instruction",),
            handler=blender_live,
        )
    )
    registry.register(
        ToolSpec(
            name="BLENDER_RENDER_PREVIEW",
            category="blender",
            description="Re-render a PNG preview from an ALREADY EXISTING .blend file path provided by the user (never invent a path or use this to create a new 3D model — use BLENDER_CREATE)",
            parameters={"blend_path": "existing path to a .blend file"},
            required_params=("blend_path",),
            handler=blender_render_preview,
        )
    )
    registry.register(
        ToolSpec(
            name="BLENDER_INSTALL_ADDON",
            category="blender",
            description="Install PARADOX Live 3D Bridge add-on into Blender's user addons directory (confirmation-gated)",
            parameters={},
            requires_confirmation=True,
            handler=blender_install_addon,
        )
    )

    async def blender_search_asset(query: str, limit: int = 8) -> ToolResult:
        res = await search_polyhaven_models(query, limit=int(limit or 8))
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BLENDER_SEARCH_ASSET", summary=str(res.get("error")), error=res.get("error"))
        items = res.get("results") or []
        _last_search_ids.clear()
        _last_search_ids.extend(str(r["id"]) for r in items if r.get("id"))
        names = ", ".join(f"{r['id']} ({r['name']})" for r in items[:6]) or "none"
        return ToolResult(
            ok=True,
            tool="BLENDER_SEARCH_ASSET",
            summary=f"Found {len(items)} free CC0 PolyHaven 3D asset(s) for '{query}': {names}",
            data=res,
        )

    async def blender_import_asset(asset_id: str, resolution: str = "1k", open_in_blender: bool = False) -> ToolResult:
        chosen_id = (asset_id or "").strip()
        low = chosen_id.lower()
        if _last_search_ids and (
            not chosen_id
            or any(tok in low for tok in ("step", "result", "output", "from_", "<", ">", "asset_id", "none", "plant"))
            and chosen_id not in _last_search_ids
        ):
            chosen_id = _last_search_ids[0]
        res = await import_polyhaven_model(
            chosen_id,
            resolution=resolution or "1k",
            output_dir=output_dir,
            open_in_blender=bool(open_in_blender),
        )
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BLENDER_IMPORT_ASSET", summary=str(res.get("error")), error=res.get("error"), data=res)
        return ToolResult(
            ok=True,
            tool="BLENDER_IMPORT_ASSET",
            summary=f"Imported photorealistic PolyHaven 3D asset '{res['asset_id']}' at {res['blend_path']} and rendered preview.",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="BLENDER_SEARCH_ASSET",
            category="blender",
            description="Search PolyHaven's 522+ free CC0 photorealistic 3D models (plants, furniture, props, lamps, cameras)",
            parameters={"query": "keywords like 'plant', 'chair', 'camera', 'lamp'", "limit": "max results (default 8)"},
            required_params=("query",),
            handler=blender_search_asset,
        )
    )
    async def blender_generate_3d(prompt: str, material: str = "", count: int = 1, open_in_blender: bool = False) -> ToolResult:
        res = await generate_ai_3d_model(
            prompt,
            material=material,
            count=int(count or 1),
            output_dir=output_dir,
            open_in_blender=bool(open_in_blender),
        )
        if not res.get("ok"):
            return ToolResult(ok=False, tool="BLENDER_GENERATE_3D", summary=str(res.get("error")), error=res.get("error"), data=res)
        return ToolResult(
            ok=True,
            tool="BLENDER_GENERATE_3D",
            summary=f"Generated sculpted 3D mesh (.glb) at {res['glb_path']}, saved .blend at {res['blend_path']}, and rendered preview PNG.",
            data=res,
        )

    registry.register(
        ToolSpec(
            name="BLENDER_IMPORT_ASSET",
            category="blender",
            description="Download and import a PolyHaven CC0 3D asset into Blender Cycles studio and render a preview PNG",
            parameters={"asset_id": "PolyHaven asset id from BLENDER_SEARCH_ASSET", "resolution": "1k|2k (default 1k)", "open_in_blender": "true/false"},
            required_params=("asset_id",),
            handler=blender_import_asset,
        )
    )
    registry.register(
        ToolSpec(
            name="BLENDER_GENERATE_3D",
            category="blender",
            description="Generate a realistic sculpted 3D .glb mesh from ANY text prompt (cars, bikes, teapots, characters, animals, dragons, buildings, custom props) using AI Text-to-Image + Image-to-3D (Hunyuan3D-2 / TripoSG) and render in Blender Cycles studio. Use whenever BLENDER_SEARCH_ASSET has no exact PolyHaven match.",
            parameters={"prompt": "detailed description of the 3D object", "material": "optional finish/color e.g. 'red', 'ceramic', 'gold', 'chrome', 'matte'", "count": "number of copies placed side-by-side (1-6, default 1)", "open_in_blender": "true/false"},
            required_params=("prompt",),
            handler=blender_generate_3d,
        )
    )
