"""Tests for PARADOX v2 architecture: Skydive efficiency, DAG orchestrator, bug fixes, and new APIs."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from paradox.ai.base import ModelResponse
from paradox.ai.circuit_breaker import ProviderHealthTracker
from paradox.memory.folding import ContextFolder
from paradox.orchestrator import MultiAgentOrchestrator, RunBudget, WorkerSpec, plan_waves
from paradox.planner.engine import parse_plan_from_response
from paradox.server.app import create_app
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.vision.frame_delta import FrameDeltaStream, crop_roi_bytes


def _png(color: str = "#101820", box: tuple[int, int, int, int] | None = None, box_color: str = "#3b82f6") -> bytes:
    img = Image.new("RGB", (320, 180), color)
    if box is not None:
        ImageDraw.Draw(img).rectangle(list(box), fill=box_color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_frame_delta_skips_static_and_detects_roi() -> None:
    stream = FrameDeltaStream(keyframe_interval_sec=60.0)
    f0 = _png()
    f1 = _png()
    f2 = _png(box=(80, 50, 150, 110))

    d0 = stream.ingest(f0, timestamp=1.0)
    d1 = stream.ingest(f1, timestamp=2.0)
    d2 = stream.ingest(f2, timestamp=3.0)

    assert d0.reason == "keyframe" and d0.changed
    assert d1.skipped and not d1.changed
    assert d2.changed and d2.roi_box is not None
    roi_bytes = crop_roi_bytes(f2, d2.roi_box)
    assert len(roi_bytes) > 100
    assert stream.stats()["frames_skipped"] == 1


def test_context_folder_compresses_and_keeps_anchors() -> None:
    folder = ContextFolder(keep_recent_turns=4, max_total_chars=1800, max_summary_chars=900)
    turns = [
        {"id": 1, "role": "user", "content": "Check /data/app/server.py error timeout 503 " + ("detail " * 120)},
        {"id": 2, "role": "assistant", "content": "Looked at https://example.com/docs " + ("notes " * 120)},
        *[{"id": i, "role": "user" if i % 2 else "assistant", "content": f"msg {i} " + ("word " * 60)} for i in range(3, 16)],
    ]
    folded = folder.fold(turns)
    assert folded.folded_count == 11
    assert len(folded.messages) == 4
    assert folded.folded_chars < folded.original_chars * 0.55
    assert "/data/app/server.py" in folded.folded_summary
    assert "error" in folded.folded_summary.lower()


def test_provider_circuit_breaker_ranks_healthy_first() -> None:
    tracker = ProviderHealthTracker(failure_threshold=2, base_cooldown_sec=30.0)
    tracker.record_success("gemini", "flash", 400.0, now=1.0)
    tracker.record_success("gemini", "flash", 200.0, now=2.0)
    assert tracker.snapshot(now=2.0)["gemini/flash"]["ewma_latency_ms"] < 400.0

    tracker.record_failure("gemini", "flash", status_code=503, now=5.0)
    assert tracker.is_available("gemini", "flash", now=6.0)
    tracker.record_failure("gemini", "flash", status_code=503, now=7.0)
    assert not tracker.is_available("gemini", "flash", now=8.0)

    ranked = tracker.rank_attempts([("gemini", "flash", False), ("groq", "qwen", True)], now=8.0)
    assert ranked[0][0] == "groq"
    assert tracker.is_available("gemini", "flash", now=60.0)


def test_parse_plan_preserves_dag_metadata() -> None:
    raw = '```paradox-plan\n{"mode":"plan","goal":"g","steps":[{"id":"s1","tool":"SYSTEM_INFO","args":{},"reason":"first"},{"id":"s2","tool":"FIND_FILE","args":{"query":"x"},"depends_on":["s1"]}]}\n```'
    plan = parse_plan_from_response(raw)
    assert plan is not None
    assert plan["steps"][0]["id"] == "s1"
    assert plan["steps"][0]["reason"] == "first"
    assert plan["steps"][1]["depends_on"] == ["s1"]


def test_orchestrator_dag_blackboard_stall_guard_and_forward() -> None:
    reg = ToolRegistry()
    calls = {"n": 0}

    def ping(val: str = "ok") -> ToolResult:
        calls["n"] += 1
        return ToolResult(ok=True, tool="READ_FILE", summary=f"ping:{val}", data={"val": val})

    reg.register(ToolSpec(name="READ_FILE", category="file", description="mock read", parameters={"val": "str"}, handler=ping))

    class _FakeRouter:
        def __init__(self) -> None:
            self.step = 0

        async def generate(self, *, system_prompt: str, messages: list, **kwargs):
            user_txt = messages[-1].content
            if "synthesizer" in system_prompt.lower():
                return ModelResponse(text="SYNTH_OK", provider="mock", model="m1", latency_ms=5)
            if "verifier" in system_prompt.lower():
                return ModelResponse(text="No critical gaps.", provider="mock", model="m1", latency_ms=5)
            if "STALL GUARD" in user_txt:
                return ModelResponse(text='{"forward_message":"EXACT_VERIFIED_OUT","direct":true}', provider="mock", model="m1", latency_ms=5)
            if "Combine" in user_txt:
                assert "EXACT_VERIFIED_OUT" in user_txt
                return ModelResponse(text="MERGED_WITH_EXACT", provider="mock", model="m1", latency_ms=5)
            if "TOOL RESULT" in user_txt:
                # Emit duplicate identical call to trigger stall guard
                return ModelResponse(text='{"tool":"READ_FILE","args":{"val":"same"}}', provider="mock", model="m1", latency_ms=5)
            return ModelResponse(text='{"tool":"READ_FILE","args":{"val":"same"}}', provider="mock", model="m1", latency_ms=5)

    events: list[str] = []

    async def _on_ev(ev: str, payload: dict) -> None:
        events.append(f"{ev}:{payload.get('type')}")

    async def _run():
        orch = MultiAgentOrchestrator(registry=reg, router=_FakeRouter())
        return await orch.run(
            goal="dag test",
            workers=[
                WorkerSpec(id="w1", role="Reader", task="read it", max_steps=4),
                WorkerSpec(id="w2", role="Combiner", task="Combine upstream", depends_on=["w1"], allow_tools=False),
            ],
            budget=RunBudget(max_concurrency=2, max_total_tool_calls=6),
            synthesize=True,
            verify=True,
            on_event=_on_ev,
        )

    run = asyncio.run(_run())
    assert run.status == "completed"
    assert run.waves == [["w1"], ["w2"]]
    assert run.workers["w1"]["stall_detected"] is True
    assert run.workers["w1"]["direct_forward"] is True
    assert run.workers["w2"]["output"] == "MERGED_WITH_EXACT"
    assert run.verifier_notes == "No critical gaps."
    assert run.synthesis == "SYNTH_OK"
    assert "orchestrator_event:wave_started" in events
    assert "orchestrator_event:verifier_done" in events


def test_plan_waves_rejects_cycles() -> None:
    try:
        plan_waves([
            WorkerSpec(id="a", role="A", task="t", depends_on=["b"]),
            WorkerSpec(id="b", role="B", task="t", depends_on=["a"]),
        ])
        assert False, "Expected ValueError on cycle"
    except ValueError as exc:
        assert "Cycle" in str(exc)


def test_v2_server_routes(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "m.db",
        settings_path=tmp_path / "settings.json",
        env_path=tmp_path / ".env",
        plugins_dir=tmp_path / "plugins",
        blender_dir=tmp_path / "blender",
        calendar_ics_path=tmp_path / "cal.ics",
        screenshots_dir=tmp_path / "shots",
        camera_dir=tmp_path / "cam",
        phone_dir=tmp_path / "phone",
        whatsapp_profile_dir=tmp_path / "wa",
        mcp_config_path=tmp_path / "mcp.json",
        enable_telemetry_loop=False,
    )
    client = TestClient(app)

    r_ready = client.get("/api/system/readiness")
    assert r_ready.status_code == 200
    ids = {item["id"] for item in r_ready.json()["items"]}
    assert {"adb", "blender", "tesseract", "git"}.issubset(ids)

    r_health = client.get("/api/providers/health")
    assert r_health.status_code == 200
    assert "circuit_breaker" in r_health.json()

    r_stream = client.get("/api/vision/stream-stats")
    assert r_stream.status_code == 200
    assert r_stream.json()["stats"]["frames_seen"] == 0

    r_runs = client.get("/api/orchestrator/runs")
    assert r_runs.status_code == 200
    assert r_runs.json()["runs"] == []

    # Verify frame-delta endpoint skips identical frames
    import base64

    b64 = base64.b64encode(_png()).decode("ascii")
    r1 = client.post("/api/vision/frame-delta", json={"image_base64": b64})
    r2 = client.post("/api/vision/frame-delta", json={"image_base64": b64})
    assert r1.status_code == 200 and r1.json()["delta"]["changed"] is True
    assert r2.status_code == 200 and r2.json()["delta"]["skipped"] is True

    # Verify new UI loads with zero AI-slop leftovers
    html = client.get("/").text.lower()
    assert "neural interface standby" not in html
    assert "hud-scanline" not in html
    assert "multi-agent orchestrator" in html
