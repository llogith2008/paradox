"""Stage 3 verification tests: LAN Bearer auth, MCP client manager, and Mini-Dock v2."""

from __future__ import annotations

import asyncio
import json
import py_compile
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from paradox.mcp.client import MCPClientManager
from paradox.memory.store import MemoryStore
from paradox.server.app import create_app
from paradox.tools import build_default_registry


def test_stage3_lan_bearer_auth_middleware(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PARADOX_API_TOKEN", "secret-lan-token-123")
    monkeypatch.setenv("PARADOX_AUTH_ALLOW_LOCALHOST", "0")

    app = create_app(
        db_path=tmp_path / "auth.db",
        settings_path=tmp_path / "settings.json",
        env_path=tmp_path / ".env",
        plugins_dir=tmp_path / "plugins",
        blender_dir=tmp_path / "blender",
        calendar_ics_path=tmp_path / "calendar.ics",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        mcp_config_path=tmp_path / "mcp.json",
        enable_telemetry_loop=False,
    )

    with TestClient(app) as client:
        # /api/health stays accessible for monitoring
        assert client.get("/api/health").status_code == 200
        # Unauthenticated /api/tools is rejected
        assert client.get("/api/tools").status_code == 401
        # Valid Bearer token succeeds
        ok = client.get("/api/tools", headers={"Authorization": "Bearer secret-lan-token-123"})
        assert ok.status_code == 200


def test_stage3_mcp_client_stdio_registration_and_execution(tmp_path: Path) -> None:
    mcp_srv = tmp_path / "fake_mcp.py"
    mcp_srv.write_text(
        """import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    mid = req.get("id")
    m = req.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}), flush=True)
    elif m == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "ping_host", "description": "Ping test", "inputSchema": {"type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]}}]}}), flush=True)
    elif m == "tools/call":
        args = (req.get("params") or {}).get("arguments") or {}
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"pong:{args.get('host')}"}], "isError": False}}), flush=True)
""",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps({"mcpServers": {"net": {"command": sys.executable, "args": [str(mcp_srv)], "enabled": True}}}),
        encoding="utf-8",
    )

    store = MemoryStore(db_path=tmp_path / "mcp.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")
    mgr = MCPClientManager(config_path=cfg_path)

    async def _run():
        st = await mgr.connect_all(registry)
        assert st["servers"][0]["connected"] is True
        assert "MCP_NET_PING_HOST" in st["servers"][0]["tools"]
        res = await registry.execute("MCP_NET_PING_HOST", {"host": "1.1.1.1"})
        await mgr.close_all()
        return res

    res = asyncio.run(_run())
    assert res.ok is True
    assert "pong:1.1.1.1" in res.summary


def test_stage3_minidock_v2_compiles() -> None:
    tray_file = Path(__file__).resolve().parent.parent / "paradox" / "desktop" / "tray_applet.py"
    py_compile.compile(str(tray_file), doraise=True)
    src = tray_file.read_text(encoding="utf-8")
    assert "/api/chat/stream" in src
    assert "/api/tasks/confirm" in src
    assert "APPROVE" in src
