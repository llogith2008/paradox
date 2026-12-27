"""Model Context Protocol (MCP) JSON-RPC 2.0 client tools for PARADOX (stdio & HTTP)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

DEFAULT_MCP_CONFIG_PATH = Path.home() / ".paradox" / "mcp_servers.json"


def _load_mcp_servers(config_path: Path = DEFAULT_MCP_CONFIG_PATH) -> dict[str, dict[str, Any]]:
    if not config_path.is_file():
        return {}
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("mcpServers"), dict):
            return {str(k): v for k, v in raw["mcpServers"].items() if isinstance(v, dict)}
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def _save_mcp_servers(servers: dict[str, dict[str, Any]], config_path: Path = DEFAULT_MCP_CONFIG_PATH) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


async def _mcp_rpc_http(url: str, method: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    req_headers = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, json=payload, headers=req_headers)
        if resp.status_code != 200:
            return {"error": f"HTTP {resp.status_code}: {resp.text[:240]}"}
        data = resp.json()
        if "error" in data:
            return {"error": str(data["error"])}
        return {"result": data.get("result")}


async def _mcp_rpc_stdio(
    command: str,
    args: list[str],
    method: str,
    params: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    import os

    proc_env = os.environ.copy()
    if env:
        proc_env.update({str(k): str(v) for k, v in env.items()})
    proc = await asyncio.create_subprocess_exec(
        command,
        *[str(a) for a in args],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=proc_env,
    )
    try:
        init_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "paradox", "version": "1.0"}},
        }) + "\n"
        init_notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n"
        call_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}) + "\n"
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write((init_req + init_notif + call_req).encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        raw_out = await asyncio.wait_for(proc.stdout.read(), timeout=15.0)
        for line in raw_out.decode("utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == 2:
                if "error" in msg:
                    return {"error": str(msg["error"])}
                return {"result": msg.get("result")}
        return {"error": "No JSON-RPC response from stdio MCP server."}
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def _call_mcp(server_cfg: dict[str, Any], method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    if server_cfg.get("url"):
        return await _mcp_rpc_http(str(server_cfg["url"]), method, params, headers=server_cfg.get("headers"))
    if server_cfg.get("command"):
        return await _mcp_rpc_stdio(
            str(server_cfg["command"]),
            list(server_cfg.get("args") or []),
            method,
            params,
            env=server_cfg.get("env"),
        )
    return {"error": "Server config must define 'url' or 'command'."}


def register_mcp_tools(registry: ToolRegistry, *, config_path: Path = DEFAULT_MCP_CONFIG_PATH) -> None:
    """Register MCP server discovery, tool invocation, and resource reading tools."""

    def mcp_list_servers() -> ToolResult:
        servers = _load_mcp_servers(config_path)
        items = [
            {"name": name, "transport": "http" if cfg.get("url") else "stdio", "target": cfg.get("url") or cfg.get("command")}
            for name, cfg in servers.items()
        ]
        return ToolResult(
            ok=True,
            tool="MCP_LIST_SERVERS",
            summary=f"{len(items)} MCP server(s) configured.",
            data={"servers": items, "config_path": str(config_path)},
        )

    def mcp_add_server(name: str, command: str = "", args: list[str] | None = None, url: str = "") -> ToolResult:
        sname = (name or "").strip()
        if not sname or (not command.strip() and not url.strip()):
            return ToolResult(ok=False, tool="MCP_ADD_SERVER", summary="Provide 'name' and either 'url' or 'command'.", error="Invalid arguments")
        servers = _load_mcp_servers(config_path)
        entry: dict[str, Any] = {"url": url.strip()} if url.strip() else {"command": command.strip(), "args": list(args or [])}
        servers[sname] = entry
        _save_mcp_servers(servers, config_path)
        return ToolResult(ok=True, tool="MCP_ADD_SERVER", summary=f"Saved MCP server '{sname}'.", data={"name": sname, **entry})

    async def mcp_list_tools(server: str) -> ToolResult:
        cfg = _load_mcp_servers(config_path).get(server)
        if not cfg:
            return ToolResult(ok=False, tool="MCP_LIST_TOOLS", summary=f"MCP server '{server}' not configured.", error="Unknown server")
        res = await _call_mcp(cfg, "tools/list")
        if res.get("error"):
            return ToolResult(ok=False, tool="MCP_LIST_TOOLS", summary=res["error"], error=res["error"])
        tools = (res.get("result") or {}).get("tools") or []
        return ToolResult(ok=True, tool="MCP_LIST_TOOLS", summary=f"Server '{server}' exposes {len(tools)} tool(s).", data={"tools": tools})

    async def mcp_call_tool(server: str, tool_name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        cfg = _load_mcp_servers(config_path).get(server)
        if not cfg:
            return ToolResult(ok=False, tool="MCP_CALL_TOOL", summary=f"MCP server '{server}' not configured.", error="Unknown server")
        res = await _call_mcp(cfg, "tools/call", {"name": tool_name, "arguments": arguments or {}})
        if res.get("error"):
            return ToolResult(ok=False, tool="MCP_CALL_TOOL", summary=res["error"], error=res["error"])
        result_obj = res.get("result") or {}
        return ToolResult(ok=True, tool="MCP_CALL_TOOL", summary=f"MCP {server}.{tool_name} executed.", data=result_obj)

    async def mcp_list_resources(server: str) -> ToolResult:
        cfg = _load_mcp_servers(config_path).get(server)
        if not cfg:
            return ToolResult(ok=False, tool="MCP_LIST_RESOURCES", summary=f"MCP server '{server}' not configured.", error="Unknown server")
        res = await _call_mcp(cfg, "resources/list")
        if res.get("error"):
            return ToolResult(ok=False, tool="MCP_LIST_RESOURCES", summary=res["error"], error=res["error"])
        resources = (res.get("result") or {}).get("resources") or []
        return ToolResult(ok=True, tool="MCP_LIST_RESOURCES", summary=f"Server '{server}' lists {len(resources)} resource(s).", data={"resources": resources})

    async def mcp_read_resource(server: str, uri: str) -> ToolResult:
        cfg = _load_mcp_servers(config_path).get(server)
        if not cfg:
            return ToolResult(ok=False, tool="MCP_READ_RESOURCE", summary=f"MCP server '{server}' not configured.", error="Unknown server")
        res = await _call_mcp(cfg, "resources/read", {"uri": uri})
        if res.get("error"):
            return ToolResult(ok=False, tool="MCP_READ_RESOURCE", summary=res["error"], error=res["error"])
        return ToolResult(ok=True, tool="MCP_READ_RESOURCE", summary=f"Read MCP resource '{uri}'.", data=res.get("result") or {})

    registry.register(ToolSpec(name="MCP_LIST_SERVERS", category="mcp", description="List configured MCP servers", parameters={}, required_params=(), handler=mcp_list_servers))
    registry.register(ToolSpec(name="MCP_ADD_SERVER", category="mcp", description="Register a new HTTP or stdio MCP server in ~/.paradox/mcp_servers.json", parameters={"name": "server name", "command": "stdio executable", "args": "stdio args list", "url": "HTTP endpoint URL"}, required_params=("name",), handler=mcp_add_server))
    registry.register(ToolSpec(name="MCP_LIST_TOOLS", category="mcp", description="List available tools on a configured MCP server", parameters={"server": "MCP server name"}, required_params=("server",), handler=mcp_list_tools))
    registry.register(ToolSpec(name="MCP_CALL_TOOL", category="mcp", description="Call a tool exposed by a configured MCP server", parameters={"server": "MCP server name", "tool_name": "remote MCP tool name", "arguments": "JSON arguments dict"}, required_params=("server", "tool_name"), handler=mcp_call_tool))
    registry.register(ToolSpec(name="MCP_LIST_RESOURCES", category="mcp", description="List available resources from an MCP server", parameters={"server": "MCP server name"}, required_params=("server",), handler=mcp_list_resources))
    registry.register(ToolSpec(name="MCP_READ_RESOURCE", category="mcp", description="Read a resource URI from an MCP server", parameters={"server": "MCP server name", "uri": "resource URI"}, required_params=("server", "uri"), handler=mcp_read_resource))
