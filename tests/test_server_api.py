"""End-to-end FastAPI server tests using TestClient."""

from pathlib import Path
from fastapi.testclient import TestClient

from paradox.ai.base import ModelResponse
from paradox.server.app import create_app


def test_server_endpoints_and_memory_chat(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "test.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )

    # Stub router.generate so unit test stays deterministic & offline-safe
    async def _fake_generate(*, system_prompt, messages, temperature=None):
        return ModelResponse(
            text="Naan nalla irukken! Solunga.",
            provider="gemini",
            model="gemini-3.1-flash-lite",
            latency_ms=110,
        )

    app.state.paradox["router"].generate = _fake_generate

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        health = client.get("/api/health").json()
        assert health["status"] == "online"

        # Models + hot-swap
        models = client.get("/api/models").json()
        assert len(models["models"]) >= 5
        sel = client.post(
            "/api/models/select",
            json={"provider": "nvidia", "model": "nvidia/nemotron-3.5-bolt-e4b", "target": "primary"},
        )
        assert sel.status_code == 200
        assert sel.json()["primary"]["provider"] == "nvidia"

        # Memory CRUD + secret rejection
        bad_mem = client.post(
            "/api/memories",
            json={"category": "user_info", "key": "api_key", "value": "secret123"},
        )
        assert bad_mem.status_code == 400

        good_mem = client.post(
            "/api/memories",
            json={"category": "user_info", "key": "name", "value": "Logith"},
        )
        assert good_mem.status_code == 200
        mem_id = good_mem.json()["memory"]["id"]

        # Chat turn
        chat_res = client.post("/api/chat", json={"message": "Epdi irukka Paradox?", "source": "text"})
        assert chat_res.status_code == 200
        payload = chat_res.json()
        assert payload["language"] == "tanglish"
        assert "Naan nalla irukken" in payload["assistant_message"]["content"]

        # History present & clearable
        hist = client.get("/api/history").json()
        assert len(hist["messages"]) == 2
        cleared = client.delete("/api/history").json()
        assert cleared["deleted"] == 2

        # Stop voice endpoint
        stop_res = client.post("/api/voice/stop").json()
        assert stop_res["ok"] is True

        # Delete memory
        assert client.delete(f"/api/memories/{mem_id}").status_code == 200
