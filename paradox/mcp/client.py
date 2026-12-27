"""Lightweight JSON-RPC 2.0 MCP client (stdio + Streamable HTTP) for ToolRegistry."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from paradox.config import DATA_DIR
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

MCP_CONFIG_PATH = DATA_DIR / "mcp_servers.json"


@dataclass
class MCPServerConfig:
    """Configuration for one external MCP server."""

    name: str
    transport: str = "stdio"  # "stdio" | "http"
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    confirm_all: bool = False
    confirm_tools: list[str] = field(default_factory=list)


class _StdioMCPSession:
    """Minimal async JSON-RPC 2.0 over stdio transport for MCP."""

    def __init__(self, cfg: MCPServerConfig) -> None:
        self.cfg = cfg
        self.proc: asyncio.subprocess.Process | None = None
        self._req_id = 0
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        env = dict(os.environ)
        env.update(self.cfg.env)
        self.proc = await asyncio.create_subprocess_exec(
            self.cfg.command,
            *self.cfg.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        await self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "paradox-linux", "version": "1.0.0"},
            },
        )
        await self._notify("notifications/initialized", {})

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            return
        msg = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self.proc.stdin.write(msg.encode("utf-8"))
        await self.proc.stdin.drain()

    async def _rpc(self, method: str, params: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        if self.proc is None or self.proc.stdin is None or self.proc.stdout is None:
            raise RuntimeError("MCP stdio process not connected.")
        async with self._lock:
            self._req_id += 1
            rid = self._req_id
            payload = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"
            self.proc.stdin.write(payload.encode("utf-8"))
            await self.proc.stdin.drain()
            while True:
                raw = await asyncio.wait_for(self.proc.stdout.readline(), timeout=timeout)
                if not raw:
                    raise RuntimeError("MCP server closed stdout.")
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                msg = json.loads(line)
                if msg.get("id") == rid:
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"]))
                    return dict(msg.get("result") or {})

    async def list_tools(self) -> list[dict[str, Any]]:
        res = await self._rpc("tools/list", {})
        return list(res.get("tools") or [])

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout=45.0)

    async def close(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except Exception:
                self.proc.kill()
        self.proc = None


class _HTTPMCPSession:
    """JSON-RPC 2.0 over Streamable HTTP POST for remote/local HTTP MCP servers."""

    def __init__(self, cfg: MCPServerConfig) -> None:
        self.cfg = cfg
        self._client = httpx.AsyncClient(timeout=30.0)
        self._req_id = 0

    async def connect(self) -> None:
        await self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "paradox-linux", "version": "1.0.0"},
            },
        )

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._req_id += 1
        headers = {"Content-Type": "application/json", **self.cfg.headers}
        resp = await self._client.post(
            self.cfg.url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params},
        )
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(str(data["error"]))
        return dict(data.get("result") or {})

    async def list_tools(self) -> list[dict[str, Any]]:
        res = await self._rpc("tools/list", {})
        return list(res.get("tools") or [])

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._rpc("tools/call", {"name": name, "arguments": arguments})

    async def close(self) -> None:
        await self._client.aclose()


class MCPClientManager:
    """Manages external MCP server connections and registers discovered tools into ToolRegistry."""

    def __init__(self, config_path: Path = MCP_CONFIG_PATH) -> None:
        self.config_path = Path(config_path)
        self._configs: dict[str, MCPServerConfig] = {}
        self._sessions: dict[str, _StdioMCPSession | _HTTPMCPSession] = {}
        self._server_tools: dict[str, list[str]] = {}
        self._errors: dict[str, str] = {}

    def load_configs(self) -> list[MCPServerConfig]:
        self._configs.clear()
        if not self.config_path.is_file():
            return []
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        servers = raw.get("mcpServers") if isinstance(raw, dict) else {}
        if not isinstance(servers, dict):
            return []
        out: list[MCPServerConfig] = []
        for name, item in servers.items():
            if not isinstance(item, dict):
                continue
            cfg = MCPServerConfig(
                name=str(name),
                transport="http" if item.get("url") else "stdio",
                command=str(item.get("command") or ""),
                args=[str(a) for a in (item.get("args") or [])],
                env={str(k): str(v) for k, v in (item.get("env") or {}).items()},
                url=str(item.get("url") or ""),
                headers={str(k): str(v) for k, v in (item.get("headers") or {}).items()},
                enabled=bool(item.get("enabled", True)),
                confirm_all=bool(item.get("confirm_all", False)),
                confirm_tools=[str(t).lower() for t in (item.get("confirm_tools") or [])],
            )
            self._configs[cfg.name] = cfg
            out.append(cfg)
        return out

    async def connect_all(self, registry: ToolRegistry) -> dict[str, Any]:
        configs = self.load_configs()
        for cfg in configs:
            if cfg.enabled:
                await self.connect_server(cfg.name, registry)
        return self.status()

    async def connect_server(self, name: str, registry: ToolRegistry) -> dict[str, Any]:
        if name not in self._configs:
            self.load_configs()
        cfg = self._configs.get(name)
        if cfg is None:
            return {"ok": False, "error": f"MCP server '{name}' not configured."}

        old = self._sessions.pop(name, None)
        if old is not None:
            await old.close()

        sess: _StdioMCPSession | _HTTPMCPSession = (
            _HTTPMCPSession(cfg) if cfg.transport == "http" else _StdioMCPSession(cfg)
        )
        try:
            await sess.connect()
            remote_tools = await sess.list_tools()
            self._sessions[name] = sess
            self._errors.pop(name, None)
            registered: list[str] = []
            srv_slug = re.sub(r"[^A-Z0-9]+", "_", cfg.name.upper()).strip("_") or "EXT"
            for rt in remote_tools:
                rname = str(rt.get("name") or "").strip()
                if not rname:
                    continue
                t_slug = re.sub(r"[^A-Z0-9]+", "_", rname.upper()).strip("_")
                tool_name = f"MCP_{srv_slug}_{t_slug}"
                schema = rt.get("inputSchema") or {"type": "object", "properties": {}}
                props = schema.get("properties") or {}
                param_desc = {str(k): str((v or {}).get("description") or (v or {}).get("type") or "value") for k, v in props.items()}
                req_params = tuple(str(r) for r in (schema.get("required") or ()))
                needs_confirm = cfg.confirm_all or rname.lower() in cfg.confirm_tools

                def _make_handler(s_name: str, remote_name: str, reg_name: str, confirm_gate: bool):
                    async def _handler(_confirmed: bool = False, **kwargs: Any) -> ToolResult:
                        if confirm_gate and not _confirmed:
                            return ToolResult(
                                ok=False,
                                tool=reg_name,
                                summary=f"Confirmation required before running MCP tool '{remote_name}' on '{s_name}'.",
                                requires_confirmation=True,
                                confirmation_prompt=f"Run external MCP tool '{remote_name}' on '{s_name}'?",
                                data={"server": s_name, "tool": remote_name, "args": kwargs},
                            )
                        active_sess = self._sessions.get(s_name)
                        if active_sess is None:
                            return ToolResult(ok=False, tool=reg_name, summary=f"MCP server '{s_name}' is disconnected.", error="Disconnected")
                        try:
                            out = await active_sess.call_tool(remote_name, kwargs)
                            blocks = out.get("content") or []
                            text_parts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("text")]
                            summary = "\n".join(text_parts).strip() or json.dumps(out, default=str)[:400]
                            return ToolResult(ok=not bool(out.get("isError")), tool=reg_name, summary=summary[:1200], data=out)
                        except Exception as exc:
                            return ToolResult(ok=False, tool=reg_name, summary=f"MCP call failed: {exc}", error=str(exc))

                    return _handler

                registry.register(
                    ToolSpec(
                        name=tool_name,
                        category="mcp",
                        description=f"[MCP:{cfg.name}] {rt.get('description') or rname}",
                        parameters=param_desc,
                        required_params=req_params,
                        requires_confirmation=needs_confirm,
                        json_schema=schema,
                        handler=_make_handler(cfg.name, rname, tool_name, needs_confirm),
                    )
                )
                registered.append(tool_name)
            self._server_tools[name] = registered
            return {"ok": True, "server": name, "tools": registered}
        except Exception as exc:
            await sess.close()
            self._errors[name] = str(exc)
            return {"ok": False, "server": name, "error": str(exc)}

    def status(self) -> dict[str, Any]:
        return {
            "config_path": str(self.config_path),
            "servers": [
                {
                    "name": name,
                    "transport": cfg.transport,
                    "enabled": cfg.enabled,
                    "connected": name in self._sessions,
                    "tools": self._server_tools.get(name, []),
                    "error": self._errors.get(name),
                }
                for name, cfg in self._configs.items()
            ],
        }

    async def close_all(self) -> None:
        for sess in list(self._sessions.values()):
            await sess.close()
        self._sessions.clear()
