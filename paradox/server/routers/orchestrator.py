"""API routes for the Multi-Agent DAG Orchestrator with live steering."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from paradox.orchestrator import MultiAgentOrchestrator, RunBudget, WorkerSpec


class WorkerSpecPayload(BaseModel):
    id: str = Field(..., min_length=1, max_length=40)
    role: str = Field(..., min_length=1, max_length=80)
    task: str = Field(..., min_length=1, max_length=4000)
    depends_on: list[str] = Field(default_factory=list)
    inputs: list[str] = Field(default_factory=list)
    workspace: str = Field(default="inherit")
    reasoning: bool = True
    allow_tools: bool = True


class OrchestratorRunRequest(BaseModel):
    goal: str = Field(..., min_length=1, max_length=2000)
    workers: list[WorkerSpecPayload] = Field(..., min_length=1, max_length=8)
    synthesize: bool = True
    verify: bool = False
    max_concurrency: int = Field(default=4, ge=1, le=8)
    max_total_tool_calls: int = Field(default=24, ge=1, le=60)
    max_wall_time_sec: float = Field(default=90.0, ge=5.0, le=300.0)


class SteerRequest(BaseModel):
    directive: str = Field(..., min_length=1, max_length=1000)


def build_orchestrator_router(orchestrator: MultiAgentOrchestrator, hub: Any) -> APIRouter:
    router = APIRouter(prefix="/api/orchestrator", tags=["orchestrator"])

    @router.get("/runs")
    async def list_runs(limit: int = 20) -> dict[str, Any]:
        return {"runs": orchestrator.list_runs(limit=limit)}

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        run = orchestrator.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Orchestrator run not found.")
        return run.to_dict()

    @router.post("/run")
    async def start_run(req: OrchestratorRunRequest) -> dict[str, Any]:
        specs = [
            WorkerSpec(
                id=w.id,
                role=w.role,
                task=w.task,
                depends_on=w.depends_on,
                inputs=w.inputs,
                workspace=w.workspace,
                reasoning=w.reasoning,
                allow_tools=w.allow_tools,
            )
            for w in req.workers
        ]
        try:
            run = await orchestrator.run(
                goal=req.goal,
                workers=specs,
                budget=RunBudget(
                    max_concurrency=req.max_concurrency,
                    max_total_tool_calls=req.max_total_tool_calls,
                    max_wall_time_sec=req.max_wall_time_sec,
                ),
                synthesize=req.synthesize,
                verify=req.verify,
                on_event=hub.broadcast,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return run.to_dict()

    @router.post("/runs/{run_id}/steer")
    async def steer_run(run_id: str, req: SteerRequest) -> dict[str, Any]:
        ok = orchestrator.steer(run_id, req.directive)
        if not ok:
            raise HTTPException(status_code=404, detail="No running orchestrator run with that id.")
        await hub.broadcast(
            "orchestrator_event",
            {"type": "run_steered", "run_id": run_id, "directive": req.directive},
        )
        return {"ok": True, "run_id": run_id}

    @router.post("/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> dict[str, Any]:
        ok = orchestrator.cancel(run_id)
        if not ok:
            raise HTTPException(status_code=404, detail="No running orchestrator run with that id.")
        await hub.broadcast(
            "orchestrator_event",
            {"type": "run_cancelled", "run_id": run_id},
        )
        return {"ok": True, "run_id": run_id}

    return router
