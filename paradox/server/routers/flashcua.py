"""FastAPI routes for optional remote FlashCUA GPU worker & grounding specialist."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field


class FlashCUAStepRequest(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=400)
    roi_box: list[int] | None = None
    delta_t_ms: int | None = None


def build_flashcua_router(
    flashcua_worker: Any,
    specialist_grounder: Any,
    screen_mgr: Any,
) -> APIRouter:
    router = APIRouter(prefix="/api/flashcua", tags=["flashcua"])

    @router.get("/status")
    async def flashcua_status() -> dict[str, Any]:
        return {
            "worker": flashcua_worker.status(),
            "specialist_grounder": specialist_grounder.status(),
        }

    @router.post("/probe")
    async def flashcua_probe() -> dict[str, Any]:
        return await flashcua_worker.check_health()

    @router.post("/step")
    async def flashcua_step(req: FlashCUAStepRequest) -> dict[str, Any]:
        if not flashcua_worker.is_configured():
            raise HTTPException(status_code=503, detail="FLASHCUA_BASE_URL is not configured.")
        shot = screen_mgr.capture_screen()
        if not shot.ok or not shot.png_bytes:
            raise HTTPException(status_code=503, detail=shot.error or "Screen capture unavailable.")
        roi = tuple(int(v) for v in req.roi_box) if req.roi_box and len(req.roi_box) == 4 else None
        return await flashcua_worker.step(
            frame_bytes=shot.png_bytes,
            instruction=req.instruction,
            roi_box=roi,  # type: ignore[arg-type]
            delta_t_ms=req.delta_t_ms,
        )

    return router
