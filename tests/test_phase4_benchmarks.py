"""Tests for Phase 4 live profiler, OSWorld-Human-style suite, ScreenSpot subset, and Aim Trainer."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from evals.osworld_tasks import run_osworld_local_suite
from evals.profiler import (
    PipelineProfiler,
    late_step_slowdown_ratio,
    step_ratio,
    weighted_efficiency_score,
)
from paradox.server.app import create_app


def test_profiler_and_osworld_human_metrics() -> None:
    assert step_ratio(10, 5) == 2.0
    assert weighted_efficiency_score(True, 5, 5) == 1.0
    assert weighted_efficiency_score(True, 10, 5) == 0.5
    assert weighted_efficiency_score(False, 5, 5) == 0.0
    assert late_step_slowdown_ratio([10, 10, 10, 30, 30, 30]) == 3.0

    prof = PipelineProfiler(max_samples=10)
    for v in (10.0, 20.0, 30.0, 40.0, 50.0):
        prof.record("capture", v)
    prof.record_action_tokens(8)
    prof.record_action_tokens(12)
    snap = prof.snapshot()
    assert snap["stages"]["capture"]["count"] == 5
    assert snap["stages"]["capture"]["p50_ms"] == 30.0
    assert snap["avg_tokens_per_action"] == 10.0


def test_osworld_local_suite_and_screenspot_subset() -> None:
    report = asyncio.run(run_osworld_local_suite())
    assert report["total"] == 12
    assert report["passed"] == 12, [t for t in report["tasks"] if not t["ok"]]
    assert report["success_rate"] == 1.0
    assert report["mean_wes"] == 1.0
    gs = report["screenspot_subset"]
    assert gs["total"] == 4
    assert gs["accuracy"] >= 0.75


def test_phase4_eval_endpoints_and_aim_trainer(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "p4.db",
        settings_path=tmp_path / "settings.json",
        enable_telemetry_loop=False,
    )
    with TestClient(app) as client:
        page = client.get("/aim-trainer")
        assert page.status_code == 200
        assert "PARADOX Closed-Loop Aim Trainer" in page.text

        prof = client.get("/api/evals/profiler")
        assert prof.status_code == 200
        assert "profiler" in prof.json() and "safety_probe" in prof.json()

        osw = client.post("/api/evals/osworld")
        assert osw.status_code == 200
        assert osw.json()["report"]["success_rate"] == 1.0

        aim = client.post(
            "/api/evals/aim-trainer",
            json={
                "targets": 10,
                "misses": 1,
                "mean_ms": 240.5,
                "median_ms": 228.0,
                "min_ms": 195.0,
                "max_ms": 310.0,
                "samples_ms": [210.0, 228.0, 240.5],
            },
        )
        assert aim.status_code == 200
        latest_aim = client.get("/api/evals/aim-trainer")
        assert latest_aim.status_code == 200
        assert latest_aim.json()["result"]["mean_ms"] == 240.5
