"""Subagent orchestration, parallel workflow, skill loader, and UI progress/clarification tools."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from paradox.ai.base import ChatMessage
from paradox.skills import discover_skills, load_skill_content
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

_SAFE_SUBAGENT_TOOLS = (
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
_WRITE_SUBAGENT_TOOLS = _SAFE_SUBAGENT_TOOLS + ("WRITE_FILE", "EDIT_FILE", "RUN_COMMAND")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)


def _create_isolated_worktree(repo_root: Path) -> tuple[Path | None, str, bool]:
    """Create an isolated git worktree branch (or temp dir fallback) for parallel coding subagents."""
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


def _cleanup_worktree(repo_root: Path, wt_dir: Path | None, branch: str, is_git: bool) -> str:
    """Capture git diff summary and remove temporary worktree cleanly."""
    diff_txt = ""
    if wt_dir is None:
        return diff_txt
    if is_git:
        try:
            d = subprocess.run(["git", "-C", str(wt_dir), "diff", "--stat"], capture_output=True, text=True, timeout=10)
            diff_txt = d.stdout.strip()[:1500]
            subprocess.run(["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_dir)], capture_output=True, timeout=10)
            if branch:
                subprocess.run(["git", "-C", str(repo_root), "branch", "-D", branch], capture_output=True, timeout=5)
        except Exception:
            pass
    else:
        import shutil

        shutil.rmtree(wt_dir, ignore_errors=True)
    return diff_txt


def _parse_subagent_tool_call(text: str) -> dict[str, Any] | None:
    m = _JSON_FENCE_RE.search(text or "")
    raw = m.group(1) if m else (text or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
            return obj
    except Exception:
        pass
    return None


def register_agent_tools(registry: ToolRegistry, router: Any = None) -> None:
    """Register Antigravity-style skill loading, tool-equipped subagents, parallel workflows, and UI checklist/question tools."""

    async def _run_single_subagent(
        role: str,
        task: str,
        *,
        use_reasoning: bool = True,
        allow_tools: bool = True,
        workspace: str = "inherit",
        repo_root: Path | None = None,
        max_steps: int = 5,
    ) -> dict[str, Any]:
        if router is None:
            return {"ok": False, "role": role, "error": "ModelRouter is not available."}

        wt_dir: Path | None = None
        wt_branch = ""
        wt_is_git = False
        base_repo = repo_root or Path.cwd()
        if workspace == "branch":
            wt_dir, wt_branch, wt_is_git = await asyncio.to_thread(_create_isolated_worktree, base_repo)

        tool_pool = _WRITE_SUBAGENT_TOOLS if workspace == "branch" else _SAFE_SUBAGENT_TOOLS
        avail = [t for t in tool_pool if registry.get(t) is not None]
        ws_note = f"\nIsolated workspace directory: {wt_dir} (edit/test inside this directory)." if wt_dir else ""
        tool_hint = (
            "\nAvailable tools you may call before answering:\n"
            + ", ".join(avail)
            + '\nTo call a tool, reply ONLY with JSON: {"tool": "<NAME>", "args": {...}}\n'
            "Once you have observed the tool output (or if no tool is needed), reply with your final answer directly."
            if (allow_tools and avail)
            else ""
        )
        sys_p = (
            f"You are a focused specialist subagent acting as '{role}'. "
            "Complete the assigned task concisely, accurately, and strictly without inventing unverified facts."
            + ws_note
            + tool_hint
        )

        async def _gen(msgs: list[ChatMessage]):
            kw: dict[str, Any] = {"system_prompt": sys_p, "messages": msgs, "temperature": 0.3}
            try:
                sig = inspect.signature(router.generate)
                if use_reasoning and ("reasoning_mode" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())):
                    kw["reasoning_mode"] = True
            except Exception:
                pass
            try:
                return await router.generate(**kw)
            except TypeError:
                kw.pop("reasoning_mode", None)
                return await router.generate(**kw)

        msgs: list[ChatMessage] = [ChatMessage(role="user", content=task)]
        tools_used: list[str] = []
        try:
            for _ in range(max_steps if (allow_tools and avail) else 1):
                resp = await _gen(msgs)
                txt = str(getattr(resp, "text", "")).strip()
                tc = _parse_subagent_tool_call(txt) if (allow_tools and avail) else None
                if tc and tc["tool"] in avail:
                    tname = tc["tool"]
                    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    t_res = await registry.execute(tname, targs)
                    tools_used.append(tname)
                    obs = json.dumps({"ok": t_res.ok, "summary": t_res.summary, "data": t_res.data}, default=str)[:2500]
                    msgs.append(ChatMessage(role="assistant", content=txt))
                    msgs.append(ChatMessage(role="user", content=f"TOOL RESULT ({tname}):\n{obs}\n\nContinue or provide your final answer."))
                    continue
                diff_stat = await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git) if wt_dir else ""
                return {
                    "ok": True,
                    "role": role,
                    "model": getattr(resp, "model", ""),
                    "provider": getattr(resp, "provider", ""),
                    "tools_used": tools_used,
                    "workspace": workspace,
                    "diff_stat": diff_stat,
                    "output": txt,
                }
            resp_final = await _gen(msgs + [ChatMessage(role="user", content="Provide your concise final answer now based on observed results.")])
            diff_stat = await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git) if wt_dir else ""
            return {
                "ok": True,
                "role": role,
                "model": getattr(resp_final, "model", ""),
                "provider": getattr(resp_final, "provider", ""),
                "tools_used": tools_used,
                "workspace": workspace,
                "diff_stat": diff_stat,
                "output": str(getattr(resp_final, "text", "")).strip(),
            }
        except Exception as exc:
            if wt_dir:
                await asyncio.to_thread(_cleanup_worktree, base_repo, wt_dir, wt_branch, wt_is_git)
            return {"ok": False, "role": role, "error": str(exc)}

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

    async def subagent_run(role: str, task: str, reasoning: bool = True, allow_tools: bool = True, workspace: str = "inherit") -> ToolResult:
        r = (role or "Specialist Subagent").strip()
        t = (task or "").strip()
        if not t:
            return ToolResult(ok=False, tool="SUBAGENT_RUN", summary="Task description is required.", error="Empty task")
        ws = "branch" if str(workspace).strip().lower() == "branch" else "inherit"
        res = await _run_single_subagent(r, t, use_reasoning=bool(reasoning), allow_tools=bool(allow_tools), workspace=ws)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="SUBAGENT_RUN", summary=f"Subagent '{r}' failed: {res.get('error')}", error=str(res.get("error")))
        out = res["output"]
        return ToolResult(
            ok=True,
            tool="SUBAGENT_RUN",
            summary=f"[{r}] {out[:260]}{'...' if len(out) > 260 else ''}",
            data=res,
        )

    async def parallel_workflow(tasks: list[dict[str, str]], synthesize_goal: str = "") -> ToolResult:
        if not isinstance(tasks, list) or not tasks:
            return ToolResult(ok=False, tool="PARALLEL_WORKFLOW", summary="Provide a non-empty list of {role, task} items.", error="Empty tasks")
        capped = [t for t in tasks[:6] if isinstance(t, dict) and str(t.get("task") or "").strip()]
        if not capped:
            return ToolResult(ok=False, tool="PARALLEL_WORKFLOW", summary="No valid tasks found.", error="Invalid tasks")

        coros = [
            _run_single_subagent(
                str(t.get("role") or f"Worker {i + 1}"),
                str(t["task"]).strip(),
                use_reasoning=True,
                workspace="branch" if str(t.get("workspace") or "").lower() == "branch" else "inherit",
            )
            for i, t in enumerate(capped)
        ]
        results = await asyncio.gather(*coros, return_exceptions=True)
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(results):
            if isinstance(item, Exception):
                normalized.append({"ok": False, "role": capped[idx].get("role", f"Worker {idx + 1}"), "error": str(item)})
            else:
                normalized.append(item)

        ok_count = sum(1 for r in normalized if r.get("ok"))
        synth_text = ""
        if synthesize_goal.strip() and ok_count > 0 and router is not None:
            combined = "\n\n".join(
                f"=== {r.get('role')} ===\n{r.get('output', r.get('error', ''))}"
                for r in normalized
            )
            synth_res = await _run_single_subagent(
                "Workflow Synthesizer",
                f"GOAL: {synthesize_goal.strip()}\n\nSUBAGENT OUTPUTS:\n{combined[:9000]}\n\nSynthesize these findings clearly.",
                use_reasoning=True,
            )
            if synth_res.get("ok"):
                synth_text = synth_res["output"]

        return ToolResult(
            ok=ok_count > 0,
            tool="PARALLEL_WORKFLOW",
            summary=f"Completed {ok_count}/{len(normalized)} parallel worker(s)." + (f" {synth_text[:200]}" if synth_text else ""),
            data={"workers": normalized, "synthesis": synth_text},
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
            parameters={"role": "2-5 word specialist role", "task": "clear task description and expected output", "reasoning": "true/false (default true)", "workspace": "'inherit' (read/search) or 'branch' (isolated git worktree with write/edit tools)"},
            required_params=("role", "task"),
            handler=subagent_run,
        )
    )
    registry.register(
        ToolSpec(
            name="PARALLEL_WORKFLOW",
            category="agent",
            description="Fan out 2-6 independent subagent tasks in parallel and optionally synthesize them",
            parameters={"tasks": "list of {'role': '...', 'task': '...'} objects", "synthesize_goal": "optional goal to merge worker outputs"},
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
