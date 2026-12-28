"""Tests for Phase 3 remote FlashCUA worker and grounding specialist adapters."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from paradox.ai.flashcua_adapter import FlashCUAWorker, FlashCUAWorkerConfig
from paradox.planner.ril import StreamingRILEvent
from paradox.server.app import create_app
from paradox.vision.specialist_grounder import SpecialistGrounder


def _make_png(w: int = 200, h: int = 120) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 40, 50)).save(buf, format="PNG")
    return buf.getvalue()


def test_flashcua_worker_unconfigured_graceful() -> None:
    worker = FlashCUAWorker(FlashCUAWorkerConfig(base_url=""))
    assert worker.is_configured() is False
    h = asyncio.run(worker.check_health())
    assert h["ok"] is False and h["configured"] is False
    res = asyncio.run(worker.step(frame_bytes=_make_png(), instruction="click play"))
    assert res["ok"] is False and res["configured"] is False


def test_flashcua_worker_streaming_ril_and_roi() -> None:
    sse_chunks = [
        b'data: {"choices":[{"delta":{"content":"\xc2\xabclick "}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"512,340\xc2\xbb"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    captured_req: dict[str, object] = {}

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen4-35b-a3b"}]})
        captured_req["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"".join(sse_chunks),
        )

    transport = httpx.MockTransport(_handler)
    cfg = FlashCUAWorkerConfig(base_url="https://flashcua.test", api_key="tok", model="qwen4-35b-a3b")
    worker = FlashCUAWorker(cfg, transport=transport)
    events: list[StreamingRILEvent] = []

    async def _on_ev(ev: StreamingRILEvent) -> None:
        events.append(ev)

    async def _run():
        health = await worker.check_health()
        assert health["ok"] is True and "qwen4-35b-a3b" in health["models"]
        res = await worker.step(
            frame_bytes=_make_png(400, 300),
            instruction="click the submit button",
            roi_box=(50, 40, 250, 180),
            delta_t_ms=120,
            on_ril_event=_on_ev,
        )
        await worker.aclose()
        return res

    res = asyncio.run(_run())
    assert res["ok"] is True
    assert res["roi_used"] is True
    assert res["actions"][0]["tool"] == "CLICK_SCREEN"
    assert res["actions"][0]["args"] == {"x": 512, "y": 340, "button": "left"}
    assert any(e.kind == "action" for e in events)
    prompt_text = captured_req["body"]["messages"][0]["content"][0]["text"]  # type: ignore[index]
    assert "[Δt=120ms]" in prompt_text
    assert worker.status()["total_actions"] == 1


def test_specialist_grounder_parses_coordinates_and_json() -> None:
    async def _handler_csv(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "(312, 480)"}}]},
        )

    sg = SpecialistGrounder(
        base_url="https://grounder.test",
        model="ui-tars-7b",
        transport=httpx.MockTransport(_handler_csv),
    )
    hit = asyncio.run(sg.locate("Play icon", _make_png()))
    assert hit is not None and hit["found"] is True and (hit["x"], hit["y"]) == (312, 480)
    assert sg.status()["hits"] == 1

    async def _handler_direct(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"found": True, "x": 64, "y": 96, "confidence": 0.94})

    sg2 = SpecialistGrounder(base_url="https://grounder.test", transport=httpx.MockTransport(_handler_direct))
    hit2 = asyncio.run(sg2.locate("Settings", _make_png()))
    assert hit2 is not None and (hit2["x"], hit2["y"]) == (64, 96)


def test_flashcua_api_routes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("FLASHCUA_BASE_URL", raising=False)
    monkeypatch.delenv("GROUNDING_BASE_URL", raising=False)
    app = create_app(
        db_path=tmp_path / "fc.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )
    with TestClient(app) as client:
        st = client.get("/api/flashcua/status")
        assert st.status_code == 200
        body = st.json()
        assert body["worker"]["configured"] is False
        assert body["specialist_grounder"]["configured"] is False

        probe = client.post("/api/flashcua/probe")
        assert probe.status_code == 200
        assert probe.json()["configured"] is False

        step = client.post("/api/flashcua/step", json={"instruction": "click ok"})
        assert step.status_code == 503
