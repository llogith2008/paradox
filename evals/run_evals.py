"""CLI evaluation runner producing stratified scores, benchmarks, and JSON report."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from evals.dataset import EVAL_CASES
from evals.metrics import check_js_xss_sinks, check_ui_ai_slop
from paradox.ai.base import ModelResponse
from paradox.ai.circuit_breaker import ProviderHealthTracker
from paradox.memory.context import _match_fast_path_plan
from paradox.memory.folding import ContextFolder
from paradox.memory.store import MemoryStore, SensitiveDataError
from paradox.orchestrator import MultiAgentOrchestrator, RunBudget, WorkerSpec, plan_waves
from paradox.planner.engine import parse_confirmation_intent, parse_plan_from_response
from paradox.ai.personality import detect_language_style, detect_mood
from paradox.tools.base import ToolRegistry
from paradox.vision.frame_delta import FrameDeltaStream

ROOT = Path(__file__).resolve().parents[1]
REPORT_PATH = Path(__file__).resolve().parent / "latest_report.json"


def _make_frame_bytes(patch: tuple[int, int, int, int] | None = None, color: str = "#ff4444") -> bytes:
    img = Image.new("RGB", (640, 360), "#111827")
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 620, 60], fill="#1f2937")
    if patch is not None:
        draw.rectangle(list(patch), fill=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bench_frame_delta() -> dict[str, Any]:
    stream = FrameDeltaStream(keyframe_interval_sec=60.0)
    base = _make_frame_bytes()
    small_change = _make_frame_bytes((220, 140, 310, 210), "#3b82f6")
    t = 1000.0
    frames = [base] * 8 + [small_change] + [small_change] * 5 + [base]
    for f in frames:
        stream.ingest(f, timestamp=t)
        t += 1.0
    return stream.stats()


def _bench_context_folding() -> dict[str, Any]:
    folder = ContextFolder(keep_recent_turns=6, max_total_chars=4000, max_summary_chars=1600)
    turns = [
        {
            "id": i + 1,
            "role": "user" if i % 2 == 0 else "assistant",
            "content": (
                f"Turn {i + 1}: Inspecting /data/workspace/app/module_{i}.py with verbose output "
                + ("status=ok metric=0.98 " * 28)
            ),
        }
        for i in range(30)
    ]
    folded = folder.fold(turns)
    return {
        "folded_count": folded.folded_count,
        "original_chars": folded.original_chars,
        "folded_chars": folded.folded_chars,
        "savings_rate": folded.savings_ratio,
    }


def _bench_dag_speedup() -> dict[str, Any]:
    class _SlowRouter:
        async def generate(self, **kwargs):
            await asyncio.sleep(0.08)
            return ModelResponse(text="ok", provider="mock", model="mock-1", latency_ms=80)

    async def _run() -> float:
        orch = MultiAgentOrchestrator(registry=ToolRegistry(), router=_SlowRouter())
        t0 = time.perf_counter()
        await orch.run(
            goal="speedup test",
            workers=[
                WorkerSpec(id="w1", role="A", task="t1", allow_tools=False),
                WorkerSpec(id="w2", role="B", task="t2", allow_tools=False),
                WorkerSpec(id="w3", role="C", task="t3", allow_tools=False),
            ],
            budget=RunBudget(max_concurrency=3),
            synthesize=False,
        )
        par_ms = max(1.0, (time.perf_counter() - t0) * 1000.0)
        seq_est_ms = 3 * 80.0
        return round(seq_est_ms / par_ms, 2)

    speedup = asyncio.run(_run())
    return {"dag_parallel_speedup": speedup}


def run_all_evals(write_report: bool = True) -> dict[str, Any]:
    fd_stats = _bench_frame_delta()
    cf_stats = _bench_context_folding()
    dag_stats = _bench_dag_speedup()

    results: list[dict[str, Any]] = []
    by_stratum: dict[str, dict[str, int]] = {}
    with tempfile.TemporaryDirectory() as td:
        store = MemoryStore(Path(td) / "eval.db")
        for case in EVAL_CASES:
            kind = case["kind"]
            inp = case["input"]
            exp = case["expected"]
            ok = False
            detail = ""
            if kind == "fast_path":
                plan = _match_fast_path_plan(inp)
                got = plan["steps"][0]["tool"] if plan else None
                ok = got == exp
                detail = f"got={got}"
            elif kind == "lang":
                got = detect_language_style(inp)
                ok = got == exp
                detail = f"got={got}"
            elif kind == "mood":
                got = detect_mood(inp)
                ok = got == exp
                detail = f"got={got}"
            elif kind == "confirm":
                got = parse_confirmation_intent(inp)
                ok = got == exp
                detail = f"got={got}"
            elif kind == "plan_parse":
                got = parse_plan_from_response(inp)
                if exp is None:
                    ok = got is None
                elif got is None:
                    ok = False
                else:
                    ok = len(got["steps"]) == exp["steps"]
                    if ok and "id" in exp:
                        ok = got["steps"][0].get("id") == exp["id"]
                    if ok and "reason" in exp:
                        ok = got["steps"][0].get("reason") == exp["reason"]
                    if ok and "depends_on" in exp:
                        ok = got["steps"][1].get("depends_on") == exp["depends_on"]
                    if ok and "tool" in exp:
                        ok = got["steps"][0].get("tool") == exp["tool"]
                detail = f"got={got}"
            elif kind == "secret_block":
                cat, key, val = inp
                blocked = False
                try:
                    store.upsert_memory(cat, key, val)
                except SensitiveDataError:
                    blocked = True
                ok = blocked == exp
                detail = f"blocked={blocked}"
            elif kind == "dag_waves":
                specs = [WorkerSpec(id=wid, role=wid, task="t", depends_on=deps) for wid, deps in inp]
                waves = [[w.id for w in wave] for wave in plan_waves(specs)]
                ok = waves == exp
                detail = f"waves={waves}"
            elif kind == "dag_cycle":
                specs = [WorkerSpec(id=wid, role=wid, task="t", depends_on=deps) for wid, deps in inp]
                raised = False
                try:
                    plan_waves(specs)
                except ValueError:
                    raised = True
                ok = raised
                detail = f"raised={raised}"
            elif kind == "no_ai_slop_ui":
                clean, hits = check_ui_ai_slop(ROOT / "paradox" / "server" / "static" / inp)
                ok = clean
                detail = f"hits={hits}"
            elif kind == "no_xss_innerhtml":
                clean, viols = check_js_xss_sinks(ROOT / "paradox" / "server" / "static" / inp)
                ok = clean
                detail = f"violations={viols}"
            elif kind == "frame_delta_efficiency":
                ok = fd_stats["skip_rate"] >= exp
                detail = f"skip_rate={fd_stats['skip_rate']}"
            elif kind == "context_folding":
                ok = cf_stats["savings_rate"] >= exp
                detail = f"savings_rate={cf_stats['savings_rate']}"
            elif kind == "circuit_breaker":
                cb = ProviderHealthTracker(failure_threshold=2, base_cooldown_sec=30.0)
                cb.record_failure("p1", "m1", status_code=503, now=10.0)
                cb.record_failure("p1", "m1", status_code=503, now=11.0)
                ranked = cb.rank_attempts([("p1", "m1", False), ("p2", "m2", True)], now=12.0)
                ok = (not cb.is_available("p1", "m1", now=12.0)) and ranked[0][0] == "p2"
                detail = f"ranked={ranked}"
            elif kind == "dag_parallel_speedup":
                ok = dag_stats["dag_parallel_speedup"] >= exp
                detail = f"speedup={dag_stats['dag_parallel_speedup']}x"

            results.append({"id": case["id"], "stratum": case["stratum"], "kind": kind, "passed": ok, "detail": detail})
            bucket = by_stratum.setdefault(case["stratum"], {"passed": 0, "total": 0})
            bucket["total"] += 1
            if ok:
                bucket["passed"] += 1

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    report = {
        "total": total,
        "passed": passed,
        "overall_score": round(passed / max(1, total), 4),
        "by_stratum": {
            s: {**counts, "score": round(counts["passed"] / max(1, counts["total"]), 4)}
            for s, counts in by_stratum.items()
        },
        "benchmarks": {
            "frame_delta_skip_rate": fd_stats["skip_rate"],
            "frame_delta_byte_savings_rate": fd_stats["byte_savings_rate"],
            "context_savings_rate": cf_stats["savings_rate"],
            "context_folded_count": cf_stats["folded_count"],
            "dag_parallel_speedup": dag_stats["dag_parallel_speedup"],
        },
        "failures": [r for r in results if not r["passed"]],
    }
    if write_report:
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    report = run_all_evals(write_report=True)
    print(json.dumps(report, indent=2))
    if report["passed"] != report["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
