"""Tests for Phase 2 full-duplex runtime, binary WS, HybridGrounder, and ObservationSpine."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from paradox.memory.folding import ObservationSpine
from paradox.runtime import DuplexRuntime
from paradox.server.app import create_app
from paradox.vision.grounding import HybridGrounder


def _make_png(color: tuple[int, int, int], text: str = "", rect: tuple[int, int, int, int] | None = None) -> bytes:
    img = Image.new("RGB", (320, 120), color)
    draw = ImageDraw.Draw(img)
    if rect is not None:
        draw.rectangle(rect, fill=(240, 240, 240))
    if text:
        draw.text((40, 45), text, fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_observation_spine_folding_and_recall() -> None:
    spine = ObservationSpine(active_window=3, max_archive=20)
    for i in range(6):
        spine.record(
            dhash=f"{i:016x}",
            change_ratio=0.25,
            roi_box=(0, 0, 100, 100),
            ocr_digest=f"window screen item {i} {'terminal error' if i == 1 else 'editor'}",
            reason="roi_delta",
        )
    st = spine.stats()
    assert st["active_count"] == 3
    assert st["folded_count"] == 3
    assert st["total_recorded"] == 6

    recalled = spine.recall("terminal error")
    assert recalled and recalled[0]["id"] == 2

    by_hash = spine.recall(dhash=f"{1:016x}", limit=2)
    assert by_hash and by_hash[0]["id"] == 2


def test_hybrid_grounder_tier_escalation() -> None:
    async def _atspi_hit(_app: str, target: str):
        if target == "Save":
            return {"found": True, "x": 100, "y": 40, "bbox": [80, 30, 120, 50], "label": "Save"}
        return None

    async def _vlm_hit(target: str, _img: bytes):
        return {"found": True, "x": 222, "y": 88, "label": target}

    g = HybridGrounder(atspi_lookup=_atspi_hit, vlm_lookup=_vlm_hit)

    # Tier 0: AT-SPI2 hit
    r0 = asyncio.run(g.locate("Save", image_bytes=_make_png((255, 255, 255))))
    assert r0.found and r0.tier == "atspi" and (r0.x, r0.y) == (100, 40)

    # Tier 1: Local Tesseract OCR hit (zero LLM tokens)
    r1 = asyncio.run(g.locate("PARADOX", image_bytes=_make_png((255, 255, 255), text="PARADOX")))
    assert r1.found and r1.tier == "ocr" and r1.bbox is not None

    # Tier 2: VLM fallback when AT-SPI2 and OCR miss
    r2 = asyncio.run(g.locate("gear_icon", image_bytes=_make_png((20, 20, 20))))
    assert r2.found and r2.tier == "vlm" and (r2.x, r2.y) == (222, 88)

    st = g.stats()
    assert st["hits"]["atspi"] == 1
    assert st["hits"]["ocr"] == 1
    assert st["hits"]["vlm"] == 1
    assert st["zero_token_rate"] > 0.6


def test_duplex_runtime_perception_queue_and_barge_in() -> None:
    async def _run() -> None:
        interrupted: list[str] = []
        executed: list[str] = []
        duplex = DuplexRuntime()
        duplex.register_interrupt_hook(lambda reason: interrupted.append(reason))

        base = _make_png((10, 10, 10))
        changed = _make_png((10, 10, 10), rect=(20, 20, 200, 90))
        seq = iter([base, base, changed])

        await duplex.start(lambda: next(seq, changed), fps=10.0)
        await asyncio.sleep(0.28)
        assert duplex.status()["running"] is True
        assert duplex.status()["frames_ingested"] >= 2

        async def _slow_action() -> None:
            await asyncio.sleep(0.15)
            executed.append("first")

        await duplex.enqueue_action("slow", _slow_action)
        await duplex.enqueue_action("queued", _slow_action)
        bi = await duplex.barge_in("voice_stop")
        assert bi["ok"] is True
        assert bi["barge_in_latency_ms"] < 150.0
        assert interrupted == ["voice_stop"]

        await duplex.stop()
        assert duplex.status()["running"] is False

    asyncio.run(_run())


def test_duplex_api_and_binary_websocket_stream(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "duplex.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )
    with TestClient(app) as client:
        st = client.get("/api/duplex/status")
        assert st.status_code == 200
        assert "grounding_stats" in st.json()

        bi = client.post("/api/duplex/barge-in", json={"reason": "hotkey_esc"})
        assert bi.status_code == 200
        assert bi.json()["ok"] is True
        assert bi.json()["barge_in_latency_ms"] < 150.0

        f1 = _make_png((20, 20, 20))
        f2 = _make_png((20, 20, 20), rect=(50, 20, 250, 100))
        with client.websocket_connect("/ws/stream") as ws:
            ws.send_bytes(f1)
            msg1 = ws.receive_json()
            assert msg1["event"] == "frame_delta"
            assert msg1["data"]["reason"] == "keyframe"

            ws.send_bytes(f1)
            msg2 = ws.receive_json()
            assert msg2["data"]["skipped"] is True

            ws.send_bytes(f2)
            msg3 = ws.receive_json()
            assert msg3["data"]["changed"] is True

            ws.send_json({"type": "barge_in", "reason": "ws_test"})
            msg4 = ws.receive_json()
            assert msg4["event"] == "barge_in"
            assert msg4["data"]["ok"] is True

        rec = client.get("/api/duplex/spine/recall?limit=3")
        assert rec.status_code == 200
        assert rec.json()["stats"]["total_recorded"] >= 2
