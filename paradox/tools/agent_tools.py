"""Subagent orchestration, parallel DAG workflow, skill loader, and UI progress/clarification tools."""

from __future__ import annotations

from typing import Any

from paradox.orchestrator import MultiAgentOrchestrator, RunBudget, WorkerSpec
from paradox.skills import discover_skills, load_skill_content
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec


def register_agent_tools(
    registry: ToolRegistry,
    router: Any = None,
    orchestrator: MultiAgentOrchestrator | None = None,
    on_event: Any = None,
) -> MultiAgentOrchestrator:
    """Register skill loading, DAG-backed subagents, parallel workflows, and UI checklist/question tools."""
    orch = orchestrator if orchestrator is not None else MultiAgentOrchestrator(registry=registry, router=router)

    def load_skill(name: str = "") -> ToolResult:
        if not (name or "").strip():
            skills = discover_skills()
            listing = [{"name": s.name, "description": s.description} for s in skills.values()]
            return ToolResult(
                ok=True,
                tool="LOAD_SKILL",
                summary=f"{len(listing)} skill(s) available.",
                data={"skills": listing},
            )
        spec = load_skill_content(name)
        if spec is None:
            return ToolResult(
                ok=False,
                tool="LOAD_SKILL",
                summary=f"Skill '{name}' not found.",
                error=f"Unknown skill: {name}",
            )
        return ToolResult(
            ok=True,
            tool="LOAD_SKILL",
            summary=f"Loaded skill '{spec.name}': {spec.description}",
            data={"name": spec.name, "description": spec.description, "instructions": spec.body},
        )

    async def subagent_run(
        role: str,
        task: str,
        reasoning: bool = True,
        allow_tools: bool = True,
        workspace: str = "inherit",
    ) -> ToolResult:
        r = (role or "Specialist Subagent").strip()
        t = (task or "").strip()
        if not t:
            return ToolResult(ok=False, tool="SUBAGENT_RUN", summary="Task description is required.", error="Empty task")
        ws = "branch" if str(workspace).strip().lower() == "branch" else "inherit"
        run = await orch.run(
            goal=t,
            workers=[
                WorkerSpec(
                    id="w1",
                    role=r,
                    task=t,
                    workspace=ws,
                    reasoning=bool(reasoning),
                    allow_tools=bool(allow_tools),
                )
            ],
            budget=RunBudget(max_concurrency=1, max_steps_per_worker=5),
            synthesize=False,
            verify=False,
            on_event=on_event,
        )
        res = run.workers.get("w1", {})
        if not res.get("ok"):
            return ToolResult(ok=False, tool="SUBAGENT_RUN", summary=f"Subagent '{r}' failed: {res.get('error')}", error=str(res.get("error")))
        out = res.get("output", "")
        return ToolResult(
            ok=True,
            tool="SUBAGENT_RUN",
            summary=f"[{r}] {out[:260]}{'...' if len(out) > 260 else ''}",
            data={**res, "run_id": run.run_id},
        )

    async def parallel_workflow(
        tasks: list[dict[str, Any]],
        synthesize_goal: str = "",
        verify: bool = False,
    ) -> ToolResult:
        if not isinstance(tasks, list) or not tasks:
            return ToolResult(ok=False, tool="PARALLEL_WORKFLOW", summary="Provide a non-empty list of {role, task} items.", error="Empty tasks")
        capped = [t for t in tasks[:8] if isinstance(t, dict) and str(t.get("task") or "").strip()]
        if not capped:
            return ToolResult(ok=False, tool="PARALLEL_WORKFLOW", summary="No valid tasks found.", error="Invalid tasks")

        specs: list[WorkerSpec] = []
        for idx, t in enumerate(capped):
            wid = str(t.get("id") or f"w{idx + 1}").strip()
            deps = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
            inps = [str(k).strip() for k in (t.get("inputs") or []) if str(k).strip()]
            specs.append(
                WorkerSpec(
                    id=wid,
                    role=str(t.get("role") or f"Worker {idx + 1}"),
                    task=str(t["task"]).strip(),
                    depends_on=deps,
                    inputs=inps,
                    workspace="branch" if str(t.get("workspace") or "").lower() == "branch" else "inherit",
                    reasoning=bool(t.get("reasoning", True)),
                )
            )
        try:
            run = await orch.run(
                goal=synthesize_goal.strip() or f"Parallel workflow ({len(specs)} workers)",
                workers=specs,
                budget=RunBudget(max_concurrency=4, max_total_tool_calls=28),
                synthesize=bool(synthesize_goal.strip()),
                verify=bool(verify),
                on_event=on_event,
            )
        except ValueError as exc:
            return ToolResult(ok=False, tool="PARALLEL_WORKFLOW", summary=f"Invalid workflow DAG: {exc}", error=str(exc))

        normalized = [run.workers[sp.id] for sp in specs if sp.id in run.workers]
        ok_count = sum(1 for r in normalized if r.get("ok"))
        synth_text = run.synthesis
        return ToolResult(
            ok=ok_count > 0,
            tool="PARALLEL_WORKFLOW",
            summary=f"Completed {ok_count}/{len(normalized)} worker(s) across {len(run.waves)} wave(s)." + (f" {synth_text[:200]}" if synth_text else ""),
            data={
                "run_id": run.run_id,
                "waves": run.waves,
                "workers": normalized,
                "synthesis": synth_text,
                "verifier_notes": run.verifier_notes,
                "elapsed_ms": run.elapsed_ms,
                "total_tool_calls": run.total_tool_calls,
            },
        )

    def update_steps(steps: list[dict[str, str]]) -> ToolResult:
        if not isinstance(steps, list) or not steps:
            return ToolResult(ok=False, tool="UPDATE_STEPS", summary="Provide a list of {title, status} steps.", error="Empty steps")
        clean: list[dict[str, str]] = []
        valid_statuses = {"pending", "in_progress", "done", "skipped", "failed"}
        for s in steps[:12]:
            if not isinstance(s, dict):
                continue
            title = str(s.get("title") or "").strip()
            status = str(s.get("status") or "pending").strip().lower()
            if status not in valid_statuses:
                status = "pending"
            if title:
                clean.append({"title": title, "status": status})
        done_n = sum(1 for s in clean if s["status"] == "done")
        return ToolResult(
            ok=True,
            tool="UPDATE_STEPS",
            summary=f"Updated checklist ({done_n}/{len(clean)} done).",
            data={"steps": clean},
        )

    def ask_question(question: str, options: list[str] | None = None, multi_select: bool = False) -> ToolResult:
        q = (question or "").strip()
        if not q:
            return ToolResult(ok=False, tool="ASK_QUESTION", summary="Question text is required.", error="Empty question")
        opts = [str(o).strip() for o in (options or []) if str(o).strip()][:6]
        return ToolResult(
            ok=True,
            tool="ASK_QUESTION",
            summary=q,
            data={"question": q, "options": opts, "multi_select": bool(multi_select)},
        )

    registry.register(
        ToolSpec(
            name="LOAD_SKILL",
            category="agent",
            description="Load full SKILL.md workflow instructions by skill name (or list available skills if name is omitted)",
            parameters={"name": "skill name (e.g. 'deep-research', 'code-review', 'app-builder', 'parallel-agents')"},
            required_params=(),
            handler=load_skill,
        )
    )
    registry.register(
        ToolSpec(
            name="SUBAGENT_RUN",
            category="agent",
            description="Delegate a focused sub-task to an isolated specialist subagent and return its result",
            parameters={
                "role": "2-5 word specialist role",
                "task": "clear task description and expected output",
                "reasoning": "true/false (default true)",
                "workspace": "'inherit' (read/search) or 'branch' (isolated git worktree with write/edit tools and captured patch)",
            },
            required_params=("role", "task"),
            handler=subagent_run,
        )
    )
    registry.register(
        ToolSpec(
            name="PARALLEL_WORKFLOW",
            category="agent",
            description="Run 2-8 specialist workers in topological DAG waves (supports optional id, depends_on, inputs, workspace) with optional synthesis and adversarial verification",
            parameters={
                "tasks": "list of {'id'?: '...', 'role': '...', 'task': '...', 'depends_on'?: [...], 'workspace'?: 'inherit|branch'}",
                "synthesize_goal": "optional goal to merge worker outputs",
                "verify": "true/false to run adversarial verifier critique before synthesis",
            },
            required_params=("tasks",),
            handler=parallel_workflow,
        )
    )
    registry.register(
        ToolSpec(
            name="UPDATE_STEPS",
            category="agent",
            description="Emit a structured live progress checklist of ordered steps (pending, in_progress, done, skipped, failed)",
            parameters={"steps": "list of {'title': '...', 'status': 'pending|in_progress|done|skipped|failed'}"},
            required_params=("steps",),
            handler=update_steps,
        )
    )
    registry.register(
        ToolSpec(
            name="ASK_QUESTION",
            category="agent",
            description="Present a structured multiple-choice clarification question instead of guessing unclear requirements",
            parameters={"question": "clear question to ask the user", "options": "list of 2-6 choices", "multi_select": "true/false"},
            required_params=("question",),
            handler=ask_question,
        )
    )
    return orch
