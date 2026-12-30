"""Core tool abstractions, argument validation, and dynamic tool registry."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable


@dataclass
class ToolResult:
    """Standardized output returned by every PARADOX tool."""

    ok: bool
    tool: str
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    requires_confirmation: bool = False
    confirmation_prompt: str | None = None

    def to_envelope(self) -> dict[str, Any]:
        """Return a normalized tool output envelope with status and UTC timestamp."""
        status = "ok" if self.ok else ("confirmation_required" if self.requires_confirmation else "error")
        return {
            "status": status,
            "tool": self.tool,
            "summary": self.summary,
            "data": self.data,
            "error": self.error,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


ToolHandler = Callable[..., ToolResult | Awaitable[ToolResult]]


@dataclass
class ToolSpec:
    """Definition of a single validated PARADOX tool."""

    name: str
    category: str
    description: str
    parameters: dict[str, str]
    handler: ToolHandler
    requires_confirmation: bool = False
    required_params: tuple[str, ...] = ()
    parallel_safe: bool = True
    max_retries: int = 0
    timeout_sec: float = 0.0
    json_schema: dict[str, Any] | None = None

    def to_schema_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "parameters": self.parameters,
            "required": list(self.required_params),
            "requires_confirmation": self.requires_confirmation,
        }

    def to_json_schema(self) -> dict[str, Any]:
        """Return an OpenAI/Gemini-compatible JSON Schema tool definition."""
        if self.json_schema is not None:
            return {
                "name": self.name,
                "description": self.description,
                "parameters": self.json_schema,
            }
        props: dict[str, Any] = {}
        for k, desc in self.parameters.items():
            low = str(desc).lower()
            if any(w in low for w in ("true/false", "boolean", "bool")):
                ptype = "boolean"
            elif any(w in low for w in ("pixel", "max ", "number of", "count", "steps", "index", "port")):
                ptype = "integer"
            elif low.startswith("list of") or "array" in low:
                ptype = "array"
            else:
                ptype = "string"
            props[k] = {"type": ptype, "description": str(desc)}
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": list(self.required_params),
            },
        }


class ToolRegistry:
    """Validates, describes, and executes registered Phase 2A tools."""

    def __init__(self, on_executed: Callable[[ToolSpec, dict[str, Any], ToolResult], None] | None = None) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._on_executed = on_executed

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name.upper()] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name.upper())

    def list_tools(self) -> list[dict[str, Any]]:
        return [spec.to_schema_dict() for spec in self._tools.values()]

    _CORE_TOOLS = (
        "OPEN_APP",
        "APP_OPEN_TARGET",
        "SWITCH_WINDOW",
        "WORKSPACE_TILE",
        "WEB_SEARCH",
        "YOUTUBE_PLAY",
        "SCREENSHOT",
        "CLICK_SCREEN",
        "DRAG_MOUSE",
        "DRAW_PATH",
        "TYPE_TEXT",
        "PRESS_KEY",
        "SYSTEM_INFO",
        "MEMORY_SAVE",
    )

    _CATEGORY_KEYWORDS = {
        "web": ("web", "google", "search", "youtube", "url", "link", "site", "browser", "chrome", "page", "watch", "play", "bookmark", "chapter"),
        "app": ("open", "close", "app", "window", "switch", "focus", "settings", "chrome", "whatsapp", "terminal", "files"),
        "apps": ("window", "tile", "split", "left", "right", "media", "spotify", "vlc", "music", "play", "pause", "click", "type", "ui"),
        "vision": ("screen", "screenshot", "see", "visible", "answer", "ocr", "solve", "type", "click", "recall", "earlier", "translate", "draw", "paint", "canvas", "sketch", "mspaint"),
        "input": ("click", "type", "press", "key", "scroll", "shortcut", "enter", "paste", "draw", "drag", "paint", "mspaint", "sketch", "canvas", "stroke", "line", "shape", "rectangle", "circle", "house", "brush"),
        "file": ("file", "folder", "find", "copy", "move", "read", "note", "document", "text", "organize", "cleanup"),
        "document": ("pdf", "ppt", "presentation", "slides", "assignment", "case", "study", "report", "rename", "flashcard", "quiz", "lecture", "merge", "split"),
        "blender": ("blender", "3d", "model", "mesh", "cup", "render", "blend", "scene"),
        "communication": ("whatsapp", "email", "mail", "send", "message", "contact", "inbox", "digest", "unread"),
        "phone": ("phone", "android", "adb", "mobile", "device", "swipe", "tap", "call", "notification", "emergency", "vip"),
        "calendar": ("calendar", "event", "schedule", "meeting", "today", "tomorrow"),
        "routine": ("routine", "briefing", "daily", "morning"),
        "reminder": ("remind", "reminder", "alarm", "pomodoro", "timer", "habit", "streak"),
        "system": ("battery", "cpu", "ram", "disk", "system", "clipboard", "history", "echo", "hotkey", "dock", "tray", "focus", "workspace", "profile", "backup", "volume", "mute", "brightness", "qr", "template", "watchdog", "cleanup", "calc", "convert"),
        "camera": ("camera", "webcam", "photo", "notes", "study"),
        "self_config": ("config", "settings", "model", "voice", "env", "email"),
        "developer": ("git", "pytest", "test", "code", "diagnose", "repo", "game", "app", "project", "scaffold", "edit", "plugin", "github", "build", "create", "website", "webpage", "html", "css", "js", "update", "upgrade", "modify", "patch", "server", "api", "webhook", "csv", "sqlite", "doctor", "snippet"),
        "workflow": ("macro", "audit", "workflow"),
        "memory": ("remember", "memory", "forget", "note"),
    }

    def _select_specs(self, query: str = "", max_tools: int = 0) -> list[ToolSpec]:
        specs = list(self._tools.values())
        if query.strip() and max_tools > 0 and len(specs) > max_tools:
            import re as _re

            tokens = {t for t in _re.findall(r"[a-z0-9_]+", query.lower()) if len(t) >= 2}
            core_set = set(self._CORE_TOOLS)
            scored: list[tuple[float, ToolSpec]] = []
            for spec in specs:
                score = 2.0 if spec.name in core_set else 0.0
                hay = f"{spec.name} {spec.category} {spec.description}".lower()
                for tok in tokens:
                    if tok in spec.name.lower():
                        score += 5.0
                    elif tok in hay:
                        score += 2.5
                cat_kws = self._CATEGORY_KEYWORDS.get(spec.category, ())
                if any(tok in cat_kws for tok in tokens):
                    score += 3.0
                scored.append((score, spec))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            specs = [pair[1] for pair in scored[:max_tools]]
        return specs

    def to_tool_schemas(self, query: str = "", max_tools: int = 24) -> list[dict[str, Any]]:
        """Return shortlisted JSON Schema tool declarations for native function calling."""
        return [spec.to_json_schema() for spec in self._select_specs(query, max_tools)]

    def prompt_catalog(self, query: str = "", max_tools: int = 0) -> str:
        """Format available tools concisely, optionally shortlisting top-K relevant tools for speed."""
        specs = self._select_specs(query, max_tools)

        lines: list[str] = []
        for spec in specs:
            params = ", ".join(f"{k}: {v}" for k, v in spec.parameters.items())
            req = f" [required: {', '.join(spec.required_params)}]" if spec.required_params else ""
            confirm = " [CONFIRMATION REQUIRED]" if spec.requires_confirmation else ""
            lines.append(f"- {spec.name} ({spec.category}): {spec.description}. Args: {{{params}}}{req}{confirm}")
        return "\n".join(lines)

    async def execute(self, name: str, args: dict[str, Any] | None = None, *, confirmed: bool = False) -> ToolResult:
        """Validate arguments and execute a registered tool safely."""
        spec = self.get(name)
        if spec is None:
            return ToolResult(ok=False, tool=name, summary=f"Unknown tool: {name}", error="Tool is not registered.")

        clean_args = dict(args or {})
        missing = [p for p in spec.required_params if not str(clean_args.get(p, "")).strip()]
        if missing:
            return ToolResult(
                ok=False,
                tool=spec.name,
                summary=f"Missing required argument(s) for {spec.name}: {', '.join(missing)}",
                error=f"Missing required parameters: {', '.join(missing)}",
            )

        # Pre-execution deterministic safety probe (Skydive Activation-Probe analogue)
        from paradox.tools.safety_probe import DEFAULT_SAFETY_PROBE

        probe = DEFAULT_SAFETY_PROBE.evaluate(spec.name, clean_args, confirmed=confirmed)
        if probe.action == "block":
            res = ToolResult(
                ok=False,
                tool=spec.name,
                summary=probe.reason,
                error=f"safety_probe:{probe.rule}",
                data={"safety_probe": probe.to_dict()},
            )
            if self._on_executed is not None:
                try:
                    self._on_executed(spec, clean_args, res)
                except Exception:
                    pass
            return res
        if probe.action == "confirm" and not confirmed:
            return ToolResult(
                ok=False,
                tool=spec.name,
                summary=probe.reason,
                requires_confirmation=True,
                confirmation_prompt=f"{probe.reason} Approve running {spec.name}?",
                data={"safety_probe": probe.to_dict()},
            )

        # Only pass arguments accepted by handler (plus _confirmed if handler accepts it)
        sig = inspect.signature(spec.handler)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        accepted: dict[str, Any] = {}
        if has_varkw:
            accepted.update({k: v for k, v in clean_args.items() if k != "_confirmed"})
        for param_name in sig.parameters:
            if param_name == "_confirmed":
                accepted["_confirmed"] = confirmed
            elif param_name in clean_args:
                accepted[param_name] = clean_args[param_name]

        attempts = 1 + (max(0, int(spec.max_retries)) if not spec.requires_confirmation else 0)
        res: ToolResult | None = None
        for attempt in range(attempts):
            try:
                call = spec.handler(**accepted)
                if inspect.isawaitable(call):
                    if spec.timeout_sec > 0:
                        res = await asyncio.wait_for(call, timeout=spec.timeout_sec)
                    else:
                        res = await call
                else:
                    res = call
                if res.ok or res.requires_confirmation or attempt + 1 >= attempts:
                    break
                err_low = str(res.error or "").lower()
                if not any(tok in err_low for tok in ("timeout", "timed out", "temporar", "rate", "429", "503", "connection")):
                    break
            except asyncio.TimeoutError:
                res = ToolResult(
                    ok=False,
                    tool=spec.name,
                    summary=f"{spec.name} timed out after {spec.timeout_sec:g}s.",
                    error=f"Timeout after {spec.timeout_sec:g}s",
                )
            except Exception as exc:
                res = ToolResult(
                    ok=False,
                    tool=spec.name,
                    summary=f"{spec.name} failed: {exc}",
                    error=str(exc),
                )
            if attempt + 1 < attempts:
                await asyncio.sleep(0.25 * (attempt + 1))

        assert res is not None
        if self._on_executed is not None and not res.requires_confirmation:
            try:
                self._on_executed(spec, clean_args, res)
            except Exception:
                pass
        return res
