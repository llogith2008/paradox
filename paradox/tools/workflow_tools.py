"""Phase 6 Custom Workflow Macros and Tool Audit Log tools."""

from __future__ import annotations

import json
from typing import Any

from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec


def register_workflow_tools(registry: ToolRegistry, store: Any) -> None:
    """Register reusable MACRO_* tools and AUDIT_LOG transparency viewer."""

    def macro_save(name: str, steps: Any, description: str = "") -> ToolResult:
        if store is None or not hasattr(store, "save_macro"):
            return ToolResult(ok=False, tool="MACRO_SAVE", summary="Macro store unavailable.", error="No store.")
        parsed_steps = steps
        if isinstance(steps, str):
            try:
                parsed_steps = json.loads(steps)
            except json.JSONDecodeError as exc:
                return ToolResult(ok=False, tool="MACRO_SAVE", summary=f"Invalid steps JSON: {exc}", error="Invalid JSON.")
        if not isinstance(parsed_steps, list) or not all(isinstance(s, dict) and "tool" in s for s in parsed_steps):
            return ToolResult(
                ok=False,
                tool="MACRO_SAVE",
                summary="steps must be a list of {'tool': 'TOOL_NAME', 'args': {...}} objects.",
                error="Invalid steps format.",
            )
        saved = store.save_macro(name=name, steps=parsed_steps, description=description)
        return ToolResult(
            ok=True,
            tool="MACRO_SAVE",
            summary=f"Saved reusable workflow macro '{saved['name']}' with {len(saved['steps'])} step(s).",
            data={"macro": saved},
        )

    def macro_list() -> ToolResult:
        if store is None or not hasattr(store, "list_macros"):
            return ToolResult(ok=False, tool="MACRO_LIST", summary="Macro store unavailable.", error="No store.")
        items = store.list_macros()
        names = ", ".join(f"{m['name']} ({len(m['steps'])} steps)" for m in items)
        return ToolResult(
            ok=True,
            tool="MACRO_LIST",
            summary=f"Found {len(items)} saved macro(s)" + (f": {names}." if names else "."),
            data={"macros": items},
        )

    def _subst_vars(val: Any, mapping: dict[str, Any]) -> Any:
        if isinstance(val, str):
            out = val
            for k, v in mapping.items():
                out = out.replace(f"{{{k}}}", str(v))
            return out
        if isinstance(val, list):
            return [_subst_vars(x, mapping) for x in val]
        if isinstance(val, dict):
            return {k: _subst_vars(v, mapping) for k, v in val.items()}
        return val

    async def macro_run(name: str, vars: Any = None) -> ToolResult:
        if store is None or not hasattr(store, "get_macro"):
            return ToolResult(ok=False, tool="MACRO_RUN", summary="Macro store unavailable.", error="No store.")
        macro = store.get_macro(name)
        if not macro:
            return ToolResult(ok=False, tool="MACRO_RUN", summary=f"No macro named '{name}' found.", error="Not found.")

        var_map: dict[str, Any] = {}
        if isinstance(vars, str) and vars.strip():
            try:
                parsed_vars = json.loads(vars)
                if isinstance(parsed_vars, dict):
                    var_map = parsed_vars
            except json.JSONDecodeError:
                pass
        elif isinstance(vars, dict):
            var_map = vars

        results: list[dict[str, Any]] = []
        for idx, step in enumerate(macro["steps"]):
            tool_name = str(step.get("tool", "")).upper()
            if tool_name == "MACRO_RUN":
                continue
            args = _subst_vars(dict(step.get("args") or {}), var_map) if var_map else dict(step.get("args") or {})
            res = await registry.execute(tool_name, args, confirmed=False)
            results.append({"step": idx + 1, "tool": tool_name, "ok": res.ok, "summary": res.summary})
            if res.requires_confirmation:
                return ToolResult(
                    ok=False,
                    tool="MACRO_RUN",
                    summary=f"Macro '{macro['name']}' paused on step {idx + 1} ({tool_name}): {res.confirmation_prompt}",
                    requires_confirmation=True,
                    confirmation_prompt=res.confirmation_prompt,
                    data={"macro": macro["name"], "partial_results": results},
                )
            if not res.ok:
                return ToolResult(
                    ok=False,
                    tool="MACRO_RUN",
                    summary=f"Macro '{macro['name']}' stopped at step {idx + 1} ({tool_name}): {res.summary}",
                    error=res.error or res.summary,
                    data={"macro": macro["name"], "partial_results": results},
                )

        store.mark_macro_run(macro["name"])
        return ToolResult(
            ok=True,
            tool="MACRO_RUN",
            summary=f"Completed workflow macro '{macro['name']}' ({len(results)} step(s)).",
            data={"macro": macro["name"], "results": results},
        )

    def macro_delete(name: str, _confirmed: bool = False) -> ToolResult:
        if store is None or not hasattr(store, "get_macro"):
            return ToolResult(ok=False, tool="MACRO_DELETE", summary="Macro store unavailable.", error="No store.")
        macro = store.get_macro(name)
        if not macro:
            return ToolResult(ok=False, tool="MACRO_DELETE", summary=f"No macro named '{name}' found.", error="Not found.")
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="MACRO_DELETE",
                summary=f"Confirmation required to delete macro '{macro['name']}'.",
                requires_confirmation=True,
                confirmation_prompt=f"Delete saved workflow macro '{macro['name']}'?",
                data={"name": macro["name"]},
            )
        store.delete_macro(macro["name"])
        return ToolResult(ok=True, tool="MACRO_DELETE", summary=f"Deleted macro '{macro['name']}'.", data={"name": macro["name"]})

    def audit_log(limit: int = 15) -> ToolResult:
        if store is None or not hasattr(store, "list_audit_entries"):
            return ToolResult(ok=False, tool="AUDIT_LOG", summary="Audit log unavailable.", error="No store.")
        entries = store.list_audit_entries(limit=int(limit))
        return ToolResult(
            ok=True,
            tool="AUDIT_LOG",
            summary=f"Retrieved {len(entries)} recent executed tool audit entry(ies).",
            data={"entries": entries},
        )

    registry.register(
        ToolSpec(
            name="MACRO_SAVE",
            category="workflow",
            description="Save a named multi-step workflow macro (e.g. coding_setup, study_mode) to run anytime",
            parameters={"name": "short macro name", "steps": "list of {'tool': 'NAME', 'args': {...}}", "description": "optional description"},
            required_params=("name", "steps"),
            handler=macro_save,
        )
    )
    registry.register(
        ToolSpec(
            name="MACRO_LIST",
            category="workflow",
            description="List all saved reusable workflow macros",
            parameters={},
            handler=macro_list,
        )
    )
    registry.register(
        ToolSpec(
            name="MACRO_RUN",
            category="workflow",
            description="Execute a previously saved multi-step workflow macro by name (supports {var} placeholders)",
            parameters={"name": "macro name", "vars": "optional JSON object of {var: value} substitutions"},
            required_params=("name",),
            handler=macro_run,
        )
    )
    registry.register(
        ToolSpec(
            name="MACRO_DELETE",
            category="workflow",
            description="Delete a saved workflow macro (confirmation-gated)",
            parameters={"name": "macro name"},
            required_params=("name",),
            requires_confirmation=True,
            handler=macro_delete,
        )
    )
    registry.register(
        ToolSpec(
            name="AUDIT_LOG",
            category="workflow",
            description="Inspect the recent verified tool execution audit log",
            parameters={"limit": "number of entries (default 15)"},
            handler=audit_log,
        )
    )
