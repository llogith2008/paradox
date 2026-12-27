"""Blender 3D Bridge: validated bpy model generation, preview rendering, and live TCP editing."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from paradox.ai.base import ChatMessage
from paradox.config import BLENDER_DIR

_ALLOWED_IMPORTS = {
    "bpy",
    "bmesh",
    "math",
    "mathutils",
    "numpy",
    "random",
    "colorsys",
    "itertools",
    "functools",
    "typing",
    "dataclasses",
}
_DANGEROUS_BARE_CALLS = {"eval", "exec", "__import__", "compile", "open"}
_DANGEROUS_ATTR_ROOTS = {"os", "subprocess", "shutil", "sys", "importlib", "pathlib", "Path", "sqlite3", "urllib", "requests"}
_DANGEROUS_ATTR_METHODS = {"system", "popen", "rmtree", "rmdir"}
_FORBIDDEN_PATH_RE = re.compile(r"(\.paradox|memory\.db|settings\.json|/etc/|/usr/)", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:python)?\s*([\s\S]*?)```", re.IGNORECASE)


def _attr_chain(node: ast.AST) -> list[str]:
    parts: list[str] = []
    cur: ast.AST | None = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    parts.reverse()
    return parts


def find_blender() -> str | None:
    """Return path to Blender binary if installed."""
    found = shutil.which("blender")
    if found:
        return found
    snap_path = Path("/snap/bin/blender")
    return str(snap_path) if snap_path.exists() else None


def validate_blender_script(script_text: str) -> tuple[bool, str]:
    """Validate bpy modeling code via AST: allow Blender modules/ops while protecting saved data files."""
    if not (script_text or "").strip():
        return False, "Empty Blender Python script."
    if _FORBIDDEN_PATH_RE.search(script_text):
        return False, "Script references protected system or saved data paths."
    try:
        tree = ast.parse(script_text)
    except SyntaxError as exc:
        return False, f"Syntax error in Blender script: {exc}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in _ALLOWED_IMPORTS:
                    return False, f"Module '{alias.name}' is not permitted in Blender sandbox scripts."
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in _ALLOWED_IMPORTS:
                return False, f"Module '{node.module}' is not permitted in Blender sandbox scripts."
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                if fn.id in _DANGEROUS_BARE_CALLS:
                    return False, f"Call '{fn.id}()' is blocked to protect saved files and OS stability."
            elif isinstance(fn, ast.Attribute):
                chain = _attr_chain(fn)
                if chain and chain[0] in _DANGEROUS_ATTR_ROOTS:
                    return False, f"Call '{'.'.join(chain)}()' is blocked to protect saved files and OS stability."
                if fn.attr in _DANGEROUS_ATTR_METHODS:
                    return False, f"Call '{fn.attr}()' is blocked to protect saved files and OS stability."
                # Allow bpy/scene/list .remove() & .unlink(); only block suspicious fs-like unlink/remove if not on bpy/data/bmesh/objects
                if fn.attr in {"unlink", "remove"} and chain and chain[0] in {"os", "pathlib", "Path", "shutil"}:
                    return False, f"Call '{'.'.join(chain)}()' is blocked to protect saved files and OS stability."
    return True, "OK"


def _strip_code_fences(raw: str) -> str:
    txt = (raw or "").strip()
    m = _CODE_FENCE_RE.search(txt)
    if m:
        return m.group(1).strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return txt


def build_blender_wrapper_script(
    *,
    body_code: str,
    blend_out: Path,
    preview_out: Path,
    export_format: str = "",
    export_out: Path | None = None,
) -> str:
    """Wrap validated modeling code with clean Blender 4.x/5.x camera, render preview, save, and export."""
    exp_block = ""
    fmt = export_format.strip().lower().lstrip(".")
    if export_out and fmt in {"glb", "gltf"}:
        exp_block = f"""
try:
    bpy.ops.export_scene.gltf(filepath={json.dumps(str(export_out))}, export_format='GLB')
except Exception as _exp_e:
    print("GLB_EXPORT_WARN:", _exp_e)
"""
    elif export_out and fmt == "stl":
        exp_block = f"""
try:
    if hasattr(bpy.ops.wm, "stl_export"):
        bpy.ops.wm.stl_export(filepath={json.dumps(str(export_out))})
    else:
        bpy.ops.export_mesh.stl(filepath={json.dumps(str(export_out))})
except Exception as _exp_e:
    print("STL_EXPORT_WARN:", _exp_e)
"""
    elif export_out and fmt == "obj":
        exp_block = f"""
try:
    if hasattr(bpy.ops.wm, "obj_export"):
        bpy.ops.wm.obj_export(filepath={json.dumps(str(export_out))})
    else:
        bpy.ops.export_scene.obj(filepath={json.dumps(str(export_out))})
except Exception as _exp_e:
    print("OBJ_EXPORT_WARN:", _exp_e)
"""

    return f"""import bpy
import bmesh
import math
import mathutils

# Start cleanly from an empty scene
bpy.ops.wm.read_factory_settings(use_empty=True)

{body_code}

# Ensure studio world, 3-point lighting, grounded floor, and 50mm hero camera
scene = bpy.context.scene
if scene.world is None:
    scene.world = bpy.data.worlds.new("ParadoxStudioWorld")
scene.world.use_nodes = True
_bg = scene.world.node_tree.nodes.get("Background")
if _bg is not None:
    _bg.inputs[0].default_value = (0.18, 0.21, 0.26, 1.0)
    _bg.inputs[1].default_value = 1.2

bpy.context.view_layer.update()
meshes = [
    o for o in scene.objects
    if o.type in ('MESH', 'CURVE', 'SURFACE', 'FONT') and o.name != '_paradox_studio_floor'
]
world_pts = []
for o in meshes:
    if o.type == 'MESH' and getattr(o.data, 'vertices', None):
        mw = o.matrix_world
        for v in o.data.vertices:
            world_pts.append(mw @ v.co)
    else:
        mw = o.matrix_world
        for c in o.bound_box:
            world_pts.append(mw @ mathutils.Vector(c))

xs = [p.x for p in world_pts] or [0.0]
ys = [p.y for p in world_pts] or [0.0]
zs = [p.z for p in world_pts] or [0.0]
cx, cy, cz = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, (min(zs) + max(zs)) / 2
min_z = min(zs)
span = max(max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs), 0.15)

if '_paradox_studio_floor' not in scene.objects and meshes:
    bpy.ops.mesh.primitive_plane_add(size=max(16.0, span * 8.0), location=(cx, cy, min_z - 0.002))
    _floor = bpy.context.active_object
    _floor.name = '_paradox_studio_floor'
    _fmat = bpy.data.materials.new("ParadoxStudioFloorMat")
    _fmat.use_nodes = True
    _fbsdf = _fmat.node_tree.nodes.get("Principled BSDF")
    if _fbsdf:
        _fbsdf.inputs["Base Color"].default_value = (0.28, 0.30, 0.34, 1.0)
        _fbsdf.inputs["Roughness"].default_value = 0.55
    _floor.data.materials.append(_fmat)

if not any(o.type == 'LIGHT' for o in scene.objects):
    bpy.ops.object.light_add(type='AREA', location=(cx + span * 1.3, cy - span * 1.3, cz + span * 1.5))
    _key = bpy.context.active_object
    _key.data.energy = max(8.0, span * span * 220.0)
    _key.data.size = span * 0.9
    _key.data.color = (1.0, 0.95, 0.88)
    _key.rotation_euler = (mathutils.Vector((cx, cy, cz)) - _key.location).to_track_quat('-Z', 'Y').to_euler()

    bpy.ops.object.light_add(type='AREA', location=(cx - span * 1.4, cy - span * 0.8, cz + span * 0.9))
    _fill = bpy.context.active_object
    _fill.data.energy = max(3.0, span * span * 85.0)
    _fill.data.size = span * 1.2
    _fill.data.color = (0.82, 0.90, 1.0)
    _fill.rotation_euler = (mathutils.Vector((cx, cy, cz)) - _fill.location).to_track_quat('-Z', 'Y').to_euler()

    bpy.ops.object.light_add(type='AREA', location=(cx - span * 0.4, cy + span * 1.5, cz + span * 1.3))
    _rim = bpy.context.active_object
    _rim.data.energy = max(5.0, span * span * 125.0)
    _rim.data.size = span * 0.7
    _rim.rotation_euler = (mathutils.Vector((cx, cy, cz)) - _rim.location).to_track_quat('-Z', 'Y').to_euler()

cam = next((o for o in scene.objects if o.type == 'CAMERA'), None)
if cam is None:
    bpy.ops.object.camera_add(location=(cx + span * 1.45, cy - span * 1.45, cz + span * 0.90))
    cam = bpy.context.active_object
cam.data.lens = 50.0
cam.location = (cx + span * 1.45, cy - span * 1.45, cz + span * 0.90)
cam.rotation_euler = (mathutils.Vector((cx, cy, cz)) - cam.location).to_track_quat('-Z', 'Y').to_euler()
scene.camera = cam
try:
    scene.view_settings.view_transform = 'AgX'
    scene.view_settings.exposure = 0.35
except Exception:
    pass

scene.render.resolution_x = 1024
scene.render.resolution_y = 680
scene.render.image_settings.file_format = 'PNG'
scene.render.filepath = {json.dumps(str(preview_out))}
for _eng in ('CYCLES', 'BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE', 'BLENDER_WORKBENCH'):
    try:
        scene.render.engine = _eng
        break
    except Exception:
        continue
if scene.render.engine == 'CYCLES':
    scene.cycles.samples = 24
    scene.cycles.use_denoising = True
    scene.cycles.sample_clamp_direct = 10.0
    scene.cycles.sample_clamp_indirect = 5.0
else:
    for _attr, _val in (('clamp_surface_direct', 10.0), ('clamp_surface_indirect', 5.0)):
        if hasattr(scene.eevee, _attr):
            setattr(scene.eevee, _attr, _val)

bpy.ops.wm.save_as_mainfile(filepath={json.dumps(str(blend_out))})
{exp_block}
try:
    bpy.ops.render.render(write_still=True)
except Exception as _ren_e:
    print("RENDER_WARN:", _ren_e)
print("PARADOX_BLENDER_OBJECTS:", len(meshes))
"""


async def _call_blender_router(router: Any, system_prompt: str, user_content: str) -> str:
    msgs = [ChatMessage(role="user", content=user_content)]
    try:
        resp = await router.generate(
            system_prompt=system_prompt,
            messages=msgs,
            temperature=0.3,
            reasoning_mode=True,
            patience_mode=True,
        )
    except TypeError:
        resp = await router.generate(system_prompt=system_prompt, messages=msgs)
    return _strip_code_fences(resp.text)


async def _generate_bpy_from_prompt(router: Any, prompt: str) -> str:
    sys_prompt = (
        "You are a senior Blender 5.3 Python (`bpy`) 3D artist & technical modeler. "
        "Output ONLY valid Python code (no prose) using `bpy`, `bmesh`, `math`, `mathutils`. "
        "Assume the scene is already empty (and studio lighting, floor, camera, and EEVEE/Cycles rendering are handled automatically).\n"
        "MANDATORY 3D MODELING CRAFT:\n"
        "1. Silhouette & Grounded Proportions: Build recognizable, multi-part 3D geometry resting at z >= 0 with exact contact points (never floating or disconnected parts). For any attached part (handles, arms, wheels, spouts, stems), embed its inner endpoint 10-15% inside the parent surface radius so it physically joins cleanly.\n"
        "2. Hard-Surface & Organic Polish: Add BEVEL modifiers (`segments=3`, small `width` ~0.008-0.02) and/or SUBSURF modifiers + `bpy.ops.object.shade_smooth()` so edges catch realistic highlights.\n"
        "3. Rich PBR Materials: Create distinct `Principled BSDF` materials (`Base Color`, `Roughness`, `Metallic`, `IOR`, `Coat Weight` — NEVER `'Specular'`). Wire subtle procedural `ShaderNodeTexNoise` -> `ShaderNodeBump` (`Strength=0.05..0.15`) so surfaces look realistic rather than flat plastic.\n"
        "4. Blender 5.3 Safety & Clean Techniques:\n"
        "   - Always set `bpy.context.view_layer.objects.active = obj` before adding modifiers or shading smooth.\n"
        "   - For round/tapered/hollow vessels (cups, bowls, vases, bottles, saucers, lampshades), prefer `bmesh.ops.spin` on a 2D `(r, 0, z)` profile + `SUBSURF` modifier instead of `extrude_face_region` with `v.select`.\n"
        "   - For curved handles, cables, or pipes, use a 3D `BEZIER` curve (`bevel_depth`, `AUTO` handles) with endpoints embedded inside the parent wall.\n"
        "   - Do NOT call `read_factory_settings`, `save_as_mainfile`, `render.render`, `os`, `subprocess`, or `open()`.\n"
        "EXAMPLE LATHE + CURVE PATTERN:\n"
        "```python\n"
        "bm = bmesh.new()\n"
        "verts = [bm.verts.new((r, 0.0, z)) for r, z in [(0,0),(0.03,0),(0.04,0.09),(0.037,0.09),(0.027,0.01),(0,0.01)]]\n"
        "for i in range(len(verts)-1): bm.edges.new((verts[i], verts[i+1]))\n"
        "bmesh.ops.spin(bm, geom=bm.verts[:]+bm.edges[:], cent=(0,0,0), axis=(0,0,1), angle=math.tau, steps=48)\n"
        "bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=1e-5)\n"
        "bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])\n"
        "```"
    )
    return await _call_blender_router(
        router,
        sys_prompt,
        f"Design and build a detailed, realistic, well-proportioned Blender 5.3 3D model for: {prompt}",
    )


async def _repair_bpy_from_error(router: Any, prompt: str, broken_code: str, error_text: str) -> str:
    sys_prompt = (
        "You are an expert Blender 5.3 Python (`bpy`) debugging assistant. "
        "Fix the Blender 5.3 Python error or visual defect below and output ONLY valid, corrected Python code (no prose). "
        "Do NOT use `os`, `subprocess`, `open()`, `read_factory_settings`, `save_as_mainfile`, or `render.render`."
    )
    msg = (
        f"Goal: {prompt}\n\n"
        f"Previous script:\n```python\n{broken_code}\n```\n\n"
        f"Blender 5.3 error / visual feedback:\n{error_text}\n\nReturn ONLY the fixed Python script."
    )
    return await _call_blender_router(router, sys_prompt, msg)


async def create_blender_model(
    prompt: str,
    *,
    router: Any = None,
    bpy_script: str = "",
    filename_stem: str = "",
    export_format: str = "",
    open_in_blender: bool = True,
    visual_check: bool = True,
    output_dir: Path = BLENDER_DIR,
) -> dict[str, Any]:
    """Generate and execute a Blender 3D model script, render preview PNG, and optionally launch Blender GUI."""
    blender_bin = find_blender()
    if not blender_bin:
        return {"ok": False, "error": "Blender is not installed on this system."}

    generated_by_ai = not bpy_script.strip()
    code = _strip_code_fences(bpy_script) if not generated_by_ai else ""
    if not code:
        if router is None:
            return {"ok": False, "error": "Neither bpy_script nor AI router was provided."}
        code = await _generate_bpy_from_prompt(router, prompt)

    ok_ast, reason = validate_blender_script(code)
    if not ok_ast and generated_by_ai and router is not None:
        repaired = await _repair_bpy_from_error(router, prompt, code, reason)
        ok_rep, rep_reason = validate_blender_script(repaired)
        if ok_rep:
            code = repaired
            ok_ast = True
        else:
            reason = rep_reason
    if not ok_ast:
        return {"ok": False, "error": reason}

    output_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (filename_stem or prompt[:32])).strip("_").lower() or "model"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"{slug}_{stamp}"
    blend_path = output_dir / f"{base}.blend"
    preview_path = output_dir / f"{base}_preview.png"
    script_path = output_dir / f"{base}_build.py"

    fmt = export_format.strip().lower().lstrip(".")
    export_path = output_dir / f"{base}.{fmt}" if fmt in {"glb", "gltf", "stl", "obj"} else None

    proc = None
    for attempt in range(2):
        full_script = build_blender_wrapper_script(
            body_code=code,
            blend_out=blend_path,
            preview_out=preview_path,
            export_format=fmt,
            export_out=export_path,
        )
        script_path.write_text(full_script, encoding="utf-8")

        proc = await asyncio.to_thread(
            subprocess.run,
            [blender_bin, "--background", "--python-exit-code", "1", "--python", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if proc.returncode == 0 and blend_path.is_file():
            break
        err_tail = (proc.stderr or proc.stdout or "Blender background build failed")[-800:]
        if attempt == 0 and generated_by_ai and router is not None:
            repaired = await _repair_bpy_from_error(router, prompt, code, err_tail)
            ok_rep, _ = validate_blender_script(repaired)
            if ok_rep:
                code = repaired
                continue
        return {"ok": False, "error": err_tail[-500:], "script_path": str(script_path)}

    visual_verdict = "skipped"
    if visual_check and generated_by_ai and router is not None and preview_path.is_file() and hasattr(router, "analyze_image"):
        try:
            v_prompt = (
                f"Inspect this Blender 3D preview render for the request: '{prompt}'. "
                "Check if the parts connect naturally and look recognizable (no detached/floating handle or broken mesh). "
                "Reply starting with 'LOOKS_GOOD' if acceptable, OR start with 'NEEDS_FIX: <concise geometry fix>'."
            )
            v_resp = await router.analyze_image(
                prompt=v_prompt,
                image_bytes=preview_path.read_bytes(),
                mime_type="image/png",
            )
            verdict = (v_resp.text or "").strip()
            visual_verdict = verdict[:240]
            if verdict.upper().startswith("NEEDS_FIX:"):
                fix_note = verdict.split(":", 1)[1].strip()
                repaired = await _repair_bpy_from_error(router, prompt, code, f"Visual alignment issue: {fix_note}")
                ok_rep, _ = validate_blender_script(repaired)
                if ok_rep:
                    full_script2 = build_blender_wrapper_script(
                        body_code=repaired,
                        blend_out=blend_path,
                        preview_out=preview_path,
                        export_format=fmt,
                        export_out=export_path,
                    )
                    script_path.write_text(full_script2, encoding="utf-8")
                    proc2 = await asyncio.to_thread(
                        subprocess.run,
                        [blender_bin, "--background", "--python-exit-code", "1", "--python", str(script_path)],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=120,
                    )
                    if proc2.returncode == 0 and blend_path.is_file():
                        visual_verdict = f"Auto-refined after visual check ({fix_note[:140]})"
        except Exception:
            pass

    opened_gui = False
    if open_in_blender:
        subprocess.Popen(
            [blender_bin, str(blend_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        opened_gui = True

    return {
        "ok": True,
        "blend_path": str(blend_path),
        "preview_path": str(preview_path) if preview_path.is_file() else "",
        "artifact_url": f"/api/vision/artifact/blender/{preview_path.name}" if preview_path.is_file() else "",
        "export_path": str(export_path) if export_path and export_path.is_file() else "",
        "script_path": str(script_path),
        "opened_in_blender": opened_gui,
        "visual_check": visual_verdict,
    }


async def render_blend_preview(blend_path: Path, *, output_dir: Path = BLENDER_DIR) -> dict[str, Any]:
    """Render a preview PNG from an existing .blend file."""
    blender_bin = find_blender()
    if not blender_bin:
        return {"ok": False, "error": "Blender is not installed."}
    if not blend_path.is_file():
        return {"ok": False, "error": f"Blend file not found: {blend_path}"}

    output_dir.mkdir(parents=True, exist_ok=True)
    preview_path = output_dir / f"{blend_path.stem}_render_{time.strftime('%H%M%S')}.png"
    proc = await asyncio.to_thread(
        subprocess.run,
        [blender_bin, "-b", str(blend_path), "-o", str(preview_path.with_suffix("")), "-F", "PNG", "-f", "1"],
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    rendered = preview_path if preview_path.is_file() else next(output_dir.glob(f"{preview_path.stem}*.png"), None)
    if proc.returncode != 0 or not rendered:
        return {"ok": False, "error": (proc.stderr or proc.stdout or "Render failed")[-400:]}
    return {
        "ok": True,
        "preview_path": str(rendered),
        "artifact_url": f"/api/vision/artifact/blender/{rendered.name}",
    }


def _send_live_sync(code: str, host: str = "127.0.0.1", port: int = 9876) -> dict[str, Any]:
    with socket.create_connection((host, port), timeout=15) as sock:
        sock.sendall(json.dumps({"code": code}).encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
    raw = b"".join(chunks).decode("utf-8").strip()
    return json.loads(raw) if raw else {"ok": False, "error": "Empty reply from Blender live bridge."}


async def send_live_blender_command(
    instruction_or_bpy: str,
    *,
    router: Any = None,
    host: str = "127.0.0.1",
    port: int = 9876,
) -> dict[str, Any]:
    """Send a validated bpy edit command to a running Blender instance with PARADOX Live Bridge add-on."""
    raw = instruction_or_bpy.strip()
    is_direct_bpy = "bpy." in raw or "bmesh." in raw
    generated_by_ai = False
    code = _strip_code_fences(raw) if is_direct_bpy else ""
    if not code:
        if router is None:
            return {"ok": False, "error": "Provide direct bpy code or AI router for live translation."}
        generated_by_ai = True
        sys_prompt = (
            "Translate the user's 3D edit instruction into minimal Blender Python (`bpy`) code to run inside an ALREADY OPEN Blender scene. "
            "Do NOT reset/clear the scene unless explicitly asked. Output ONLY Python code."
        )
        resp = await router.generate(
            system_prompt=sys_prompt,
            messages=[ChatMessage(role="user", content=raw)],
        )
        code = _strip_code_fences(resp.text)

    ok_ast, reason = validate_blender_script(code)
    if not ok_ast and generated_by_ai and router is not None:
        repaired = await _repair_bpy_from_error(router, raw, code, reason)
        ok_rep, rep_reason = validate_blender_script(repaired)
        if ok_rep:
            code = repaired
            ok_ast = True
        else:
            reason = rep_reason
    if not ok_ast:
        return {"ok": False, "error": reason}

    try:
        return await asyncio.to_thread(_send_live_sync, code, host, port)
    except OSError:
        return {
            "ok": False,
            "error": (
                f"Cannot reach live Blender add-on on {host}:{port}. "
                "Install & enable PARADOX Live 3D Bridge in Blender (or use BLENDER_CREATE for automatic generation)."
            ),
        }


def install_blender_addon() -> dict[str, Any]:
    """Install paradox_blender_addon.py into Blender's user addons directory."""
    src = Path(__file__).resolve().parent / "paradox_blender_addon.py"
    blender_bin = find_blender()
    candidates: list[Path] = []
    if blender_bin:
        res = subprocess.run(
            [blender_bin, "--background", "--python-expr", "import bpy; print('ADDON_DIR:' + bpy.utils.user_resource('SCRIPTS', path='addons', create=True))"],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        for line in res.stdout.splitlines():
            if line.startswith("ADDON_DIR:"):
                candidates.append(Path(line.split("ADDON_DIR:", 1)[1].strip()))
    if not candidates:
        candidates.append(Path.home() / "snap" / "blender" / "common" / ".config" / "blender" / "5.3" / "scripts" / "addons")

    target_dir = candidates[0]
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / "paradox_blender_addon.py"
    shutil.copy2(src, dest)
    return {
        "ok": True,
        "addon_path": str(dest),
        "instructions": "Open Blender -> Edit -> Preferences -> Add-ons -> enable 'PARADOX Live 3D Bridge' to accept live commands on port 9876.",
    }
