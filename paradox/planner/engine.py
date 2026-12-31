"""Multi-step AI task planner with live progress events and confirmation gating."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable

from paradox.ai.base import ChatMessage
from paradox.ai.router import ModelRouter
from paradox.planner.ril import parse_ril_plan, ril_instructions
from paradox.tools.base import ToolRegistry, ToolResult

_PLAN_FENCE_RE = re.compile(r"```(?:paradox-plan|json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", re.IGNORECASE)

_APPROVE_WORDS = {
    "yes", "yeah", "yep", "sure", "ok", "okay", "confirm", "approved", "approve",
    "proceed", "go ahead", "do it", "seri", "sari", "aama", "pannu", "pannunga",
}
_REJECT_WORDS = {
    "no", "nope", "nah", "cancel", "abort", "stop", "reject", "deny", "don't",
    "dont", "vendam", "vendaam", "illa", "niruthu",
}

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass
class PlannedStep:
    """One step inside an active multi-step task plan."""

    index: int
    tool: str
    args: dict[str, Any]
    reason: str = ""
    status: str = "pending"  # pending | running | done | failed | awaiting_confirmation | cancelled
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    id: str = ""
    depends_on: list[str] = field(default_factory=list)


_STEP_REF_RE = re.compile(r"\$([a-zA-Z_][a-zA-Z0-9_]*)(?:\.([a-zA-Z0-9_\[\].-]+))?")
_SERIAL_TOOLS = {
    "CLICK_SCREEN",
    "BATCH_INPUT",
    "SKYDIVE_CURSOR_TASK",
    "DRAG_MOUSE",
    "DRAW_PATH",
    "TYPE_TEXT",
    "PRESS_KEY",
    "SCROLL",
    "SCREEN_TYPE_ANSWER",
    "WORKSPACE_TILE",
    "BROWSER_INTERACT",
    "WHATSAPP_SEND",
    "APP_CLICK_ELEMENT",
    "APP_TYPE_INTO",
}


def _step_to_batch_action(step: PlannedStep, resolved_args: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a pure coordinate/keyboard step into a batch_actions entry when eligible."""
    t = (step.tool or "").upper()
    if t == "MOVE_MOUSE" and "x" in resolved_args and "y" in resolved_args:
        return {"action": "move_mouse", "args": {"x": int(resolved_args["x"]), "y": int(resolved_args["y"])}}
    if t == "CLICK_SCREEN" and not str(resolved_args.get("target") or "").strip() and "x" in resolved_args and "y" in resolved_args:
        btn = str(resolved_args.get("button") or "left").strip().lower()
        return {
            "action": "click",
            "args": {
                "x": int(resolved_args["x"]),
                "y": int(resolved_args["y"]),
                "button": "left" if btn == "double" else btn,
                "double": btn == "double",
                "fast": True,
            },
        }
    if t == "TYPE_TEXT" and isinstance(resolved_args.get("text"), str):
        txt = resolved_args["text"]
        return {"action": "type_text", "args": {"text": txt, "paste_fast": len(txt) >= 128 and "\n" in txt}}
    if t == "PRESS_KEY" and (resolved_args.get("keys") or resolved_args.get("chord")):
        k = str(resolved_args.get("keys") or resolved_args.get("chord"))
        return {"action": "press_key", "args": {"keys": k, "repeat": int(resolved_args.get("repeat", 1))}}
    if t == "SCROLL":
        return {
            "action": "scroll",
            "args": {
                "direction": str(resolved_args.get("direction") or "down"),
                "amount": int(resolved_args.get("steps", resolved_args.get("amount", 3))),
            },
        }
    if t == "WAIT_SETTLE":
        return {"action": "sleep_ms", "args": {"ms": max(0, min(5000, int(resolved_args.get("ms", 100))))}}
    return None


def _extract_step_ref(step: PlannedStep, path: str | None) -> Any:
    if not path:
        return step.data if step.data else step.summary
    if path == "summary":
        return step.summary
    if path == "data":
        return step.data
    cur: Any = {"data": step.data} if path.startswith("data.") else step.data
    for part in path.split("."):
        m_idx = re.match(r"^([^\[\]]+)(?:\[(\d+)\])?$", part)
        if not m_idx:
            return None
        key, idx_s = m_idx.group(1), m_idx.group(2)
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        else:
            return None
        if idx_s is not None:
            if isinstance(cur, (list, tuple)) and int(idx_s) < len(cur):
                cur = cur[int(idx_s)]
            else:
                return None
    return cur


def _infer_step_deps(args: dict[str, Any]) -> list[str]:
    deps: list[str] = []
    def _walk(val: Any) -> None:
        if isinstance(val, str):
            for m in _STEP_REF_RE.finditer(val):
                sid = m.group(1)
                if sid not in deps:
                    deps.append(sid)
        elif isinstance(val, dict):
            for v in val.values():
                _walk(v)
        elif isinstance(val, list):
            for v in val:
                _walk(v)
    _walk(args)
    return deps


def resolve_step_args(args: dict[str, Any], completed_by_id: dict[str, PlannedStep]) -> dict[str, Any]:
    """Resolve $step1.data.url / $step1.summary references from prior completed steps."""
    def _resolve_val(val: Any) -> Any:
        if isinstance(val, str):
            full_m = _STEP_REF_RE.fullmatch(val.strip())
            if full_m and full_m.group(1) in completed_by_id:
                extracted = _extract_step_ref(completed_by_id[full_m.group(1)], full_m.group(2))
                return extracted if extracted is not None else val
            def _sub(m: re.Match[str]) -> str:
                sid, path = m.group(1), m.group(2)
                if sid not in completed_by_id:
                    return m.group(0)
                extracted = _extract_step_ref(completed_by_id[sid], path)
                return str(extracted) if extracted is not None else m.group(0)
            return _STEP_REF_RE.sub(_sub, val)
        if isinstance(val, dict):
            return {k: _resolve_val(v) for k, v in val.items()}
        if isinstance(val, list):
            return [_resolve_val(v) for v in val]
        return val
    return {k: _resolve_val(v) for k, v in (args or {}).items()}


_SECRET_ARG_RE = re.compile(r"(password|passwd|secret|api[_-]?key|token)", re.IGNORECASE)


def _redact_step_args(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Redact secret-looking argument values before emitting task progress to UI/WS."""
    clean: dict[str, Any] = {}
    is_secret_env = tool.upper() == "SELF_UPDATE_ENV" and str(args.get("key", "")).upper() in {
        "EMAIL_APP_PASSWORD",
        "GEMINI_API_KEY",
        "NVIDIA_API_KEY",
    }
    for k, v in (args or {}).items():
        if _SECRET_ARG_RE.search(str(k)) or (is_secret_env and str(k) == "value"):
            clean[k] = "••••••••" if v else ""
        else:
            clean[k] = v
    return clean


@dataclass
class ActiveTask:
    """Tracks an executing or confirmation-paused multi-step plan."""

    task_id: str
    goal: str
    language: str
    source: str
    steps: list[PlannedStep]
    current_index: int = 0
    status: str = "running"  # running | awaiting_confirmation | completed | failed | cancelled
    confirmation_prompt: str | None = None
    recoveries_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        safe_steps: list[dict[str, Any]] = []
        for s in self.steps:
            item = asdict(s)
            item["args"] = _redact_step_args(s.tool, s.args)
            safe_steps.append(item)
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "status": self.status,
            "current_index": self.current_index,
            "confirmation_prompt": self.confirmation_prompt,
            "steps": safe_steps,
        }


def parse_confirmation_intent(text: str) -> bool | None:
    """Return True for approval, False for rejection, or None if unrelated."""
    norm = re.sub(r"[^\w\s']", "", text.lower()).strip()
    if not norm or len(norm.split()) > 5:
        return None
    if norm in _APPROVE_WORDS:
        return True
    if norm in _REJECT_WORDS:
        return False
    return None


def _try_repair_plan_json(raw: str) -> Any | None:
    """Repair minor LLM JSON brace mismatches (e.g., forgetting to close 'args' before 'reason')."""
    text = (raw or "").strip()
    start = text.find("{")
    if start < 0:
        return None
    text = text[start:]

    # Track unclosed delimiters outside strings and insert missing '}' before ']' or EOF.
    out: list[str] = []
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
            out.append(ch)
        elif ch in "}]":
            while stack and stack[-1] != ch:
                out.append(stack.pop())
            if stack and stack[-1] == ch:
                stack.pop()
                out.append(ch)
        else:
            out.append(ch)
    while stack:
        out.append(stack.pop())
    candidate = "".join(out)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


def _normalize_single_step(obj: dict[str, Any]) -> dict[str, Any] | None:
    tool_name = obj.get("tool") or obj.get("name")
    if not isinstance(tool_name, str) or not tool_name.strip():
        return None
    raw_args = obj.get("args") if "args" in obj else obj.get("arguments", {})
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except json.JSONDecodeError:
            raw_args = {}
    if not isinstance(raw_args, dict):
        raw_args = {}
    else:
        raw_args = dict(raw_args)
    nested_reason = raw_args.pop("reason", None)
    step: dict[str, Any] = {"tool": tool_name.strip(), "args": raw_args}
    if isinstance(obj.get("id"), str) and obj["id"].strip():
        step["id"] = obj["id"].strip()
    if isinstance(obj.get("depends_on"), list):
        step["depends_on"] = [str(d).strip() for d in obj["depends_on"] if str(d).strip()]
    reason = obj.get("reason") if isinstance(obj.get("reason"), str) else nested_reason
    if isinstance(reason, str) and reason.strip():
        step["reason"] = reason.strip()
    return step


def parse_plan_from_response(text: str) -> dict[str, Any] | None:
    """Extract a structured tool plan from PARADOX-RIL, <tool_call>, paradox-plan, or raw JSON."""
    ril_plan = parse_ril_plan(text)
    if ril_plan is not None:
        return ril_plan

    tag_matches = _TOOL_CALL_TAG_RE.findall(text or "")
    if tag_matches:
        steps: list[dict[str, Any]] = []
        for raw in tag_matches:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                step = _normalize_single_step(obj)
                if step:
                    steps.append(step)
        if steps:
            return {"goal": f"Execute {steps[0]['tool']}", "steps": steps[:8]}

    raw_json: str | None = None
    fenced = _PLAN_FENCE_RE.search(text or "")
    if fenced:
        raw_json = fenced.group(1)
    else:
        stripped = (text or "").strip()
        if stripped.startswith("```paradox-plan"):
            stripped = stripped[len("```paradox-plan"):].strip()
            if stripped.endswith("```"):
                stripped = stripped[:-3].strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            raw_json = stripped

    if not raw_json:
        return None

    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        start = raw_json.find("{")
        end = raw_json.rfind("}")
        parsed = None
        if start >= 0 and end > start:
            try:
                parsed = json.loads(raw_json[start : end + 1])
            except json.JSONDecodeError:
                parsed = None
        if parsed is None:
            parsed = _try_repair_plan_json(raw_json)
        if parsed is None:
            return None

    if not isinstance(parsed, dict):
        return None
    steps = parsed.get("steps")
    if parsed.get("mode") == "plan" or (isinstance(steps, list) and steps):
        if isinstance(steps, list) and all(isinstance(s, dict) and ("tool" in s or "name" in s) for s in steps):
            norm_steps = [ns for s in steps if (ns := _normalize_single_step(s)) is not None]
            if norm_steps:
                return {
                    "goal": str(parsed.get("goal") or "Execute requested task"),
                    "steps": norm_steps[:8],
                }
    single = _normalize_single_step(parsed)
    if single:
        return {"goal": f"Execute {single['tool']}", "steps": [single]}
    return None


def planner_instructions() -> str:
    """Instructions appended to the system prompt when tools are enabled."""
    return (
        "\n\nTASK PLANNING PROTOCOL:\n"
        "- For normal conversation, questions, coding help, or explanations, reply directly in natural language.\n"
        "- Whenever the user wants you to PERFORM an action using the available tools "
        "(e.g., open/close/find apps, inspect running windows & in-app UI elements, click buttons or type inside desktop apps via AT-SPI2, search/install/run CLI-Anything app harnesses via CLI_HUB_SEARCH/CLI_HUB_INSTALL/CLI_APP_RUN, control Spotify/VLC/Chrome media playback via MPRIS2, launch apps with files/folders/URLs, minimize/maximize/focus windows, save/run reusable workflow macros, inspect the tool audit log, open settings, find/open/create/copy/move/rename files or folders, "
        "read PDFs, create assignments/case studies/PowerPoint presentations (.pptx), summarize YouTube transcripts, create or live-edit 3D models in Blender (BLENDER_CREATE/BLENDER_LIVE), search Google/YouTube/Web, interact with webpages via Playwright (BROWSER_INTERACT), "
        "read or write your clipboard (CLIPBOARD_READ/CLIPBOARD_WRITE), check system info, set/list reminders, schedule daily routines, check/add calendar events, configure PipeWire echo filter, launch the floating tray mini-dock (TRAY_LAUNCH), or bind global hotkey, run developer git/pytest diagnostics, capture/analyze the screen, click/type/scroll/press keys, solve a visible practice question & type/paste into the answer box via SCREEN_TYPE_ANSWER (confirmation-gated), "
        "take a camera photo or explain handwritten notes/diagrams in study mode (CAMERA_STUDY), read text via OCR, check/send WhatsApp messages or emails (confirmation-gated), inspect or update your own configuration/email/settings/memories (SELF_GET_CONFIG, SELF_CONFIGURE_EMAIL, SELF_UPDATE_SETTINGS, SELF_UPDATE_ENV, MEMORY_SAVE, MEMORY_DELETE), or inspect/control connected Android phones via ADB), "
        "respond IMMEDIATELY with ONLY a JSON plan inside a ```paradox-plan``` block (starting on the very first character with ZERO introductory sentence or explanation before it):\n"
        "```paradox-plan\n"
        '{"mode": "plan", "goal": "short summary", "steps": [{"tool": "TOOL_NAME", "args": {"arg": "val"}, "reason": "why"}]}\n'
        "```\n"
        "- Break complex build, debug, or multi-part requests into 3-5 ordered steps (e.g. inspect -> build/edit -> test/verify -> open/report) rather than guessing in one step; after each observation round, verify or fix before finishing.\n"
        "- Split compound desktop requests into clean atomic steps — NEVER pass a full sentence as app_name! For example:\n"
        "  * 'open chrome and search youtube' -> OPEN_APP(app_name='chrome'), WAIT_SETTLE(ms=800), OPEN_URL(url='https://www.youtube.com') (or YOUTUBE_SEARCH).\n"
        "  * 'open whatsapp and send hi logith' -> OPEN_APP(app_name='whatsapp'), WAIT_SETTLE(ms=1200), VISION_ANALYSIS, then CLICK_SCREEN/TYPE_TEXT + PRESS_KEY('enter').\n"
        "- CURSOR-FIRST POLICY (Skydive Mode): Whenever a paired target PC is connected and the user asks for ANY desktop/GUI action (opening apps from taskbar/Start/desktop, clicking buttons, searching in browser, filling forms, scrolling, switching tabs, interacting with apps), ALWAYS use SKYDIVE_CURSOR_TASK(goal=...) or explicit cursor actions (MOVE_MOUSE, CLICK_SCREEN, BATCH_INPUT, DRAG_MOUSE, TYPE_TEXT, PRESS_KEY, SCROLL) FIRST — do NOT bypass the cursor with hidden background shell launches unless cursor control fails or the user explicitly asks for a terminal command.\n"
        "- Use MOVE_MOUSE(x, y) to move the cursor directly, CLICK_SCREEN(target=..., or x/y, button='left'|'right'|'double', fast=true), BATCH_INPUT(steps=[...]) for multi-step cursor/keyboard sequences in one round-trip, SCROLL(direction, steps), TYPE_TEXT(text), and PRESS_KEY(keys).\n"
        "- Use RUN_TERMINAL(command=..., session_id='default', cwd=...) to run shell/PowerShell/bash commands directly on the paired target PC (persistent working directory; read-only commands execute immediately, mutating commands ask confirmation, catastrophic commands are blocked).\n"
        "- Use DRAG_MOUSE / DRAW_PATH for drawing, painting, sliders, or canvas shapes (NEVER use TYPE_TEXT to pretend to draw, and NEVER call BLENDER_LIVE/BLENDER_CREATE for 2D Paint drawings — only for explicit Blender/3D requests!). For Paint/canvas tasks, FIRST call VISION_ANALYSIS and read the exact `canvas_bounds` ([x_min, y_min, x_max, y_max]) returned in its output — keep ALL draw/click coordinates strictly inside those measured canvas bounds with at least 20px margin from every edge (never guess coordinates!).\n"
        "- For SWITCH_WINDOW, always pass `title_query` (e.g. `{\"title_query\": \"Paint\"}`).\n"
        "- When opening a URL in the user's active browser on a paired laptop, use OPEN_APP(app_name='chrome', target='https://...') OR focus browser (SWITCH_WINDOW), press ctrl+l, then TYPE_TEXT + PRESS_KEY('enter') — do NOT use BROWSER_INTERACT (cloud VM Playwright) unless the user asks to scrape/research data.\n"
        "- If SCREENSHOT or CLICK_SCREEN shows the PARADOX companion window or wrong app covering the target, call SWITCH_WINDOW (e.g. 'Paint') before retrying.\n"
        "- Never claim a drawing or visual UI change succeeded if screen_changed is false or without verifying via VISION_ANALYSIS!\n"
        "- When context says 'Architecture: Cloud Brain + Paired Laptop Body', ALL desktop/cursor/keyboard/app/URL/clipboard/file actions target ONLY the paired laptop — never emit cloud-VM-only Linux tools (APP_INSPECT_UI, MEDIA_CONTROL, TRAY_LAUNCH, HOTKEY_SETUP, AUDIO_ECHO_FILTER, FOCUS_MODE, WORKSPACE_PROFILE, WHATSAPP_SEND). For WhatsApp messaging on the paired laptop, open the laptop WhatsApp app (OPEN_APP('whatsapp')), inspect via VISION_ANALYSIS, click the search box, type the contact name + enter, open the chat, and type the message (ask before pressing Enter to send!). If the laptop is DISCONNECTED, tell the user to reconnect the desktop companion instead of calling desktop tools.\n"
        "- Never call CLI_HUB_INSTALL to install Linux GUI desktop apps (Chromium, Chrome, Firefox, Files, VS Code, etc.) — CLI_HUB_INSTALL only installs HKUDS/CLI-Anything Python wrappers listed by CLI_HUB_SEARCH.\n"
        "- If system telemetry shows 'Mode: Headless (no GUI desktop)', do NOT emit GUI/desktop tools (OPEN_APP, APP_OPEN_TARGET, OPEN_SYSTEM_SETTINGS, OPEN_FILE, TYPE_TEXT, CLICK_SCREEN, SCREENSHOT); use headless tools instead (FIND_FILE, READ_TEXT_FILE, CREATE_DOCUMENT, CODE_EXEC with arg 'code', SYSTEM_INFO, WEB_SEARCH, READ_WEBPAGE, BROWSE_PAGE), and explain honestly when a desktop GUI action is unavailable in this container.\n"
        "- For browsers (Google Chrome) or search boxes visible on screen, prefer CLICK_SCREEN (on the visible search box) + TYPE_TEXT (+ PRESS_KEY 'enter' to submit), or PRESS_KEY 'ctrl+l' + TYPE_TEXT + PRESS_KEY 'enter' for the Chrome address bar; never pass placeholder strings like 'PASTE_FROM_CLIPBOARD' (read clipboard with CLIPBOARD_READ first if needed).\n"
        "- Do NOT fabricate tool results; emit the plan and the runtime will execute and verify every step."
        + ril_instructions()
    )


class TaskPlanner:
    """Plans, executes, gates confirmations, and verifies multi-step tool workflows."""

    def __init__(self, *, registry: ToolRegistry, router: ModelRouter) -> None:
        self.registry = registry
        self.router = router
        self.pending_task: ActiveTask | None = None
        self.last_task: ActiveTask | None = None

    async def _emit(self, on_event: EventCallback | None, event: str, payload: dict[str, Any]) -> None:
        if on_event is not None:
            await on_event(event, payload)

    async def run_plan(
        self,
        *,
        goal: str,
        raw_steps: list[dict[str, Any]],
        language: str,
        source: str,
        system_prompt: str,
        on_event: EventCallback | None = None,
        skip_llm_summary: bool = False,
    ) -> tuple[ActiveTask, str]:
        """Create and run an ActiveTask through the tool registry."""
        steps: list[PlannedStep] = []
        for idx, s in enumerate(raw_steps):
            step_args = dict(s.get("args") or {})
            sid = str(s.get("id") or f"step{idx + 1}")
            explicit_deps = [str(d) for d in (s.get("depends_on") or []) if str(d).strip()]
            inferred_deps = _infer_step_deps(step_args)
            merged_deps = list(dict.fromkeys([*explicit_deps, *inferred_deps]))
            steps.append(
                PlannedStep(
                    index=idx,
                    tool=str(s.get("tool", "")).upper(),
                    args=step_args,
                    reason=str(s.get("reason") or ""),
                    id=sid,
                    depends_on=merged_deps,
                )
            )
        task = ActiveTask(
            task_id=uuid.uuid4().hex[:10],
            goal=goal,
            language=language,
            source=source,
            steps=steps,
        )
        self.last_task = task
        await self._emit(on_event, "task_update", task.to_dict())
        return await self._continue_task(
            task,
            system_prompt=system_prompt,
            on_event=on_event,
            skip_llm_summary=skip_llm_summary,
        )

    async def resolve_confirmation(
        self,
        *,
        approved: bool,
        system_prompt: str,
        on_event: EventCallback | None = None,
    ) -> tuple[ActiveTask | None, str]:
        """Resume or cancel the currently paused confirmation-gated task."""
        task = self.pending_task
        if task is None:
            return None, "There is no pending action waiting for confirmation."

        self.pending_task = None
        step = task.steps[task.current_index]

        if not approved:
            step.status = "cancelled"
            step.summary = "Cancelled by user."
            for rem in task.steps[task.current_index + 1:]:
                rem.status = "cancelled"
            task.status = "cancelled"
            task.confirmation_prompt = None
            await self._emit(on_event, "task_update", task.to_dict())
            reply = await self._summarize_task(task, system_prompt=system_prompt)
            return task, reply

        # Execute the confirmed step
        task.status = "running"
        task.confirmation_prompt = None
        step.status = "running"
        await self._emit(on_event, "task_update", task.to_dict())

        completed_by_id = {s.id: s for s in task.steps if s.status in {"done", "recovered"} and s.id}
        res: ToolResult = await self._execute_step_with_retry(step, completed_by_id, confirmed=True)
        step.data = res.data
        step.summary = res.summary
        if not res.ok:
            step.status = "failed"
            task.status = "failed"
            await self._emit(on_event, "task_update", task.to_dict())
            reply = await self._summarize_task(task, system_prompt=system_prompt)
            return task, reply

        step.status = "done"
        task.current_index += 1
        await self._emit(on_event, "task_update", task.to_dict())
        return await self._continue_task(
            task,
            system_prompt=system_prompt,
            on_event=on_event,
        )

    async def _execute_step_with_retry(self, step: PlannedStep, completed_by_id: dict[str, PlannedStep], *, confirmed: bool = False) -> ToolResult:
        resolved_args = resolve_step_args(step.args, completed_by_id)
        if step.tool == "WAIT_SETTLE":
            ms = max(50, min(5000, int(resolved_args.get("ms") or 250)))
            await asyncio.sleep(ms / 1000.0)
            return ToolResult(ok=True, tool="WAIT_SETTLE", summary=f"Waited {ms}ms for UI settle.", data={"ms": ms})
        spec = self.registry.get(step.tool)
        retries = spec.max_retries if spec else 0
        res = await self.registry.execute(step.tool, resolved_args, confirmed=confirmed)
        for _ in range(retries):
            if res.ok or res.requires_confirmation:
                break
            await asyncio.sleep(0.2)
            res = await self.registry.execute(step.tool, resolved_args, confirmed=confirmed)
        return res

    async def _continue_task(
        self,
        task: ActiveTask,
        *,
        system_prompt: str,
        on_event: EventCallback | None = None,
        skip_llm_summary: bool = False,
    ) -> tuple[ActiveTask, str]:
        while True:
            done_ids = {s.id for s in task.steps if s.status in {"done", "recovered"} and s.id}
            pending = [s for s in task.steps if s.status == "pending"]
            if not pending:
                break

            ready = [s for s in pending if all(dep in done_ids for dep in s.depends_on)]
            if not ready:
                # Fallback to sequential next pending if dependency graph has an unresolvable/cyclic ref
                ready = [pending[0]]

            # Group parallel-safe ready steps; serial/UI tools run one at a time in order
            batch: list[PlannedStep] = []
            for st in ready:
                spec = self.registry.get(st.tool)
                is_par = (spec.parallel_safe if spec else True) and st.tool not in _SERIAL_TOOLS
                if not batch:
                    batch.append(st)
                    if not is_par:
                        break
                elif is_par:
                    batch.append(st)

            completed_by_id = {s.id: s for s in task.steps if s.status in {"done", "recovered"} and s.id}

            # Auto-coalesce consecutive pure cursor/keyboard steps into one BATCH_INPUT RPC when available.
            if (
                len(batch) == 1
                and self.registry.get("BATCH_INPUT") is not None
                and _step_to_batch_action(batch[0], resolve_step_args(batch[0].args, completed_by_id)) is not None
            ):
                coalesced_steps: list[PlannedStep] = [batch[0]]
                coalesced_actions: list[dict[str, Any]] = [
                    _step_to_batch_action(batch[0], resolve_step_args(batch[0].args, completed_by_id))  # type: ignore[list-item]
                ]
                start_idx = batch[0].index
                for nxt in task.steps[start_idx + 1 :]:
                    if nxt.status != "pending":
                        break
                    if any(dep not in done_ids for dep in nxt.depends_on):
                        break
                    act_item = _step_to_batch_action(nxt, resolve_step_args(nxt.args, completed_by_id))
                    if act_item is None:
                        break
                    coalesced_steps.append(nxt)
                    coalesced_actions.append(act_item)
                    if len(coalesced_steps) >= 16:
                        break
                if len(coalesced_steps) >= 2:
                    for st in coalesced_steps:
                        st.status = "running"
                    task.current_index = coalesced_steps[0].index
                    await self._emit(on_event, "task_update", task.to_dict())
                    b_res = await self.registry.execute(
                        "BATCH_INPUT",
                        {"steps": coalesced_actions, "stop_on_error": True, "capture_after": False},
                        confirmed=True,
                    )
                    if b_res.ok:
                        for st in coalesced_steps:
                            st.status = "done"
                            st.summary = b_res.summary
                            st.data = b_res.data
                        task.current_index = coalesced_steps[-1].index + 1
                        await self._emit(on_event, "task_update", task.to_dict())
                        continue
                    # Fall back to normal per-step execution if BATCH_INPUT is unavailable (e.g., local cloud mode).
                    for st in coalesced_steps:
                        st.status = "pending"

            for st in batch:
                st.status = "running"
            task.current_index = batch[0].index
            await self._emit(on_event, "task_update", task.to_dict())

            results = await asyncio.gather(
                *(self._execute_step_with_retry(st, completed_by_id, confirmed=False) for st in batch)
            )

            paused_step: PlannedStep | None = None
            paused_prompt: str | None = None
            failed_step: PlannedStep | None = None

            for st, res in zip(batch, results):
                st.data = res.data
                st.summary = res.summary
                if res.requires_confirmation and paused_step is None:
                    st.status = "awaiting_confirmation"
                    paused_step = st
                    paused_prompt = res.confirmation_prompt or f"Approve {st.tool}?"
                elif res.requires_confirmation:
                    st.status = "pending"
                elif not res.ok:
                    st.status = "failed"
                    if failed_step is None:
                        failed_step = st
                else:
                    st.status = "done"

            if paused_step is not None:
                task.current_index = paused_step.index
                task.status = "awaiting_confirmation"
                task.confirmation_prompt = paused_prompt
                self.pending_task = task
                await self._emit(on_event, "task_update", task.to_dict())
                return task, f"{task.confirmation_prompt} Say 'yes' or click Approve to continue, or 'cancel' to abort."

            if failed_step is not None:
                recovered = await self._attempt_recovery(task, failed_step, system_prompt=system_prompt)
                if recovered:
                    failed_step.status = "recovered"
                    task.recoveries_used += 1
                    insert_at = failed_step.index + 1
                    for i, rec in enumerate(recovered):
                        if not rec.id:
                            rec.id = f"rec_{task.recoveries_used}_{i + 1}"
                    task.steps[insert_at:insert_at] = recovered
                    for idx, st in enumerate(task.steps):
                        st.index = idx
                    await self._emit(on_event, "task_update", task.to_dict())
                    continue

                task.status = "failed"
                await self._emit(on_event, "task_update", task.to_dict())
                reply = await self._summarize_task(task, system_prompt=system_prompt)
                return task, reply

            task.current_index = max(st.index for st in batch) + 1
            await self._emit(on_event, "task_update", task.to_dict())

        task.status = "completed"
        await self._emit(on_event, "task_update", task.to_dict())
        if skip_llm_summary and task.language == "english":
            fast_summary = " ".join(s.summary for s in task.steps if s.summary).strip()
            if fast_summary:
                return task, fast_summary
        reply = await self._summarize_task(task, system_prompt=system_prompt)
        return task, reply

    _TERMINAL_FAILURE_MARKERS = (
        "headless environment",
        "no gui display",
        "not configured",
        "missing credentials",
        "safety_probe:",
        "blocked by safety probe",
        "access outside user home",
        "protected system process",
        "not installed in the active environment",
    )

    @staticmethod
    def _is_relevant_recovery(
        task: ActiveTask,
        failed_step: PlannedStep,
        candidate: dict[str, Any],
        *,
        allow_same_as_failed: bool = False,
    ) -> bool:
        """Reject identical leading loops and stale/unrelated WEB_SEARCH fallbacks."""
        cand_tool = str(candidate.get("tool", "")).upper()
        cand_args = dict(candidate.get("args") or {})
        if not allow_same_as_failed and cand_tool == failed_step.tool and cand_args == failed_step.args:
            return False
        if cand_tool == "WEB_SEARCH":
            query = str(cand_args.get("query") or "").lower()
            context_txt = " ".join(
                [task.goal, json.dumps(failed_step.args, default=str)]
            ).lower()
            stop = {"the", "and", "for", "with", "that", "this", "from", "open", "app", "file", "you", "are", "env", "your"}
            q_toks = {t for t in re.findall(r"[a-z0-9]{3,}", query) if t not in stop}
            c_toks = {t for t in re.findall(r"[a-z0-9]{3,}", context_txt) if t not in stop}
            if not q_toks or not (q_toks & c_toks):
                return False
        return True

    async def _attempt_recovery(
        self,
        task: ActiveTask,
        failed_step: PlannedStep,
        *,
        system_prompt: str,
    ) -> list[PlannedStep] | None:
        """Ask the AI planner for at most one adaptive 1-2 step recovery when a step fails."""
        if task.recoveries_used >= 1:
            return None
        fail_low = (failed_step.summary or "").lower()
        if any(marker in fail_low for marker in self._TERMINAL_FAILURE_MARKERS):
            return None
        prompt = (
            f"Step {failed_step.index + 1} ({failed_step.tool}) failed while trying to achieve goal '{task.goal}'.\n"
            f"Args: {json.dumps(failed_step.args, default=str)}\n"
            f"Error/Summary: {failed_step.summary}\n\n"
            "If a DIFFERENT safe prerequisite or fallback tool directly relevant to this EXACT goal can recover cleanly, "
            "output ONLY a ```paradox-plan``` JSON block with 1-2 recovery steps. "
            "Never substitute an unrelated search from earlier conversation. "
            "If no safe recovery makes sense (e.g. missing credentials, headless container, or impossible action), reply ONLY: NO_RECOVERY"
        )
        lean_sys = (
            "You are PARADOX's recovery planner. Output ONLY a ```paradox-plan``` JSON block "
            "for a directly relevant safe recovery, or NO_RECOVERY. Never echo unrelated past topics."
        )
        try:
            resp = await self.router.generate(
                system_prompt=lean_sys,
                messages=[ChatMessage(role="user", content=prompt)],
            )
            plan = parse_plan_from_response(resp.text)
            if not plan or not plan.get("steps"):
                return None
            first = plan["steps"][0]
            if not self._is_relevant_recovery(task, failed_step, first, allow_same_as_failed=False):
                return None
            base_idx = failed_step.index + 1
            return [
                PlannedStep(
                    index=base_idx + i,
                    tool=str(s.get("tool", "")).upper(),
                    args=dict(s.get("args") or {}),
                    reason=str(s.get("reason") or "Adaptive recovery step"),
                )
                for i, s in enumerate(plan["steps"][:2])
                if self._is_relevant_recovery(task, failed_step, s, allow_same_as_failed=(i > 0))
            ] or None
        except Exception:
            return None

    async def _summarize_task(self, task: ActiveTask, *, system_prompt: str) -> str:
        """Ask the AI brain to report the verified outcome naturally in the user's language."""
        step_report = [
            {
                "step": s.index + 1,
                "tool": s.tool,
                "status": s.status,
                "summary": s.summary,
                "data": s.data,
            }
            for s in task.steps
        ]
        summary_prompt = (
            "The action finished. Based ONLY on the verified results below, tell Logith what happened naturally like a close friend/co-builder "
            "(not a robotic status report—don't dump raw tool names or JSON). Reply in his language (English, Tamil, or Tanglish). "
            "STRICT GROUNDING: Mention ONLY actions, objects, errors, and observations explicitly present in RESULTS below. "
            "NEVER invent extra elements (e.g. sun, door, palette, timeouts) that are not in RESULTS. "
            "If STATUS is failed, OR if ANY step has status='failed', done=false, audit.pass=false, timed_out=true, exit_code!=0, "
            "or 'WARNING: screen pixels did NOT visibly change', you MUST clearly say it did NOT complete/verify — "
            "state audit.observed / audit.missing or the exact exit code/error honestly and NEVER claim 'mission accomplished'.\n\n"
            f"GOAL: {task.goal}\n"
            f"STATUS: {task.status}\n"
            f"RESULTS:\n{json.dumps(step_report, indent=2, default=str)[:4500]}"
        )
        lean_system = (
            "You are PARADOX, Logith's best friend and co-builder. "
            "Share verified outcomes warmly, concisely, and naturally without sounding like a formal report."
        )
        try:
            resp = await self.router.generate(
                system_prompt=lean_system,
                messages=[ChatMessage(role="user", content=summary_prompt)],
            )
            return resp.text
        except Exception:
            # Deterministic fallback summary if the LLM summary call fails
            lines = [f"{s.tool}: {s.summary}" for s in task.steps if s.summary]
            return " | ".join(lines) or f"Task {task.status}."
