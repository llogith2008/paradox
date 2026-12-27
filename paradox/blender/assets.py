"""Free CC0 3D asset search & import from PolyHaven (522+ photorealistic models)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from paradox.blender.bridge import build_blender_wrapper_script, find_blender
from paradox.config import BLENDER_DIR

_HEADERS = {"User-Agent": "paradox-blender-assets"}
_CATALOG_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}


def _fetch_json_sync(url: str, timeout: float = 15.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download_file_sync(url: str, dest: Path, timeout: float = 30.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        return
    req = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        dest.write_bytes(resp.read())


async def search_polyhaven_models(query: str, limit: int = 8) -> dict[str, Any]:
    """Search PolyHaven's free CC0 3D model catalog by keyword/tags."""
    now = time.time()
    if not _CATALOG_CACHE["data"] or (now - _CATALOG_CACHE["ts"]) > 1800:
        try:
            catalog = await asyncio.to_thread(_fetch_json_sync, "https://api.polyhaven.com/assets?t=models")
            _CATALOG_CACHE["data"] = catalog
            _CATALOG_CACHE["ts"] = now
        except Exception as exc:
            return {"ok": False, "error": f"PolyHaven catalog fetch failed: {exc}", "results": []}

    tokens = [t for t in re.split(r"[^a-z0-9]+", (query or "").lower()) if t]
    scored: list[tuple[int, dict[str, Any]]] = []
    for asset_id, meta in _CATALOG_CACHE["data"].items():
        name = str(meta.get("name") or asset_id)
        tags = [str(t).lower() for t in (meta.get("tags") or [])]
        cats = [str(c).lower() for c in (meta.get("categories") or [])]
        haystack = f"{asset_id.lower()} {name.lower()} {' '.join(tags)} {' '.join(cats)}"
        score = sum(3 if t in asset_id.lower() else 2 if t in tags else 1 for t in tokens if t in haystack)
        if score > 0 or not tokens:
            scored.append((score, {
                "id": asset_id,
                "name": name,
                "tags": tags[:8],
                "categories": cats[:5],
            }))

    scored.sort(key=lambda item: (-item[0], item[1]["id"]))
    results = [item[1] for item in scored[:max(1, min(limit, 20))]]
    return {"ok": True, "count": len(results), "results": results}


async def import_polyhaven_model(
    asset_id: str,
    *,
    resolution: str = "1k",
    output_dir: Path = BLENDER_DIR,
    open_in_blender: bool = False,
) -> dict[str, Any]:
    """Download a PolyHaven CC0 glTF model + textures and render it in PARADOX Cycles studio."""
    blender_bin = find_blender()
    if not blender_bin:
        return {"ok": False, "error": "Blender is not installed on this system."}

    raw_id = (asset_id or "").split("(")[0].strip()
    clean_id = re.sub(r"[^a-zA-Z0-9_-]+", "", raw_id.replace(" ", "_").replace("-", "_"))
    if not clean_id:
        return {"ok": False, "error": "Invalid PolyHaven asset_id."}

    if not _CATALOG_CACHE["data"]:
        try:
            _CATALOG_CACHE["data"] = await asyncio.to_thread(_fetch_json_sync, "https://api.polyhaven.com/assets?t=models")
            _CATALOG_CACHE["ts"] = time.time()
        except Exception:
            pass
    if _CATALOG_CACHE["data"] and clean_id not in _CATALOG_CACHE["data"]:
        low = clean_id.lower()
        raw_low = (asset_id or "").strip().lower()
        matched = None
        for k, meta in _CATALOG_CACHE["data"].items():
            if k.lower() == low or str(meta.get("name") or "").strip().lower() == raw_low:
                matched = k
                break
        if not matched:
            sr = await search_polyhaven_models(raw_id.replace("_", " "), limit=1)
            if sr.get("ok") and sr.get("results"):
                matched = sr["results"][0]["id"]
        if matched:
            clean_id = matched

    try:
        files_meta = await asyncio.to_thread(_fetch_json_sync, f"https://api.polyhaven.com/files/{clean_id}")
    except Exception as exc:
        return {"ok": False, "error": f"Failed to fetch PolyHaven files for '{clean_id}': {exc}"}

    gltf_block = (files_meta.get("gltf") or {}).get(resolution) or (files_meta.get("gltf") or {}).get("1k")
    if not gltf_block or "gltf" not in gltf_block:
        return {"ok": False, "error": f"No glTF package available for PolyHaven asset '{clean_id}'."}

    main_info = gltf_block["gltf"]
    cache_dir = output_dir / "polyhaven_cache" / clean_id / resolution
    main_url = str(main_info["url"])
    main_name = Path(urllib.parse.urlparse(main_url).path).name or f"{clean_id}.gltf"
    gltf_path = cache_dir / main_name

    try:
        await asyncio.to_thread(_download_file_sync, main_url, gltf_path)
        for rel_path, inc_info in (main_info.get("include") or {}).items():
            inc_url = str(inc_info.get("url") or "")
            if inc_url:
                safe_rel = Path(*[p for p in Path(rel_path).parts if p not in ("", ".", "..")])
                await asyncio.to_thread(_download_file_sync, inc_url, cache_dir / safe_rel)
    except Exception as exc:
        return {"ok": False, "error": f"Download failed for '{clean_id}': {exc}"}

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"ph_{clean_id}_{stamp}"
    blend_path = output_dir / f"{base}.blend"
    preview_path = output_dir / f"{base}_preview.png"
    script_path = output_dir / f"{base}_build.py"

    body_code = f"bpy.ops.import_scene.gltf(filepath={json.dumps(str(gltf_path))})"
    full_script = build_blender_wrapper_script(
        body_code=body_code,
        blend_out=blend_path,
        preview_out=preview_path,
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
    if proc.returncode != 0 or not blend_path.is_file():
        err_tail = (proc.stderr or proc.stdout or "Blender glTF import failed")[-500:]
        return {"ok": False, "error": err_tail, "script_path": str(script_path)}

    if open_in_blender:
        subprocess.Popen([blender_bin, str(blend_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    return {
        "ok": True,
        "asset_id": clean_id,
        "blend_path": str(blend_path),
        "preview_path": str(preview_path) if preview_path.is_file() else "",
        "artifact_url": f"/api/vision/artifact/blender/{preview_path.name}" if preview_path.is_file() else "",
    }


def _infer_studio_material_bpy(prompt: str, material: str = "") -> str:
    """Return optional bpy Principled BSDF snippet for single-mesh AI 3D sculptures."""
    spec = (material or "").strip().lower()
    low = f"{spec} {(prompt or '').lower()}"
    color = None
    rough = 0.25
    metal = 0.0
    coat = 0.35
    if any(w in low for w in ("gold", "brass")):
        color, rough, metal, coat = (0.92, 0.72, 0.22, 1.0), 0.22, 0.95, 0.2
    elif any(w in low for w in ("chrome", "silver", "steel", "aluminum")):
        color, rough, metal, coat = (0.82, 0.84, 0.86, 1.0), 0.18, 0.95, 0.2
    elif "red" in low or "crimson" in low or "ferrari" in low:
        color, rough, metal, coat = (0.68, 0.04, 0.04, 1.0), 0.18, 0.1, 0.8
    elif "blue" in low:
        color, rough, metal, coat = (0.04, 0.22, 0.68, 1.0), 0.20, 0.1, 0.7
    elif "black" in low or "matte" in low or "carbon" in low:
        color, rough, metal, coat = (0.06, 0.06, 0.07, 1.0), 0.28, 0.15, 0.5
    elif "green" in low or "emerald" in low:
        color, rough, metal, coat = (0.06, 0.42, 0.14, 1.0), 0.24, 0.05, 0.5
    elif "ceramic" in low or "porcelain" in low or "white" in low:
        color, rough, metal, coat = (0.90, 0.89, 0.87, 1.0), 0.15, 0.0, 0.6
    elif "wood" in low:
        color, rough, metal, coat = (0.36, 0.20, 0.09, 1.0), 0.55, 0.0, 0.1
    if color is None:
        return ""
    return f"""
mat = bpy.data.materials.new(name="PARADOX_AI3D_Finish")
mat.use_nodes = True
bsdf = mat.node_tree.nodes.get("Principled BSDF")
if bsdf:
    bsdf.inputs["Base Color"].default_value = {color}
    bsdf.inputs["Roughness"].default_value = {rough}
    bsdf.inputs["Metallic"].default_value = {metal}
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = {coat}
for obj in bpy.context.scene.objects:
    if obj.type == 'MESH' and not obj.name.startswith("PARADOX_"):
        obj.data.materials.clear()
        obj.data.materials.append(mat)
"""


async def _generate_reference_image_bytes(client: httpx.AsyncClient, studio_prompt: str) -> bytes | None:
    """Try multiple free ZeroGPU Gradio T2I spaces until one returns a reference image."""
    backends = [
        ("https://black-forest-labs-flux-1-schnell.hf.space/gradio_api/call/infer", [studio_prompt, 0, True, 768, 768, 4]),
        ("https://mrfakename-z-image-turbo.hf.space/gradio_api/call/generate_image", [studio_prompt, 768, 768, 9, 42, True]),
        ("https://multimodalart-flux-1-merged.hf.space/gradio_api/call/infer", [studio_prompt, 0, True, 768, 768, 3.5, 8]),
    ]
    for call_url, payload in backends:
        try:
            r1 = await client.post(call_url, json={"data": payload}, timeout=30.0)
            if r1.status_code != 200:
                continue
            eid = r1.json().get("event_id")
            if not eid:
                continue
            img_url = None
            async with client.stream("GET", f"{call_url}/{eid}", timeout=90.0) as s1:
                async for line in s1.aiter_lines():
                    if line.startswith("data: "):
                        try:
                            arr = json.loads(line[6:])
                            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                                img_url = arr[0].get("url")
                        except Exception:
                            pass
            if not img_url:
                continue
            img_resp = await client.get(img_url, timeout=30.0)
            if img_resp.status_code == 200 and len(img_resp.content) > 2000:
                pil_img = Image.open(io.BytesIO(img_resp.content)).convert("RGB")
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG")
                return buf.getvalue()
        except Exception:
            continue
    return None


async def _generate_glb_via_tripo_api(client: httpx.AsyncClient, prompt: str, api_key: str) -> bytes | None:
    """Option A1: Dedicated Tripo3D API (full PBR-textured .glb, no ZeroGPU quota)."""
    hdrs = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        r = await client.post(
            "https://api.tripo3d.ai/v2/openapi/task",
            headers=hdrs,
            json={"type": "text_to_model", "prompt": prompt},
            timeout=30.0,
        )
        if r.status_code != 200:
            return None
        task_id = (r.json().get("data") or {}).get("task_id")
        if not task_id:
            return None
        for _ in range(60):
            await asyncio.sleep(3.0)
            poll = await client.get(f"https://api.tripo3d.ai/v2/openapi/task/{task_id}", headers=hdrs, timeout=20.0)
            if poll.status_code != 200:
                continue
            data = poll.json().get("data") or {}
            status = str(data.get("status") or "").lower()
            if status == "success":
                out = data.get("output") or {}
                glb_url = out.get("pbr_model") or out.get("model") or out.get("base_model")
                if glb_url:
                    dl = await client.get(glb_url, timeout=60.0)
                    if dl.status_code == 200 and len(dl.content) > 1000:
                        return dl.content
                return None
            if status in {"failed", "cancelled", "banned", "expired"}:
                return None
    except Exception:
        return None
    return None


async def _generate_glb_via_meshy_api(client: httpx.AsyncClient, prompt: str, api_key: str) -> bytes | None:
    """Option A2: Dedicated Meshy v2 Text-to-3D API (full PBR .glb, no ZeroGPU quota)."""
    hdrs = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        r = await client.post(
            "https://api.meshy.ai/openapi/v2/text-to-3d",
            headers=hdrs,
            json={"mode": "preview", "prompt": prompt, "art_style": "realistic"},
            timeout=30.0,
        )
        if r.status_code not in (200, 202):
            return None
        task_id = r.json().get("result")
        if not task_id:
            return None
        for _ in range(60):
            await asyncio.sleep(3.0)
            poll = await client.get(f"https://api.meshy.ai/openapi/v2/text-to-3d/{task_id}", headers=hdrs, timeout=20.0)
            if poll.status_code != 200:
                continue
            data = poll.json()
            status = str(data.get("status") or "").upper()
            if status == "SUCCEEDED":
                glb_url = (data.get("model_urls") or {}).get("glb")
                if glb_url:
                    dl = await client.get(glb_url, timeout=60.0)
                    if dl.status_code == 200 and len(dl.content) > 1000:
                        return dl.content
                return None
            if status in {"FAILED", "EXPIRED"}:
                return None
    except Exception:
        return None
    return None


async def _generate_glb_via_hunyuan(client: httpx.AsyncClient, png_bytes: bytes, filename: str) -> bytes | None:
    """Try Tencent/Hunyuan3D-2 ZeroGPU space for Image-to-3D (.glb)."""
    try:
        up = await client.post(
            "https://tencent-hunyuan3d-2.hf.space/upload",
            files={"files": (filename, png_bytes, "image/png")},
            timeout=45.0,
        )
        if up.status_code != 200:
            return None
        remote_path = up.json()[0]
        r2 = await client.post(
            "https://tencent-hunyuan3d-2.hf.space/call/shape_generation",
            json={
                "data": [
                    None,
                    {"path": remote_path, "meta": {"_type": "gradio.FileData"}},
                    None, None, None, None,
                    20, 5.5, 42, 256, True, 8000, True,
                ]
            },
            timeout=30.0,
        )
        if r2.status_code != 200:
            return None
        eid2 = r2.json().get("event_id")
        if not eid2:
            return None
        glb_remote_path = None
        async with client.stream(
            "GET",
            f"https://tencent-hunyuan3d-2.hf.space/call/shape_generation/{eid2}",
            timeout=120.0,
        ) as s2:
            async for line in s2.aiter_lines():
                if line.startswith("data: "):
                    try:
                        arr = json.loads(line[6:])
                        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                            val = arr[0].get("value") if isinstance(arr[0].get("value"), dict) else arr[0]
                            glb_remote_path = val.get("path")
                    except Exception:
                        pass
        if not glb_remote_path:
            return None
        glb_resp = await client.get(f"https://tencent-hunyuan3d-2.hf.space/file={glb_remote_path}", timeout=60.0)
        if glb_resp.status_code == 200 and len(glb_resp.content) > 1000:
            return glb_resp.content
    except Exception:
        return None
    return None


async def _generate_glb_via_triposg(client: httpx.AsyncClient, png_bytes: bytes, filename: str) -> bytes | None:
    """Fallback to VAST-AI/TripoSG ZeroGPU space for Image-to-3D (.glb)."""
    try:
        up = await client.post(
            "https://vast-ai-triposg.hf.space/gradio_api/upload",
            files={"files": (filename, png_bytes, "image/png")},
            timeout=45.0,
        )
        if up.status_code != 200:
            return None
        remote_path = up.json()[0]
        r2 = await client.post(
            "https://vast-ai-triposg.hf.space/gradio_api/call/image_to_3d",
            json={
                "data": [
                    {"path": remote_path, "meta": {"_type": "gradio.FileData"}},
                    0, 50, 7.0, True, 50000,
                ]
            },
            timeout=30.0,
        )
        if r2.status_code != 200:
            return None
        eid2 = r2.json().get("event_id")
        if not eid2:
            return None
        glb_url = None
        glb_path_remote = None
        async with client.stream(
            "GET",
            f"https://vast-ai-triposg.hf.space/gradio_api/call/image_to_3d/{eid2}",
            timeout=120.0,
        ) as s2:
            async for line in s2.aiter_lines():
                if line.startswith("data: "):
                    try:
                        arr = json.loads(line[6:])
                        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                            val = arr[0].get("value") if isinstance(arr[0].get("value"), dict) else arr[0]
                            glb_url = val.get("url")
                            glb_path_remote = val.get("path")
                    except Exception:
                        pass
        dl_url = glb_url or (f"https://vast-ai-triposg.hf.space/gradio_api/file={glb_path_remote}" if glb_path_remote else None)
        if not dl_url:
            return None
        glb_resp = await client.get(dl_url, timeout=60.0)
        if glb_resp.status_code == 200 and len(glb_resp.content) > 1000:
            return glb_resp.content
    except Exception:
        return None
    return None


async def generate_ai_3d_model(
    prompt: str,
    *,
    material: str = "",
    count: int = 1,
    output_dir: Path = BLENDER_DIR,
    open_in_blender: bool = False,
) -> dict[str, Any]:
    """Generate a real sculpted 3D .glb mesh from text via FLUX/Z-Image -> Hunyuan3D-2/TripoSG and render in Blender."""
    blender_bin = find_blender()
    if not blender_bin:
        return {"ok": False, "error": "Blender is not installed on this system."}

    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {"ok": False, "error": "Empty 3D generation prompt."}

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", clean_prompt)[:30].strip("_").lower() or "ai3d"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"ai3d_{slug}_{stamp}"
    output_dir.mkdir(parents=True, exist_ok=True)
    ref_path = output_dir / f"{base}_ref.png"
    glb_path = output_dir / f"{base}.glb"
    blend_path = output_dir / f"{base}.blend"
    preview_path = output_dir / f"{base}_preview.png"
    script_path = output_dir / f"{base}_build.py"

    studio_prompt = (
        f"{clean_prompt}, 3d product render, three-quarter front view, centered, "
        "isolated on plain solid white studio background, no text, no watermark"
    )

    glb_bytes: bytes | None = None
    has_pbr_texture = False
    try:
        tripo_key = os.environ.get("TRIPO_API_KEY", "").strip()
        meshy_key = os.environ.get("MESHY_API_KEY", "").strip()
        hf_token = os.environ.get("HF_TOKEN", "").strip()
        auth_headers = {"Authorization": f"Bearer {hf_token}"} if hf_token else {}
        async with httpx.AsyncClient(timeout=180.0, headers=auth_headers, follow_redirects=True) as client:
            # Option A: Dedicated 3D APIs first (full PBR textures, reliable, no ZeroGPU limits)
            if tripo_key:
                glb_bytes = await _generate_glb_via_tripo_api(client, clean_prompt, tripo_key)
                if glb_bytes:
                    has_pbr_texture = True
            if not glb_bytes and meshy_key:
                glb_bytes = await _generate_glb_via_meshy_api(client, clean_prompt, meshy_key)
                if glb_bytes:
                    has_pbr_texture = True

            # Free fallback: Text -> Studio Image -> Image-to-3D (Hunyuan3D-2 / TripoSG)
            if not glb_bytes:
                png_bytes = await _generate_reference_image_bytes(client, studio_prompt)
                if not png_bytes:
                    return {
                        "ok": False,
                        "error": (
                            "Free HuggingFace ZeroGPU T2I quota is temporarily exhausted and no TRIPO_API_KEY / MESHY_API_KEY is configured. "
                            "Add TRIPO_API_KEY or MESHY_API_KEY to .env for reliable Text-to-3D, or use BLENDER_SEARCH_ASSET for PolyHaven CC0 models."
                        ),
                    }
                ref_path.write_bytes(png_bytes)
                glb_bytes = await _generate_glb_via_hunyuan(client, png_bytes, f"{base}.png")
                if not glb_bytes:
                    glb_bytes = await _generate_glb_via_triposg(client, png_bytes, f"{base}.png")
            if not glb_bytes:
                return {"ok": False, "error": "3D mesh generation failed or timed out across all configured backends."}
            glb_path.write_bytes(glb_bytes)
    except Exception as exc:
        return {"ok": False, "error": f"AI 3D generation failed: {exc}"}

    n_copies = max(1, min(int(count or 1), 6))
    mat_code = "" if (has_pbr_texture and not material.strip()) else _infer_studio_material_bpy(clean_prompt, material)
    if n_copies == 1:
        import_code = f"bpy.ops.import_scene.gltf(filepath={json.dumps(str(glb_path))})"
    else:
        import_code = f"""
for _i in range({n_copies}):
    _before = set(bpy.data.objects)
    bpy.ops.import_scene.gltf(filepath={json.dumps(str(glb_path))})
    _added = [o for o in bpy.data.objects if o not in _before]
    _xs = [v[0] for o in _added if o.type == 'MESH' for v in [o.matrix_world @ mathutils.Vector(c) for c in o.bound_box]]
    _span = max(0.5, (max(_xs) - min(_xs)) if _xs else 1.5) * 1.45
    _offset = (_i - ({n_copies} - 1) / 2.0) * _span
    for o in _added:
        if o.parent is None:
            o.location.x += _offset
"""
    body_code = f"{import_code}\n{mat_code}"
    full_script = build_blender_wrapper_script(
        body_code=body_code,
        blend_out=blend_path,
        preview_out=preview_path,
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
    if proc.returncode != 0 or not blend_path.is_file():
        err_tail = (proc.stderr or proc.stdout or "Blender glTF import failed")[-500:]
        return {"ok": False, "error": err_tail, "script_path": str(script_path)}

    if open_in_blender:
        subprocess.Popen([blender_bin, str(blend_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    return {
        "ok": True,
        "glb_path": str(glb_path),
        "ref_image_path": str(ref_path),
        "blend_path": str(blend_path),
        "preview_path": str(preview_path) if preview_path.is_file() else "",
        "artifact_url": f"/api/vision/artifact/blender/{preview_path.name}" if preview_path.is_file() else "",
    }
