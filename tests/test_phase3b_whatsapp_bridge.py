"""Tests for Phase 3B persistent WhatsApp Web bridge, tools, and endpoints."""

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from paradox.memory.store import MemoryStore
from paradox.server.app import create_app
from paradox.tools import build_default_registry


class _FakeWhatsAppBridge:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.sent: list[tuple[str, str]] = []

    async def get_status(self, *, connect_if_needed: bool = False):
        if self.connected:
            return {"state": "connected", "connected": True, "qr_data_url": None}
        return {"state": "qr_required", "connected": False, "qr_data_url": "data:image/png;base64,AAAA"}

    async def connect(self):
        return await self.get_status(connect_if_needed=True)

    async def close(self):
        self.connected = False

    async def search_contacts(self, query: str = "", limit: int = 10):
        if not self.connected:
            return {"ok": False, "error": "Not linked", "contacts": []}
        all_c = [
            {"name": "Amma", "preview": "Call me when free"},
            {"name": "Arun College", "preview": "Notes shared"},
        ]
        filtered = [c for c in all_c if not query or query.lower() in c["name"].lower()]
        return {"ok": True, "contacts": filtered[:limit], "query": query}

    async def read_chat(self, contact: str = "", limit: int = 10):
        if not contact:
            return {"ok": True, "mode": "recent_chats", "chats": [{"name": "Amma", "preview": "Reached?"}]}
        return {
            "ok": True,
            "mode": "chat_messages",
            "contact": "Amma",
            "messages": [{"from": "them", "text": "Reached home?"}, {"from": "me", "text": "On the way"}],
        }

    async def send_message(self, *, recipient: str, message: str, confirmed: bool = False):
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "recipient": "Amma",
                "confirmation_prompt": f"Send WhatsApp message to 'Amma': \"{message}\"?",
            }
        self.sent.append(("Amma", message))
        return {"ok": True, "recipient": "Amma", "message": message, "verified_in_chat": True}


def test_whatsapp_bridge_tools_and_confirmation_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("paradox.tools.whatsapp_tools.is_online", lambda: True)
    store = MemoryStore(db_path=tmp_path / "mem.db")
    bridge = _FakeWhatsAppBridge(connected=True)
    registry = build_default_registry(store, wa_bridge=bridge)

    st = asyncio.run(registry.execute("WHATSAPP_STATUS", {}))
    assert st.ok is True

    found = asyncio.run(registry.execute("WHATSAPP_FIND", {"contact": "Amma"}))
    assert found.ok is True
    assert found.data["source"] == "whatsapp_web"
    assert found.data["contacts"][0]["name"] == "Amma"

    msgs = asyncio.run(registry.execute("WHATSAPP_READ", {"contact": "Amma", "limit": 5}))
    assert msgs.ok is True
    assert len(msgs.data["messages"]) == 2

    # Gate before sending
    gated = asyncio.run(registry.execute("WHATSAPP_SEND", {"recipient": "Amma", "message": "Reached safely"}))
    assert gated.ok is False
    assert gated.requires_confirmation is True
    assert bridge.sent == []

    # Confirmed send
    sent = asyncio.run(
        registry.execute("WHATSAPP_SEND", {"recipient": "Amma", "message": "Reached safely"}, confirmed=True)
    )
    assert sent.ok is True
    assert sent.data["verified_in_chat"] is True
    assert bridge.sent == [("Amma", "Reached safely")]


def test_server_phase3b_whatsapp_endpoints(tmp_path: Path) -> None:
    fake_bridge = _FakeWhatsAppBridge(connected=False)
    app = create_app(
        db_path=tmp_path / "srv.db",
        settings_path=tmp_path / "settings.json",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        whatsapp_profile_dir=tmp_path / "wa_prof",
        wa_bridge=fake_bridge,  # type: ignore[arg-type]
        enable_telemetry_loop=False,
    )

    with TestClient(app) as client:
        h = client.get("/api/health").json()
        assert h["phase"] in {"3B", "4.0", "6.0", "7.0", "8.0"}
        assert h["tools_count"] >= 40
        names = {t["name"] for t in client.get("/api/tools").json()["tools"]}
        assert {"WHATSAPP_STATUS", "WHATSAPP_OPEN", "WHATSAPP_FIND", "WHATSAPP_READ", "WHATSAPP_SEND"}.issubset(names)

        # Disconnected / QR required state
        conn = client.post("/api/whatsapp/connect").json()
        assert conn["state"] == "qr_required"
        assert conn["qr_data_url"].startswith("data:image/png;base64,")

        # Memory fallback when not linked
        client.post("/api/memories", json={"category": "whatsapp_contacts", "key": "Dad", "value": "+919999999999"})
        mem_c = client.get("/api/whatsapp/contacts").json()
        assert mem_c["source"] == "memory_fallback"
        assert mem_c["contacts"][0]["name"] == "Dad"

        # Linked contacts
        fake_bridge.connected = True
        live_c = client.get("/api/whatsapp/contacts?q=Amma").json()
        assert live_c["contacts"][0]["name"] == "Amma"

        disc = client.post("/api/whatsapp/disconnect").json()
        assert disc["state"] == "disconnected"
