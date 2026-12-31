"""Read-only A/B benchmark comparing PARADOX's configured vision models on real frames.

Usage (on InstaBox or locally with .env configured):
    python evals/eval_two_brain_vision.py --image path/to/screenshot.png --goal "Open ms paint and draw a house"
    python evals/eval_two_brain_vision.py --image path/to/screenshot.png --mode ril --goal "Click Apple Music on the taskbar"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

from paradox.ai.router import ModelRouter
from paradox.config import load_settings
from paradox.planner.ril import parse_ril_command
from paradox.tools.vision_tools import annotate_coordinate_grid

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
_RIL_CMD_RE = re.compile(r"«\s*([^«»]+?)\s*»")


def _build_audit_prompt(goal: str) -> str:
    return (
        "You are a STRICT visual QA auditor. Inspect this screenshot and decide whether the user's goal is TRULY completed.\n"
        f"Goal: {goal}\n"
        "Rules:\n"
        "- Drawing/Canvas: ALL requested parts exist, properly oriented (roof peak ABOVE walls = smaller y!), no stray crossing lines.\n"
        "- Media playback: requested song visible AND Pause icon (❚❚) or advancing timer confirms playback.\n"
        "- Apps/Games: target app is foreground and usable.\n"
        'Reply ONLY with compact JSON: {"pass": true/false, "observed": "factual description", "missing": "what must be fixed"}'
    )


def _build_ril_prompt(goal: str) -> str:
    return (
        "You are PARADOX Skydive. Reply ONLY with 1-2 PARADOX-RIL commands using INTEGER coords 0..1000 "
        "(read cyan ruler ticks on edges): «click 500,300» «dclick 420,380» «key ctrl+l» «type! \"text\"» «done \"summary\"».\n"
        f"Goal: {goal}"
    )


async def _bench_one(
    router: ModelRouter,
    prov_name: str,
    model_id: str,
    image_bytes: bytes,
    prompt: str,
    mode: str,
) -> dict[str, Any]:
    prov = router.providers.get(prov_name)
    if prov is None or not prov.is_configured():
        return {"provider": prov_name, "model": model_id, "status": "skipped (not configured)"}
    t0 = time.perf_counter()
    try:
        resp = await prov.analyze_image(
            model=model_id,
            prompt=prompt,
            image_bytes=image_bytes,
            mime_type="image/jpeg",
            timeout_sec=25.0,
        )
        ms = int((time.perf_counter() - t0) * 1000)
        text = (resp.text or "").strip()
        if mode == "audit":
            m = _JSON_BLOCK_RE.search(text)
            parsed = json.loads(m.group(0)) if m else None
            valid = isinstance(parsed, dict) and "pass" in parsed
            verdict = f"pass={parsed.get('pass')}" if valid else "invalid_json"
        else:
            cmds = [parse_ril_command(m.group(1)) for m in _RIL_CMD_RE.finditer(text)]
            good = [c for c in cmds if c is not None]
            valid = bool(good)
            verdict = f"{len(good)} valid RIL" if valid else "invalid_ril"
        return {
            "provider": prov_name,
            "model": model_id,
            "latency_ms": ms,
            "valid": valid,
            "verdict": verdict,
            "preview": text.replace("\n", " ")[:140],
        }
    except Exception as exc:
        return {
            "provider": prov_name,
            "model": model_id,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "valid": False,
            "verdict": f"error: {str(exc)[:60]}",
            "preview": "",
        }


async def main_async(image_path: Path, goal: str, mode: str) -> None:
    settings = load_settings()
    router = ModelRouter(settings)
    raw = image_path.read_bytes()
    frame = annotate_coordinate_grid(raw, som_elements=None, cursor_norm=None)
    prompt = _build_audit_prompt(goal) if mode == "audit" else _build_ril_prompt(goal)

    candidates = [
        (settings.vision_provider, settings.vision_model),
        ("gemini", "gemini-3.1-flash-lite"),
        ("gemini", "gemini-3-flash-preview"),
        ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
        (settings.vision_expert_provider, settings.vision_expert_model),
    ]
    dedup: list[tuple[str, str]] = []
    for pair in candidates:
        if pair not in dedup:
            dedup.append(pair)

    print(f"Benchmarking {len(dedup)} vision model(s) on '{image_path.name}' [mode={mode}]")
    print(f"Goal: {goal}\n")
    print(f"{'PROVIDER':<15} {'MODEL':<42} {'MS':>6}  {'VALID':<6} {'VERDICT':<18} PREVIEW")
    print("-" * 130)
    try:
        for prov_name, model_id in dedup:
            row = await _bench_one(router, prov_name, model_id, frame, prompt, mode)
            if "status" in row:
                print(f"{prov_name:<15} {model_id:<42} {'-':>6}  {'-':<6} {row['status']:<18}")
                continue
            print(
                f"{row['provider']:<15} {row['model']:<42} {row['latency_ms']:>6}  "
                f"{str(row['valid']):<6} {row['verdict']:<18} {row['preview']}"
            )
    finally:
        await router.aclose()


def main() -> None:
    ap = argparse.ArgumentParser(description="Benchmark configured PARADOX vision models side-by-side.")
    ap.add_argument("--image", required=True, help="Path to a desktop screenshot (PNG/JPG).")
    ap.add_argument("--goal", default="Open ms paint and draw a house", help="Goal to audit or execute.")
    ap.add_argument("--mode", choices=("audit", "ril"), default="audit", help="Prompt mode.")
    args = ap.parse_args()
    asyncio.run(main_async(Path(args.image), args.goal, args.mode))


if __name__ == "__main__":
    main()
