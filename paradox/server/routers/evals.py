"""API routes for provider circuit-breaker health, system readiness, and automated evals."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field


class AimTrainerResult(BaseModel):
    targets: int = Field(..., ge=1, le=200)
    misses: int = Field(default=0, ge=0)
    mean_ms: float = Field(..., ge=0.0)
    median_ms: float = Field(..., ge=0.0)
    min_ms: float = Field(..., ge=0.0)
    max_ms: float = Field(..., ge=0.0)
    samples_ms: list[float] = Field(default_factory=list)


def _check_system_readiness(env_path: Path, calendar_ics_path: Path) -> dict[str, Any]:
    """Inspect optional/pending PARADOX integrations and return concrete status + next action."""
    def _has_bin(name: str) -> str | None:
        return shutil.which(name)

    blender_bin = _has_bin("blender") or ("/snap/bin/blender" if Path("/snap/bin/blender").exists() else None)
    adb_bin = _has_bin("adb")
    ffmpeg_bin = _has_bin("ffmpeg")
    tesseract_bin = _has_bin("tesseract")
    git_bin = _has_bin("git")
    cal_url = bool(os.environ.get("CALENDAR_ICS_URL", "").strip())
    return {
        "items": [
            {
                "id": "adb",
                "label": "Android ADB bridge",
                "ready": bool(adb_bin),
                "detail": adb_bin or "Install android-tools-adb for phone control.",
            },
            {
                "id": "blender",
                "label": "Blender 3D engine",
                "ready": bool(blender_bin),
                "detail": blender_bin or "Install Blender to enable BLENDER_CREATE/LIVE.",
            },
            {
                "id": "tesseract",
                "label": "Tesseract OCR",
                "ready": bool(tesseract_bin),
                "detail": tesseract_bin or "Install tesseract-ocr for screen text extraction.",
            },
            {
                "id": "ffmpeg",
                "label": "FFmpeg media tools",
                "ready": bool(ffmpeg_bin),
                "detail": ffmpeg_bin or "Install ffmpeg for audio/video pipelines.",
            },
            {
                "id": "git",
                "label": "Git CLI",
                "ready": bool(git_bin),
                "detail": git_bin or "Install git for repo inspection and isolated worktrees.",
            },
            {
                "id": "calendar_ics",
                "label": "Calendar ICS sync",
                "ready": cal_url or calendar_ics_path.exists(),
                "detail": "External ICS URL active" if cal_url else ("Local calendar.ics ready" if calendar_ics_path.exists() else "Add CALENDAR_ICS_URL or create an event."),
            },
            {
                "id": "env_file",
                "label": "Local secrets file",
                "ready": env_path.exists(),
                "detail": str(env_path) if env_path.exists() else "Create ~/.paradox/.env (chmod 600) for API keys.",
            },
        ]
    }


def build_evals_router(router_ai: Any, env_path: Path, calendar_ics_path: Path) -> APIRouter:
    api = APIRouter(prefix="/api", tags=["evals-and-readiness"])
    report_path = Path(__file__).resolve().parents[3] / "evals" / "latest_report.json"
    osworld_path = Path(__file__).resolve().parents[3] / "evals" / "latest_osworld.json"
    aim_path = Path(__file__).resolve().parents[3] / "evals" / "latest_aim_trainer.json"

    @api.get("/providers/health")
    async def providers_health() -> dict[str, Any]:
        return {
            "providers": {
                name: {"configured": prov.is_configured()}
                for name, prov in router_ai.providers.items()
            },
            "circuit_breaker": router_ai.health_snapshot(),
        }

    @api.get("/system/readiness")
    async def system_readiness() -> dict[str, Any]:
        return await asyncio.to_thread(_check_system_readiness, env_path, calendar_ics_path)

    @api.get("/evals/latest")
    async def get_latest_eval() -> dict[str, Any]:
        if not report_path.exists():
            return {"ok": False, "detail": "No eval report yet. Run POST /api/evals/run or python -m evals.run_evals."}
        return {"ok": True, "report": json.loads(report_path.read_text(encoding="utf-8"))}

    @api.post("/evals/run")
    async def run_evals_endpoint() -> dict[str, Any]:
        from evals.run_evals import run_all_evals

        report = await asyncio.to_thread(run_all_evals, True)
        return {"ok": True, "report": report}

    @api.get("/evals/profiler")
    async def evals_profiler() -> dict[str, Any]:
        from evals.profiler import DEFAULT_PROFILER
        from paradox.tools.safety_probe import DEFAULT_SAFETY_PROBE

        return {
            "profiler": DEFAULT_PROFILER.snapshot(),
            "safety_probe": DEFAULT_SAFETY_PROBE.stats(),
        }

    @api.post("/evals/osworld")
    async def run_osworld_endpoint() -> dict[str, Any]:
        from evals.osworld_tasks import run_osworld_local_suite

        report = await run_osworld_local_suite()
        osworld_path.parent.mkdir(parents=True, exist_ok=True)
        osworld_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return {"ok": True, "report": report}

    @api.get("/evals/osworld/latest")
    async def get_osworld_latest() -> dict[str, Any]:
        if not osworld_path.exists():
            return {"ok": False, "detail": "No OSWorld local report yet. Call POST /api/evals/osworld."}
        return {"ok": True, "report": json.loads(osworld_path.read_text(encoding="utf-8"))}

    @api.post("/evals/aim-trainer")
    async def save_aim_trainer(req: AimTrainerResult) -> dict[str, Any]:
        data = req.model_dump()
        aim_path.parent.mkdir(parents=True, exist_ok=True)
        aim_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return {"ok": True, "result": data}

    @api.get("/evals/aim-trainer")
    async def get_aim_trainer() -> dict[str, Any]:
        if not aim_path.exists():
            return {"ok": False, "detail": "No Aim Trainer result recorded yet. Open /aim-trainer."}
        return {"ok": True, "result": json.loads(aim_path.read_text(encoding="utf-8"))}

    return api
