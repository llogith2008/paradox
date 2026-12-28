"""Deep multi-agent DAG orchestrator with context isolation and full-duplex steering.

Key properties:
- Kahn topological wave scheduling with cycle validation and bounded concurrency
- Context isolation via instruction passing + shared Blackboard artifacts
- Anti-telephone-game direct forwarding (forward_message)
- Cooperative mid-run steering & cancellation (Skydive-style interruption)
- Budget enforcement (concurrency, total tool calls, wall-clock timeout)
- Stall/repetition guard (breaks identical repeated tool loops)
- Real git worktree patch capture (diff_stat + diff_patch + modified_files)
- Optional adversarial verifier critique before synthesis
- Live structured event emission for real-time HUD DAG visualization
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from paradox.ai.base import ChatMessage
from paradox.tools.base import ToolRegistry

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]

_SAFE_TOOLS = (
    "READ_FILE",
    "GREP_FILES",
    "FIND_FILE",
    "WEB_SEARCH",
    "YOUTUBE_SEARCH",
    "YOUTUBE_WATCH",
    "READ_WEBPAGE",
    "CODE_DIAGNOSE",
    "CODE_TEST",
    "LOAD_SKILL",
    "AUDIT_DOCUMENT",
)
_WRITE_TOOLS = _SAFE_TOOLS + ("WRITE_FILE", "EDIT_FILE", "RUN_COMMAND")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)


@dataclass
class RunBudget:
    """Hard resource limits for a multi-agent orchestration run."""

    max_concurrency: int = 4
    max_total_tool_calls: int = 24
    max_wall_time_sec: float = 90.0
    max_steps_per_worker: int = 5


@dataclass
class WorkerSpec:
    """Declarative specification for one isolated specialist worker."""

    id: str
    role: str
    task: str
    depends_on: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)  # Blackboard keys injected as context
    workspace: str = "inherit"  # "inherit" | "branch"
    reasoning: bool = True
    allow_tools: bool = True
    max_steps: int | None = None
    tool_allowlist: list[str] | None = None


@dataclass
class WorkerResult:
    """Verified outcome emitted by a single specialist worker."""

    id: str
    role: str
    ok: bool
    output: str = ""
    error: str = ""
    model: str = ""
    provider: str = ""
    tools_used: list[str] = field(default_factory=list)
    workspace: str = "inherit"
    diff_stat: str = ""
    diff_patch: str = ""
    modified_files: list[str] = field(default_factory=list)
    direct_forward: bool = False
    stall_detected: bool = False
    latency_ms: int = 0
    wave: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OrchestratorRun:
    """Full state snapshot of a multi-agent DAG run."""

    run_id: str
    goal: str
    status: str  # "running" | "completed" | "failed" | "cancelled"
    waves: list[list[str]] = field(default_factory=list)
    workers: dict[str, dict[str, Any]] = field(default_factory=dict)
    blackboard: dict[str, Any] = field(default_factory=dict)
    synthesis: str = ""
    verifier_notes: str = ""
    direct_forward_output: str = ""
    steering_notes: list[str] = field(default_factory=list)
    total_tool_calls: int = 0
    elapsed_ms: int = 0
    started_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "goal": self.goal,
            "status": self.status,
            "waves": self.waves,
            "workers": self.workers,
            "blackboard_keys": list(self.blackboard.keys()),
            "synthesis": self.synthesis,
            "verifier_notes": self.verifier_notes,
            "direct_forward_output": self.direct_forward_output,
            "steering_notes": list(self.steering_notes),
            "total_tool_calls": self.total_tool_calls,
            "elapsed_ms": self.elapsed_ms,
            "started_at": self.started_at,
        }


class Blackboard:
    """Thread-safe shared artifact store preventing lossy telephone-game paraphrasing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)

    def render_inputs(self, keys: list[str], *, max_chars_per_item: int = 2500) -> str:
        with self._lock:
            sections: list[str] = []
            for k in keys:
                if k in self._data:
                    val = self._data[k]
                    txt = val if isinstance(val, str) else json.dumps(val, default=str)
                    sections.append(f"[{k}]\n{txt[:max_chars_per_item]}")
            return "\n\n".join(sections)


class SteeringChannel:
    """Cooperative mid-run cancellation and live course-correction queue."""

    def __init__(self) -> None:
        self.cancel_event = asyncio.Event()
        self._notes: deque[str] = deque()

    def cancel(self) -> None:
        self.cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def steer(self, directive: str) -> None:
        clean = (directive or "").strip()
        if clean:
            self._notes.append(clean)

    def drain_notes(self) -> list[str]:
        notes: list[str] = []
        while self._notes:
            notes.append(self._notes.popleft())
        return notes


def plan_waves(specs: list[WorkerSpec]) -> list[list[WorkerSpec]]:
    """Topologically group workers into parallel execution waves via Kahn's algorithm."""
    if not specs:
        return []
    by_id: dict[str, WorkerSpec] = {}
    for sp in specs:
        if sp.id in by_id:
            raise ValueError(f"Duplicate worker id: '{sp.id}'")
        by_id[sp.id] = sp

    indegree: dict[str, int] = {sp.id: 0 for sp in specs}
    dependents: dict[str, list[str]] = {sp.id: [] for sp in specs}
    for sp in specs:
        for dep in dict.fromkeys(sp.depends_on):
            if dep not in by_id:
                raise ValueError(f"Worker '{sp.id}' depends on unknown worker '{dep}'")
            indegree[sp.id] += 1
            dependents[dep].append(sp.id)

    frontier = [sp.id for sp in specs if indegree[sp.id] == 0]
    waves: list[list[WorkerSpec]] = []
    visited = 0
    while frontier:
        current = [by_id[wid] for wid in frontier]
        waves.append(current)
        next_frontier: list[str] = []
        for wid in frontier:
            visited += 1
            for nxt in dependents[wid]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    next_frontier.append(nxt)
        frontier = next_frontier

    if visited != len(specs):
        raise ValueError("Cycle detected in multi-agent DAG dependencies.")
    return waves


def _create_isolated_worktree(repo_root: Path) -> tuple[Path | None, str, bool]:
    """Create an isolated git worktree branch (or temp dir fallback) for parallel coding workers."""
    branch = f"paradox-agent-{uuid.uuid4().hex[:8]}"
    wt_dir = Path(tempfile.mkdtemp(prefix="paradox_wt_"))
    try:
        chk = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if chk.returncode == 0 and "true" in chk.stdout.lower():
            add = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "add", "-b", branch, str(wt_dir), "HEAD"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if add.returncode == 0:
                return wt_dir, branch, True
    except Exception:
        pass
    return wt_dir, "", False


def _cleanup_worktree(repo_root: Path, wt_dir: Path | None, branch: str, is_git: bool) -> dict[str, Any]:
    """Capture diff stat, unified patch, and modified files BEFORE deleting the worktree."""
    result: dict[str, Any] = {"diff_stat": "", "diff_patch": "", "modified_files": []}
    if wt_dir is None:
        return result
    if is_git:
        try:
            d_stat = subprocess.run(["git", "-C", str(wt_dir), "diff", "--stat"], capture_output=True, text=True, timeout=10)
            d_patch = subprocess.run(["git", "-C", str(wt_dir), "diff"], capture_output=True, text=True, timeout=10)
            d_names = subprocess.run(["git", "-C", str(wt_dir), "diff", "--name-only"], capture_output=True, text=True, timeout=10)
            result["diff_stat"] = (d_stat.stdout or "").strip()[:1500]
            result["diff_patch"] = (d_patch.stdout or "").strip()[:8000]
            result["modified_files"] = [ln.strip() for ln in (d_names.stdout or "").splitlines() if ln.strip()][:50]
            subprocess.run(["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_dir)], capture_output=True, timeout=10)
            if branch:
                subprocess.run(["git", "-C", str(repo_root), "branch", "-D", branch], capture_output=True, timeout=5)
        except Exception:
            pass
    else:
        try:
            files = [str(p.relative_to(wt_dir)) for p in wt_dir.rglob("*") if p.is_file()][:50]
            result["modified_files"] = files
        except Exception:
            pass
        shutil.rmtree(wt_dir, ignore_errors=True)
    return result


def _parse_worker_directive(text: str) -> dict[str, Any] | None:
    """Parse either a tool call JSON or a direct forward_message JSON directive."""
    m = _JSON_FENCE_RE.search(text or "")
    raw = m.group(1) if m else (text or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and (isinstance(obj.get("tool"), str) or isinstance(obj.get("forward_message"), str)):
            return obj
    except Exception:
        pass
    return None


class MultiAgentOrchestrator:
    """Executes isolated specialist worker DAGs with steering, blackboard sharing, and live events."""

    def __init__(self, *, registry: ToolRegistry, router: Any = None, max_history: int = 30) -> None:
        self.registry = registry
        self.router = router
        self._max_history = max(5, int(max_history))
        self._runs: dict[str, OrchestratorRun] = {}
        self._channels: dict[str, SteeringChannel] = {}
        self._run_order: deque[str] = deque()

    def get_run(self, run_id: str) -> OrchestratorRun | None:
        return self._runs.get(run_id)

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        ids = list(reversed(self._run_order))[: max(1, limit)]
        return [self._runs[rid].to_dict() for rid in ids if rid in self._runs]

    def steer(self, run_id: str, directive: str) -> bool:
        ch = self._channels.get(run_id)
        run = self._runs.get(run_id)
        if ch is None or run is None or run.status != "running":
            return False
        ch.steer(directive)
        run.steering_notes.append(directive.strip())
        return True

    def cancel(self, run_id: str) -> bool:
        ch = self._channels.get(run_id)
        run = self._runs.get(run_id)
        if ch is None or run is None or run.status != "running":
            return False
        ch.cancel()
        return True

    async def _emit(self, on_event: EventCallback | None, event: str, payload: dict[str, Any]) -> None:
        if on_event is None:
            return
        try:
            await on_event(event, payload)
        except Exception:
            pass

    async def _call_model(self, system_prompt: str, messages: list[ChatMessage], *, reasoning: bool) -> Any:
        kw: dict[str, Any] = {"system_prompt": system_prompt, "messages": messages, "temperature": 0.25}
        try:
            sig = inspect.signature(self.router.generate)
            if reasoning and (
                "reasoning_mode" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            ):
                kw["reasoning_mode"] = True
        except Exception:
            pass
        try:
            return await self.router.generate(**kw)
        except TypeError:
            kw.pop("reasoning_mode", None)
            return await self.router.generate(**kw)

    async def _run_worker(
        self,
        spec: WorkerSpec,
        *,
        wave_idx: int,
        run: OrchestratorRun,
        blackboard: Blackboard,
        channel: SteeringChannel,
        budget: RunBudget,
        tool_budget_lock: asyncio.Lock,
        on_event: EventCallback | None,
        repo_root: Path | None = None,
    ) -> WorkerResult:
        t0 = time.perf_counter()
        if self.router is None:
            return WorkerResult(id=spec.id, role=spec.role, ok=False, error="ModelRouter is not available.", wave=wave_idx)

        if channel.is_cancelled:
            return WorkerResult(id=spec.id, role=spec.role, ok=False, error="Run cancelled.", wave=wave_idx)

        run.workers[spec.id] = {"id": spec.id, "role": spec.role, "status": "running", "wave": wave_idx, "tools_used": []}
        await self._emit(on_event, "orchestrator_event", {"type": "worker_started", "run_id": run.run_id, "worker_id": spec.id, "role": spec.role, "wave": wave_idx})

        wt_dir: Path | None = None
        wt_branch = ""
        wt_is_git = False
        base_repo = repo_root or Path.cwd()
        ws_mode = "branch" if str(spec.workspace).lower() == "branch" else "inherit"
        if ws_mode == "branch":
            wt_dir, wt_branch, wt_is_git = await asyncio.to_thread(_create_isolated_worktree, base_repo)

        base_pool = spec.tool_allowlist if spec.tool_allowlist is not None else (_WRITE_TOOLS if ws_mode == "branch" else _SAFE_TOOLS)
        avail = [t for t in base_pool if self.registry.get(t) is not None]

        # Context isolation: only inject explicit blackboard input keys referenced by this worker
        input_keys = list(dict.fromkeys([*spec.inputs, *spec.depends_on]))
        bb_context = blackboard.render_inputs(input_keys)
        ws_note = f"\nIsolated workspace directory: {wt_dir}" if wt_dir else ""
        tool_hint = (
            "\nAvailable tools:\n"
            + ", ".join(avail)
            + '\nTo call a tool, reply ONLY with JSON: {"tool": "<NAME>", "args": {...}}'
            '\nTo pass a final verified answer verbatim without paraphrasing, reply ONLY with JSON: {"forward_message": "<exact answer>", "direct": true}'
            if (spec.allow_tools and avail)
            else ""
        )
        sys_p = (
            f"You are specialist worker '{spec.role}' (id={spec.id}). "
            "Complete the assigned task concisely and strictly from observed facts."
            + ws_note
            + tool_hint
        )

        task_prompt = spec.task
        if bb_context:
            task_prompt += f"\n\nUPSTREAM ARTIFACTS (READ-ONLY):\n{bb_context}"

        msgs: list[ChatMessage] = [ChatMessage(role="user", content=task_prompt)]
        tools_used: list[str] = []
        seen_calls: set[str] = set()
        stall_detected = False
        max_steps = spec.max_steps if spec.max_steps is not None else budget.max_steps_per_worker

        try:
            for _step in range(max_steps if (spec.allow_tools and avail) else 1):
                if channel.is_cancelled:
                    raise asyncio.CancelledError()
                notes = channel.drain_notes()
                if notes:
                    joined = "\n".join(f"- {n}" for n in notes)
                    msgs.append(ChatMessage(role="user", content=f"LIVE STEERING UPDATE FROM USER:\n{joined}"))
                    await self._emit(on_event, "orchestrator_event", {"type": "worker_steered", "run_id": run.run_id, "worker_id": spec.id, "notes": notes})

                resp = await self._call_model(sys_p, msgs, reasoning=spec.reasoning)
                txt = str(getattr(resp, "text", "")).strip()
                directive = _parse_worker_directive(txt) if (spec.allow_tools and avail) else None

                if directive and isinstance(directive.get("forward_message"), str):
                    fwd_text = directive["forward_message"].strip()
                    patch_info = await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git) if wt_dir else {}
                    wt_dir = None
                    wres = WorkerResult(
                        id=spec.id,
                        role=spec.role,
                        ok=True,
                        output=fwd_text,
                        model=getattr(resp, "model", ""),
                        provider=getattr(resp, "provider", ""),
                        tools_used=tools_used,
                        workspace=ws_mode,
                        diff_stat=patch_info.get("diff_stat", ""),
                        diff_patch=patch_info.get("diff_patch", ""),
                        modified_files=patch_info.get("modified_files", []),
                        direct_forward=bool(directive.get("direct", True)),
                        stall_detected=stall_detected,
                        latency_ms=int((time.perf_counter() - t0) * 1000),
                        wave=wave_idx,
                    )
                    blackboard.put(spec.id, wres.output)
                    run.workers[spec.id] = {**wres.to_dict(), "status": "done"}
                    await self._emit(on_event, "orchestrator_event", {"type": "worker_done", "run_id": run.run_id, "worker_id": spec.id, "role": spec.role, "tools_used": tools_used, "latency_ms": wres.latency_ms})
                    return wres

                if directive and isinstance(directive.get("tool"), str) and directive["tool"] in avail:
                    tname = directive["tool"]
                    targs = directive.get("args") if isinstance(directive.get("args"), dict) else {}
                    call_fp = f"{tname}:{json.dumps(targs, sort_keys=True, default=str)}"
                    if call_fp in seen_calls:
                        stall_detected = True
                        msgs.append(ChatMessage(role="user", content=f"STALL GUARD: You already executed {tname} with identical arguments. Provide your final answer based on prior results."))
                        continue
                    async with tool_budget_lock:
                        if run.total_tool_calls >= budget.max_total_tool_calls:
                            msgs.append(ChatMessage(role="user", content="BUDGET LIMIT: Total tool call budget reached. Provide your concise final answer now."))
                            break
                        run.total_tool_calls += 1
                    seen_calls.add(call_fp)
                    t_res = await self.registry.execute(tname, targs)
                    tools_used.append(tname)
                    run.workers[spec.id]["tools_used"] = list(tools_used)
                    await self._emit(on_event, "orchestrator_event", {"type": "worker_tool", "run_id": run.run_id, "worker_id": spec.id, "tool": tname, "ok": t_res.ok})
                    obs = json.dumps({"ok": t_res.ok, "summary": t_res.summary, "data": t_res.data}, default=str)[:2500]
                    msgs.append(ChatMessage(role="assistant", content=txt))
                    msgs.append(ChatMessage(role="user", content=f"TOOL RESULT ({tname}):\n{obs}\n\nContinue or provide your final answer."))
                    continue

                patch_info = await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git) if wt_dir else {}
                wt_dir = None
                wres = WorkerResult(
                    id=spec.id,
                    role=spec.role,
                    ok=True,
                    output=txt,
                    model=getattr(resp, "model", ""),
                    provider=getattr(resp, "provider", ""),
                    tools_used=tools_used,
                    workspace=ws_mode,
                    diff_stat=patch_info.get("diff_stat", ""),
                    diff_patch=patch_info.get("diff_patch", ""),
                    modified_files=patch_info.get("modified_files", []),
                    stall_detected=stall_detected,
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    wave=wave_idx,
                )
                blackboard.put(spec.id, wres.output)
                run.workers[spec.id] = {**wres.to_dict(), "status": "done"}
                await self._emit(on_event, "orchestrator_event", {"type": "worker_done", "run_id": run.run_id, "worker_id": spec.id, "role": spec.role, "tools_used": tools_used, "latency_ms": wres.latency_ms})
                return wres

            resp_final = await self._call_model(
                sys_p,
                msgs + [ChatMessage(role="user", content="Provide your concise final answer now based on observed results.")],
                reasoning=spec.reasoning,
            )
            patch_info = await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git) if wt_dir else {}
            wt_dir = None
            wres = WorkerResult(
                id=spec.id,
                role=spec.role,
                ok=True,
                output=str(getattr(resp_final, "text", "")).strip(),
                model=getattr(resp_final, "model", ""),
                provider=getattr(resp_final, "provider", ""),
                tools_used=tools_used,
                workspace=ws_mode,
                diff_stat=patch_info.get("diff_stat", ""),
                diff_patch=patch_info.get("diff_patch", ""),
                modified_files=patch_info.get("modified_files", []),
                stall_detected=stall_detected,
                latency_ms=int((time.perf_counter() - t0) * 1000),
                wave=wave_idx,
            )
            blackboard.put(spec.id, wres.output)
            run.workers[spec.id] = {**wres.to_dict(), "status": "done"}
            await self._emit(on_event, "orchestrator_event", {"type": "worker_done", "run_id": run.run_id, "worker_id": spec.id, "role": spec.role, "tools_used": tools_used, "latency_ms": wres.latency_ms})
            return wres
        except asyncio.CancelledError:
            if wt_dir:
                await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git)
            wres = WorkerResult(id=spec.id, role=spec.role, ok=False, error="Cancelled by user.", tools_used=tools_used, workspace=ws_mode, latency_ms=int((time.perf_counter() - t0) * 1000), wave=wave_idx)
            run.workers[spec.id] = {**wres.to_dict(), "status": "cancelled"}
            return wres
        except Exception as exc:
            if wt_dir:
                await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git)
            wres = WorkerResult(id=spec.id, role=spec.role, ok=False, error=str(exc), tools_used=tools_used, workspace=ws_mode, latency_ms=int((time.perf_counter() - t0) * 1000), wave=wave_idx)
            run.workers[spec.id] = {**wres.to_dict(), "status": "failed"}
            await self._emit(on_event, "orchestrator_event", {"type": "worker_failed", "run_id": run.run_id, "worker_id": spec.id, "role": spec.role, "error": str(exc)})
            return wres

    async def run(
        self,
        *,
        goal: str,
        workers: list[WorkerSpec],
        budget: RunBudget | None = None,
        synthesize: bool = True,
        verify: bool = False,
        initial_blackboard: dict[str, Any] | None = None,
        on_event: EventCallback | None = None,
        repo_root: Path | None = None,
    ) -> OrchestratorRun:
        """Execute workers in parallel topological waves with isolation, steering, and optional verification."""
        cfg = budget or RunBudget()
        waves = plan_waves(workers)
        run_id = uuid.uuid4().hex[:10]
        run = OrchestratorRun(
            run_id=run_id,
            goal=goal,
            status="running",
            waves=[[w.id for w in wave] for wave in waves],
        )
        blackboard = Blackboard()
        for k, v in (initial_blackboard or {}).items():
            blackboard.put(k, v)
        channel = SteeringChannel()

        self._runs[run_id] = run
        self._channels[run_id] = channel
        self._run_order.append(run_id)
        while len(self._run_order) > self._max_history:
            old_id = self._run_order.popleft()
            self._runs.pop(old_id, None)
            self._channels.pop(old_id, None)

        await self._emit(on_event, "orchestrator_event", {"type": "run_started", "run_id": run_id, "goal": goal, "waves": run.waves})

        t_start = time.perf_counter()
        sem = asyncio.Semaphore(max(1, cfg.max_concurrency))
        tool_budget_lock = asyncio.Lock()
        all_results: list[WorkerResult] = []

        async def _bounded_worker(sp: WorkerSpec, w_idx: int) -> WorkerResult:
            async with sem:
                return await self._run_worker(
                    sp,
                    wave_idx=w_idx,
                    run=run,
                    blackboard=blackboard,
                    channel=channel,
                    budget=cfg,
                    tool_budget_lock=tool_budget_lock,
                    on_event=on_event,
                    repo_root=repo_root,
                )

        try:
            for w_idx, wave in enumerate(waves):
                if channel.is_cancelled:
                    run.status = "cancelled"
                    break
                remaining = cfg.max_wall_time_sec - (time.perf_counter() - t_start)
                if remaining <= 0:
                    run.status = "failed"
                    break
                await self._emit(on_event, "orchestrator_event", {"type": "wave_started", "run_id": run_id, "wave": w_idx, "workers": [w.id for w in wave]})
                wave_results = await asyncio.wait_for(
                    asyncio.gather(*(_bounded_worker(sp, w_idx) for sp in wave)),
                    timeout=remaining,
                )
                all_results.extend(wave_results)
        except asyncio.TimeoutError:
            channel.cancel()
            run.status = "failed"

        run.blackboard = blackboard.snapshot()

        # Check anti-telephone-game direct forwarding
        direct_hits = [r for r in all_results if r.ok and r.direct_forward and r.output]
        if direct_hits:
            run.direct_forward_output = direct_hits[-1].output

        ok_results = [r for r in all_results if r.ok]
        if run.status == "running":
            run.status = "completed" if ok_results or not workers else "failed"

        # Optional adversarial verifier critique
        if verify and ok_results and self.router is not None and not channel.is_cancelled:
            combined = "\n\n".join(f"=== {r.role} ({r.id}) ===\n{r.output}" for r in ok_results)[:8000]
            try:
                v_resp = await self._call_model(
                    "You are an adversarial verifier. Do not agree politely. Identify unsupported claims, contradictions, missing requirements, or concrete risks in these worker outputs. Be concise.",
                    [ChatMessage(role="user", content=f"GOAL: {goal}\n\nWORKER OUTPUTS:\n{combined}")],
                    reasoning=True,
                )
                run.verifier_notes = str(getattr(v_resp, "text", "")).strip()
                await self._emit(on_event, "orchestrator_event", {"type": "verifier_done", "run_id": run_id, "notes": run.verifier_notes[:400]})
            except Exception:
                pass

        # Synthesis (skipped if a single worker explicitly forwarded verbatim and no synthesis requested)
        if synthesize and ok_results and self.router is not None and not channel.is_cancelled:
            if run.direct_forward_output and len(ok_results) == 1 and not run.verifier_notes:
                run.synthesis = run.direct_forward_output
            else:
                combined = "\n\n".join(f"=== {r.role} ({r.id}) ===\n{r.output}" for r in ok_results)[:9000]
                v_block = f"\n\nADVERSARIAL VERIFIER CRITIQUE:\n{run.verifier_notes}" if run.verifier_notes else ""
                try:
                    s_resp = await self._call_model(
                        "You are the workflow synthesizer. Merge worker outputs faithfully, resolve conflicts raised by the verifier, and do not invent facts.",
                        [ChatMessage(role="user", content=f"GOAL: {goal}\n\nWORKER OUTPUTS:\n{combined}{v_block}")],
                        reasoning=True,
                    )
                    run.synthesis = str(getattr(s_resp, "text", "")).strip()
                except Exception:
                    pass

        run.elapsed_ms = int((time.perf_counter() - t_start) * 1000)
        await self._emit(on_event, "orchestrator_event", {"type": "run_done", "run_id": run_id, "status": run.status, "elapsed_ms": run.elapsed_ms, "total_tool_calls": run.total_tool_calls})
        return run
