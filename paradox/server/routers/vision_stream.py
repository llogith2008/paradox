"""API routes for Skydive-inspired adaptive frame-delta streaming metrics and ingestion."""

from __future__ import annotations

import base64
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field


class FrameDeltaUploadRequest(BaseModel):
    image_base64: str = Field(..., min_length=16)


def build_vision_stream_router(screen_mgr: Any, hub: Any) -> APIRouter:
    router = APIRouter(prefix="/api/vision", tags=["vision-stream"])

    @router.get("/stream-stats")
    async def get_stream_stats() -> dict[str, Any]:
        return {
            "active": screen_mgr.has_fresh_hud_frame(),
            "stats": screen_mgr.delta_stream.stats(),
        }

    @router.post("/stream-reset")
    async def reset_stream_stats() -> dict[str, Any]:
        screen_mgr.delta_stream.reset()
        return {"ok": True, "stats": screen_mgr.delta_stream.stats()}

    @router.post("/frame-delta")
    async def ingest_frame_delta(req: FrameDeltaUploadRequest) -> dict[str, Any]:
        raw = req.image_base64.split(",", 1)[-1]
        try:
            img_bytes = base64.b64decode(raw, validate=True)
            info = screen_mgr.update_hud_frame(img_bytes)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid frame payload: {exc}") from exc
        await hub.broadcast("screen_delta", info)
        return {"ok": True, **info}

    return router
