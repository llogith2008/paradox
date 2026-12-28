"""FastAPI routes & binary WebSocket for PARADOX full-duplex perception/action."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field


class DuplexStartRequest(BaseModel):
    fps: float = Field(default=4.0, ge=0.5, le=12.0)


class BargeInRequest(BaseModel):
    reason: str = Field(default="user_interrupt", max_length=120)


class GroundingProbeRequest(BaseModel):
    target: str = Field(..., min_length=1, max_length=160)
    app_name: str = ""
    allow_vlm: bool = False


def build_duplex_router(
    duplex: Any,
    screen_mgr: Any,
    grounder: Any,
    hub: Any,
    is_authorized_fn: Any = None,
) -> APIRouter:
    router = APIRouter(tags=["duplex"])

    @router.get("/api/duplex/status")
    async def duplex_status() -> dict[str, Any]:
        return {
            **duplex.status(),
            "grounding_stats": grounder.stats(),
        }

    @router.post("/api/duplex/start")
    async def duplex_start(req: DuplexStartRequest | None = None) -> dict[str, Any]:
        fps = req.fps if req is not None else 4.0

        def _capture() -> bytes | None:
            shot = screen_mgr.capture_screen()
            return shot.png_bytes if (shot.ok and shot.png_bytes) else None

        return await duplex.start(_capture, fps=fps)

    @router.post("/api/duplex/stop")
    async def duplex_stop() -> dict[str, Any]:
        return await duplex.stop()

    @router.post("/api/duplex/barge-in")
    async def duplex_barge_in(req: BargeInRequest | None = None) -> dict[str, Any]:
        reason = req.reason if req is not None else "user_interrupt"
        return await duplex.barge_in(reason=reason)

    @router.get("/api/duplex/spine/recall")
    async def spine_recall(q: str = "", dhash: str = "", limit: int = 5) -> dict[str, Any]:
        return {
            "entries": duplex.spine.recall(q, dhash=dhash, limit=limit),
            "stats": duplex.spine.stats(),
        }

    @router.post("/api/duplex/ground")
    async def duplex_ground(req: GroundingProbeRequest) -> dict[str, Any]:
        shot = screen_mgr.capture_screen()
        if not shot.ok or not shot.png_bytes:
            raise HTTPException(status_code=503, detail=shot.error or "Screen capture unavailable.")
        res = await grounder.locate(
            req.target,
            app_name=req.app_name,
            image_bytes=shot.png_bytes,
            allow_vlm=req.allow_vlm,
        )
        return res.to_dict()

    @router.websocket("/ws/stream")
    async def binary_stream_ws(ws: WebSocket) -> None:
        """Persistent binary WebSocket for zero-base64 frame-delta & barge-in streaming."""
        if is_authorized_fn is not None:
            client_host = ws.client.host if ws.client else None
            ok, _ = is_authorized_fn(ws.headers, ws.query_params, ws.cookies, client_host)
            if not ok:
                await ws.close(code=4401)
                return
        await ws.accept()
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    raw = msg["bytes"]
                    info = duplex.ingest_frame(raw)
                    await ws.send_json({"event": "frame_delta", "data": info})
                    if not info.get("skipped"):
                        await hub.broadcast("duplex_delta", info)
                elif msg.get("text"):
                    try:
                        payload = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        await ws.send_json({"event": "error", "detail": "Invalid JSON control frame"})
                        continue
                    kind = str(payload.get("type") or "")
                    if kind == "barge_in":
                        res = await duplex.barge_in(str(payload.get("reason") or "ws_barge_in"))
                        await ws.send_json({"event": "barge_in", "data": res})
                    elif kind == "ping":
                        await ws.send_json({"event": "pong", "data": duplex.status()})
        except WebSocketDisconnect:
            return
        except Exception:
            return

    return router
