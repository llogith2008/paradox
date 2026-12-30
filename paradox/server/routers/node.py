"""Node status/control routes and encrypted pnp/1 WebSocket endpoint (/ws/node)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from paradox.config import get_api_token
from paradox.server.auth import AuthStore
from paradox.server.node_bridge import NodeBridgeManager
from paradox.server.node_crypto import NonceReplayCache, PnpProtocolError, ServerHandshake
from paradox.server.routers.auth import _client_ip, _is_loopback_host, _require_owner_auth

logger = logging.getLogger(__name__)
HANDSHAKE_TIMEOUT_SEC = 10.0
MAX_CLIENT_HELLO_BYTES = 16 * 1024
TOUCH_DEBOUNCE_SEC = 15.0


class NodeTargetRequest(BaseModel):
    target: str = Field(..., min_length=1, max_length=128)


class NodeBargeInRequest(BaseModel):
    reason: str = Field(default="user_interrupt", max_length=120)


def build_node_router(
    auth_store: AuthStore,
    node_bridge: NodeBridgeManager,
    *,
    nonce_cache: NonceReplayCache | None = None,
    is_authorized_fn: Any = None,
) -> APIRouter:
    router = APIRouter(tags=["nodes"])
    handshake = ServerHandshake(
        host_identity=auth_store.host_identity,
        nonce_cache=nonce_cache if nonce_cache is not None else NonceReplayCache(),
    )

    def _check_node_auth(request: Request) -> None:
        if is_authorized_fn is not None:
            client_host = request.client.host if request.client else None
            ok, _ = is_authorized_fn(
                request.headers,
                request.query_params,
                request.cookies,
                client_host,
                path=request.url.path,
            )
            if not ok:
                raise HTTPException(status_code=401, detail="Authentication required.")
            return
        if auth_store.is_bootstrapped() or get_api_token():
            _require_owner_auth(request, auth_store)
            return
        ip = _client_ip(request)
        if not _is_loopback_host(ip) and os.environ.get("PARADOX_ALLOW_REMOTE_UNAUTH", "0").strip() != "1":
            raise HTTPException(status_code=401, detail="Authentication required.")

    @router.get("/api/nodes")
    async def list_nodes(request: Request) -> dict[str, Any]:
        _check_node_auth(request)
        return {
            "default_target": node_bridge.default_target,
            "nodes": node_bridge.list_sessions(),
        }

    @router.post("/api/nodes/target")
    async def set_node_target(req: NodeTargetRequest, request: Request) -> dict[str, Any]:
        _check_node_auth(request)
        try:
            return node_bridge.set_target(req.target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/nodes/{device_id}/barge-in")
    async def node_barge_in(
        device_id: str,
        request: Request,
        req: NodeBargeInRequest | None = None,
    ) -> dict[str, Any]:
        _check_node_auth(request)
        reason = req.reason if req is not None else "user_interrupt"
        return await node_bridge.barge_in(device_id=device_id, reason=reason)

    @router.websocket("/ws/node")
    async def node_ws(ws: WebSocket) -> None:
        """Mutual Ed25519 + X25519 + ChaCha20-Poly1305 (pnp/1) WebSocket bridge."""
        await ws.accept()
        device_id: str | None = None
        session_id: str | None = None
        try:
            # Step 1: Receive ClientHello JSON text frame within timeout
            try:
                first = await asyncio.wait_for(ws.receive(), timeout=HANDSHAKE_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                await ws.close(code=4403)
                return

            if first.get("type") == "websocket.disconnect":
                return
            text = first.get("text")
            if not text or len(text) > MAX_CLIENT_HELLO_BYTES or len(text.encode("utf-8")) > MAX_CLIENT_HELLO_BYTES:
                await ws.close(code=4403)
                return
            try:
                hello = json.loads(text)
            except json.JSONDecodeError:
                await ws.close(code=4403)
                return
            if not isinstance(hello, dict):
                await ws.close(code=4403)
                return

            device_id = str(hello.get("device_id") or "").strip()
            if not device_id:
                await ws.close(code=4401)
                return
            device = auth_store.get_device(device_id)
            if device is None or device.get("revoked"):
                await ws.close(code=4401)
                return

            try:
                server_hello, cipher, session_id = handshake.process_client_hello(
                    hello,
                    str(device["ed25519_pub_b64"]),
                )
            except PnpProtocolError as exc:
                logger.warning("pnp/1 handshake rejected for device %s: %s", device_id, exc)
                await ws.close(code=4403)
                return

            # Step 2: Send ServerHello, register encrypted session, and re-check revocation (TOCTOU guard)
            await ws.send_text(json.dumps(server_hello, separators=(",", ":")))
            session = node_bridge.register_session(device_id, session_id, cipher, ws)
            latest_device = auth_store.get_device(device_id)
            if latest_device is None or latest_device.get("revoked"):
                await node_bridge.revoke_disconnect(device_id)
                return
            auth_store.touch_device_seen(device_id)
            last_touch_mono = time.monotonic()

            # Step 3: Binary encrypted frames ONLY post-handshake
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                raw = msg.get("bytes")
                if raw is None:
                    # Reject any unencrypted text frame after handshake completion.
                    logger.warning("Unencrypted text frame rejected on /ws/node for device %s", device_id)
                    await ws.close(code=4403)
                    return
                try:
                    await node_bridge.handle_encrypted_packet(session, raw)
                except PnpProtocolError as exc:
                    logger.warning("pnp/1 frame rejected for device %s: %s", device_id, exc)
                    await ws.close(code=4403)
                    return
                now_mono = time.monotonic()
                if (now_mono - last_touch_mono) >= TOUCH_DEBOUNCE_SEC:
                    auth_store.touch_device_seen(device_id)
                    last_touch_mono = now_mono
        except WebSocketDisconnect:
            return
        except Exception as exc:
            logger.debug("WebSocket /ws/node error: %s", exc)
            try:
                await ws.close(code=1011)
            except Exception:
                pass
        finally:
            if device_id:
                node_bridge.unregister_session(device_id, session_id=session_id)

    return router
