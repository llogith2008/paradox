"""Unified REST + MCP JSON-RPC gateway (/api/pc/*) for ANY InstaBox model or agent.

Lets any authenticated model or CLI agent running on InstaBox (Gemini, NVIDIA, Groq,
Apex Mind, Antigravity agy CLI, Claude Code, Codex, or custom scripts) control the
paired target PC's cursor, keyboard, screen, and persistent terminal over the same
E2EE pnp/1 session and tiered SafetyProbe policy.
"""

from __future__ import annotations

import base64
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from paradox.config import get_api_token
from paradox.server.auth import AuthStore
from paradox.server.node_bridge import NodeBridgeManager
from paradox.server.routers.auth import _client_ip, _is_loopback_host, _require_owner_auth
from paradox.tools.safety_probe import classify_terminal_command


class PcClickRequest(BaseModel):
    x: int = Field(..., ge=0, le=32_767)
    y: int = Field(..., ge=0, le=32_767)
    button: str = Field(default="left")
    double: bool = Field(default=False)
    fast: bool = Field(default=True)
    device_id: str | None = Field(default=None)


class PcMoveRequest(BaseModel):
    x: int = Field(..., ge=0, le=32_767)
    y: int = Field(..., ge=0, le=32_767)
    device_id: str | None = Field(default=None)


class PcTypeRequest(BaseModel):
    text: str = Field(..., max_length=16_384)
    paste_fast: bool = Field(default=False)
    device_id: str | None = Field(default=None)


class PcKeyRequest(BaseModel):
    keys: str = Field(..., min_length=1, max_length=128)
    repeat: int = Field(default=1, ge=1, le=25)
    device_id: str | None = Field(default=None)


class PcBatchRequest(BaseModel):
    steps: list[dict[str, Any]] = Field(..., min_length=1, max_length=32)
    stop_on_error: bool = Field(default=True)
    capture_after: bool = Field(default=False)
    device_id: str | None = Field(default=None)


class PcTerminalRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=16_384)
    session_id: str = Field(default="default", max_length=64)
    cwd: str = Field(default="", max_length=4096)
    shell: str = Field(default="", max_length=32)
    timeout_ms: int = Field(default=15_000, ge=500, le=180_000)
    confirmed: bool = Field(default=False)
    device_id: str | None = Field(default=None)


class PcTerminalCloseRequest(BaseModel):
    session_id: str = Field(default="default", max_length=64)
    device_id: str | None = Field(default=None)


_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "pc_status",
        "description": "Check connected paired target PC status, capabilities, and active device_id.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pc_screen",
        "description": "Capture current target PC screen (returns dimensions + base64 JPEG).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prefer_cached": {"type": "boolean", "default": True},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pc_click",
        "description": "Click at (x, y) on the paired target PC at full speed.",
        "inputSchema": {
            "type": "object",
            "required": ["x", "y"],
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "double": {"type": "boolean", "default": False},
                "fast": {"type": "boolean", "default": True},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pc_move",
        "description": "Move the target PC cursor to (x, y).",
        "inputSchema": {
            "type": "object",
            "required": ["x", "y"],
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "device_id": {"type": "string"}},
        },
    },
    {
        "name": "pc_type",
        "description": "Type text on the target PC (supports real newlines/tabs and paste_fast).",
        "inputSchema": {
            "type": "object",
            "required": ["text"],
            "properties": {
                "text": {"type": "string"},
                "paste_fast": {"type": "boolean", "default": False},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pc_key",
        "description": "Press a key or shortcut chord (e.g. 'ctrl+c', 'win+r', 'enter') on the target PC.",
        "inputSchema": {
            "type": "object",
            "required": ["keys"],
            "properties": {
                "keys": {"type": "string"},
                "repeat": {"type": "integer", "default": 1},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pc_batch",
        "description": "Execute up to 32 cursor/keyboard steps in one encrypted E2EE round-trip.",
        "inputSchema": {
            "type": "object",
            "required": ["steps"],
            "properties": {
                "steps": {"type": "array", "items": {"type": "object"}},
                "stop_on_error": {"type": "boolean", "default": True},
                "capture_after": {"type": "boolean", "default": False},
                "device_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pc_terminal",
        "description": "Run a command in a persistent working-directory-aware terminal on the paired target PC (tiered safety: read-only auto-runs, mutating requires confirmed=true, catastrophic blocked).",
        "inputSchema": {
            "type": "object",
            "required": ["command"],
            "properties": {
                "command": {"type": "string"},
                "session_id": {"type": "string", "default": "default"},
                "cwd": {"type": "string"},
                "shell": {"type": "string"},
                "timeout_ms": {"type": "integer", "default": 15000},
                "confirmed": {"type": "boolean", "default": False},
                "device_id": {"type": "string"},
            },
        },
    },
]


def build_pc_gateway_router(
    auth_store: AuthStore,
    node_bridge: NodeBridgeManager,
    *,
    is_authorized_fn: Any = None,
) -> APIRouter:
    """Create the authenticated /api/pc/* REST + MCP JSON-RPC gateway router."""
    router = APIRouter(prefix="/api/pc", tags=["pc-gateway"])

    def _check_auth(request: Request) -> None:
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

    async def _exec_terminal(req: PcTerminalRequest) -> dict[str, Any]:
        tier = classify_terminal_command(req.command)
        if tier == "blocked":
            return {
                "ok": False,
                "blocked": True,
                "tier": "blocked",
                "error": "Command blocked by SafetyProbe catastrophic policy.",
            }
        mode = os.environ.get("PARADOX_PC_TERMINAL_MODE", "tiered").strip().lower()
        needs_confirm = False
        if not req.confirmed:
            if mode == "confirm_all":
                needs_confirm = True
            elif mode == "trusted_session":
                needs_confirm = False
            else:
                needs_confirm = tier != "read_only"
        if needs_confirm:
            return {
                "ok": False,
                "requires_confirmation": True,
                "tier": tier,
                "error": "Mutating command requires confirmed=true in tiered mode.",
            }
        return await node_bridge.terminal_exec(
            req.command,
            session_id=req.session_id,
            cwd=req.cwd,
            shell=req.shell,
            timeout_ms=req.timeout_ms,
            device_id=req.device_id,
            confirmed=True,
        )

    @router.get("/status")
    async def pc_status(request: Request) -> dict[str, Any]:
        _check_auth(request)
        return {
            "ok": True,
            "default_target": node_bridge.default_target,
            "connected": node_bridge.is_remote_target_active(),
            "terminal_mode": os.environ.get("PARADOX_PC_TERMINAL_MODE", "tiered").strip().lower(),
            "nodes": node_bridge.list_sessions(),
        }

    @router.get("/screen")
    async def pc_screen(request: Request, prefer_cached: bool = True, device_id: str | None = None) -> dict[str, Any]:
        _check_auth(request)
        ok, raw, w, h, src, err = await node_bridge.screenshot_bytes(
            device_id=device_id,
            prefer_cached=prefer_cached,
            max_age_sec=0.8,
        )
        if not ok:
            raise HTTPException(status_code=502, detail=err or "Remote screenshot failed.")
        return {
            "ok": True,
            "width": w,
            "height": h,
            "source": src,
            "jpeg_len": len(raw),
            "jpeg_b64": base64.b64encode(raw).decode("ascii"),
        }

    @router.post("/click")
    async def pc_click(req: PcClickRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        return await node_bridge.call_tool(
            req.device_id,
            "click",
            {"x": req.x, "y": req.y, "button": req.button, "double": req.double, "fast": req.fast},
            confirmed=True,
        )

    @router.post("/move")
    async def pc_move(req: PcMoveRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        return await node_bridge.call_tool(req.device_id, "move_mouse", {"x": req.x, "y": req.y}, confirmed=True)

    @router.post("/type")
    async def pc_type(req: PcTypeRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        use_paste = req.paste_fast or (len(req.text) >= 128 and "\n" in req.text)
        return await node_bridge.call_tool(
            req.device_id,
            "type_text",
            {"text": req.text, "paste_fast": use_paste},
            confirmed=True,
        )

    @router.post("/key")
    async def pc_key(req: PcKeyRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        return await node_bridge.call_tool(
            req.device_id,
            "press_key",
            {"keys": req.keys, "repeat": req.repeat},
            confirmed=True,
        )

    @router.post("/batch")
    async def pc_batch(req: PcBatchRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        return await node_bridge.call_batch(
            req.steps,
            device_id=req.device_id,
            stop_on_error=req.stop_on_error,
            capture_after=req.capture_after,
        )

    @router.post("/terminal")
    async def pc_terminal(req: PcTerminalRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        return await _exec_terminal(req)

    @router.get("/terminal/sessions")
    async def pc_terminal_sessions(request: Request, device_id: str | None = None) -> dict[str, Any]:
        _check_auth(request)
        return await node_bridge.call_tool(device_id, "terminal_list", {}, confirmed=True)

    @router.post("/terminal/close")
    async def pc_terminal_close(req: PcTerminalCloseRequest, request: Request) -> dict[str, Any]:
        _check_auth(request)
        return await node_bridge.call_tool(req.device_id, "terminal_close", {"session_id": req.session_id}, confirmed=True)

    @router.post("/mcp")
    async def pc_mcp_rpc(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        """Minimal MCP JSON-RPC 2.0 endpoint so any CLI/LLM agent on InstaBox can control the paired PC."""
        _check_auth(request)
        rpc_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "paradox-pc-gateway", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": _MCP_TOOLS}}
        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                if tool_name == "pc_status":
                    out = {
                        "ok": True,
                        "default_target": node_bridge.default_target,
                        "connected": node_bridge.is_remote_target_active(),
                        "nodes": node_bridge.list_sessions(),
                    }
                elif tool_name == "pc_screen":
                    ok, raw, w, h, src, err = await node_bridge.screenshot_bytes(
                        device_id=args.get("device_id"),
                        prefer_cached=bool(args.get("prefer_cached", True)),
                        max_age_sec=0.8,
                    )
                    out = (
                        {"ok": True, "width": w, "height": h, "source": src, "jpeg_b64": base64.b64encode(raw).decode("ascii")}
                        if ok
                        else {"ok": False, "error": err or "Remote screenshot failed."}
                    )
                elif tool_name == "pc_click":
                    r = PcClickRequest(**args)
                    out = await node_bridge.call_tool(
                        r.device_id,
                        "click",
                        {"x": r.x, "y": r.y, "button": r.button, "double": r.double, "fast": r.fast},
                        confirmed=True,
                    )
                elif tool_name == "pc_move":
                    r = PcMoveRequest(**args)
                    out = await node_bridge.call_tool(r.device_id, "move_mouse", {"x": r.x, "y": r.y}, confirmed=True)
                elif tool_name == "pc_type":
                    r = PcTypeRequest(**args)
                    out = await node_bridge.call_tool(
                        r.device_id,
                        "type_text",
                        {"text": r.text, "paste_fast": r.paste_fast or (len(r.text) >= 128 and "\n" in r.text)},
                        confirmed=True,
                    )
                elif tool_name == "pc_key":
                    r = PcKeyRequest(**args)
                    out = await node_bridge.call_tool(
                        r.device_id, "press_key", {"keys": r.keys, "repeat": r.repeat}, confirmed=True
                    )
                elif tool_name == "pc_batch":
                    r = PcBatchRequest(**args)
                    out = await node_bridge.call_batch(
                        r.steps, device_id=r.device_id, stop_on_error=r.stop_on_error, capture_after=r.capture_after
                    )
                elif tool_name == "pc_terminal":
                    r = PcTerminalRequest(**args)
                    out = await _exec_terminal(r)
                else:
                    return {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            import json as _json

            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": _json.dumps(out, ensure_ascii=False)}],
                    "isError": not bool(out.get("ok", False)),
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32601, "message": f"Unsupported MCP method: {method}"},
        }

    return router
