"""Tools for routing desktop actions to paired remote PCs over pnp/1."""

from __future__ import annotations

import os
from typing import Any

from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.safety_probe import classify_terminal_command

_SENSITIVE_SEGMENTS = frozenset(
    {
        ".env",
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "authorized_keys",
        "secrets.enc",
        "auth_master.key",
        "node_host_ed25519.key",
        ".paradox",
    }
)
_SENSITIVE_PREFIXES = (
    ".env.",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
)
_SENSITIVE_SUFFIXES = (
    ".pem",
    ".key",
)


def _check_sensitive_remote_path(raw_path: str) -> str | None:
    """Return a block reason if raw_path targets a sensitive credential/config location."""
    if not isinstance(raw_path, str):
        return "Invalid remote path."
    if "\x00" in raw_path:
        return "Blocked sensitive path: null byte not allowed."
    normalized = raw_path.replace("\\", "/")
    for segment in normalized.split("/"):
        seg_low = segment.strip().lower()
        if not seg_low:
            continue
        if len(seg_low) > 2 and seg_low[1] == ":" and seg_low[0].isalpha():
            seg_low = seg_low[2:]
        if seg_low in _SENSITIVE_SEGMENTS:
            return f"Blocked sensitive remote path component '{segment}'."
        if any(seg_low.startswith(prefix) for prefix in _SENSITIVE_PREFIXES):
            return f"Blocked sensitive remote path component '{segment}'."
        if any(seg_low.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES):
            return f"Blocked sensitive remote path component '{segment}'."
    return None


def _result_from_rpc(tool_name: str, action: str, res: dict[str, Any]) -> ToolResult:
    if res.get("blocked"):
        return ToolResult(
            ok=False,
            tool=tool_name,
            summary=str(res.get("error") or f"{action} blocked by safety probe."),
            error=str(res.get("error") or "blocked"),
            data=res,
        )
    if res.get("ok"):
        return ToolResult(
            ok=True,
            tool=tool_name,
            summary=f"Executed {action} on remote node '{res.get('device_id', '')}'.",
            data=res,
        )
    err = str(res.get("error") or f"Remote {action} failed.")
    if res.get("denied_by_user"):
        err = f"Denied by user on remote node: {err}"
    return ToolResult(ok=False, tool=tool_name, summary=err, error=err, data=res)


def register_node_tools(registry: ToolRegistry, node_bridge: Any) -> None:
    """Register NODE_* tools backed by NodeBridgeManager."""

    async def node_list() -> ToolResult:
        nodes = node_bridge.list_sessions()
        return ToolResult(
            ok=True,
            tool="NODE_LIST",
            summary=f"{len(nodes)} remote node(s) connected. Default target: {node_bridge.default_target}.",
            data={"default_target": node_bridge.default_target, "nodes": nodes},
        )

    async def node_use_target(target: str) -> ToolResult:
        try:
            res = node_bridge.set_target(target)
        except ValueError as exc:
            return ToolResult(ok=False, tool="NODE_USE_TARGET", summary=str(exc), error=str(exc))
        return ToolResult(
            ok=True,
            tool="NODE_USE_TARGET",
            summary=f"Default execution target set to '{res['default_target']}'.",
            data=res,
        )

    async def node_screenshot(device_id: str = "") -> ToolResult:
        res = await node_bridge.call_tool(device_id.strip() or None, "screenshot", {})
        return _result_from_rpc("NODE_SCREENSHOT", "screenshot", res)

    async def node_click(
        x: int,
        y: int,
        button: str = "left",
        double: bool = False,
        device_id: str = "",
    ) -> ToolResult:
        res = await node_bridge.call_tool(
            device_id.strip() or None,
            "click",
            {"x": int(x), "y": int(y), "button": button, "double": bool(double)},
        )
        return _result_from_rpc("NODE_CLICK", "click", res)

    async def node_type(text: str, device_id: str = "") -> ToolResult:
        res = await node_bridge.call_tool(device_id.strip() or None, "type_text", {"text": text})
        return _result_from_rpc("NODE_TYPE", "type_text", res)

    async def node_key(keys: str, device_id: str = "") -> ToolResult:
        res = await node_bridge.call_tool(device_id.strip() or None, "press_key", {"keys": keys})
        return _result_from_rpc("NODE_KEY", "press_key", res)

    async def node_open_app(target: str, device_id: str = "") -> ToolResult:
        res = await node_bridge.call_tool(device_id.strip() or None, "open_app", {"target": target})
        return _result_from_rpc("NODE_OPEN_APP", "open_app", res)

    async def node_run_command(
        command: str,
        timeout_ms: int = 15_000,
        device_id: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        if not _confirmed:
            # Run safety probe immediately so catastrophic payloads are hard-blocked before confirmation prompt.
            probe = node_bridge.safety_probe.evaluate("RUN_COMMAND", {"command": command}, confirmed=False)
            if probe.action == "block":
                return ToolResult(
                    ok=False,
                    tool="NODE_RUN_COMMAND",
                    summary=probe.reason,
                    error=probe.reason,
                    data={"blocked": True, "risk_tier": probe.risk_tier, "rule": probe.rule},
                )
            return ToolResult(
                ok=False,
                tool="NODE_RUN_COMMAND",
                summary="Confirmation required before running command on remote node.",
                requires_confirmation=True,
                confirmation_prompt=f"Run command on remote node: {command}?",
                data={"command": command, "device_id": device_id.strip() or node_bridge.default_target},
            )
        timeout_s = max(1.0, min(float(timeout_ms) / 1000.0, 120.0))
        res = await node_bridge.call_tool(
            device_id.strip() or None,
            "run_command",
            {"command": command, "timeout_ms": int(timeout_ms)},
            timeout_s=timeout_s,
            confirmed=True,
        )
        return _result_from_rpc("NODE_RUN_COMMAND", "run_command", res)

    async def node_file_read(path: str, device_id: str = "") -> ToolResult:
        blocked_reason = _check_sensitive_remote_path(path)
        if blocked_reason:
            return ToolResult(
                ok=False,
                tool="NODE_FILE_READ",
                summary=blocked_reason,
                error=blocked_reason,
                data={"blocked": True, "rule": "sensitive_path", "path": path},
            )
        res = await node_bridge.call_tool(device_id.strip() or None, "read_file", {"path": path})
        return _result_from_rpc("NODE_FILE_READ", "read_file", res)

    async def node_file_write(
        path: str,
        content: str,
        device_id: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        blocked_reason = _check_sensitive_remote_path(path)
        if blocked_reason:
            return ToolResult(
                ok=False,
                tool="NODE_FILE_WRITE",
                summary=blocked_reason,
                error=blocked_reason,
                data={"blocked": True, "rule": "sensitive_path", "path": path},
            )
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="NODE_FILE_WRITE",
                summary="Confirmation required before writing file on remote node.",
                requires_confirmation=True,
                confirmation_prompt=f"Write {len(content)} byte(s) to remote file '{path}'?",
                data={"path": path, "device_id": device_id.strip() or node_bridge.default_target},
            )
        res = await node_bridge.call_tool(
            device_id.strip() or None,
            "write_file",
            {"path": path, "content": content},
            confirmed=True,
        )
        return _result_from_rpc("NODE_FILE_WRITE", "write_file", res)

    async def node_file_list(path: str = ".", device_id: str = "") -> ToolResult:
        blocked_reason = _check_sensitive_remote_path(path)
        if blocked_reason:
            return ToolResult(
                ok=False,
                tool="NODE_FILE_LIST",
                summary=blocked_reason,
                error=blocked_reason,
                data={"blocked": True, "rule": "sensitive_path", "path": path},
            )
        res = await node_bridge.call_tool(device_id.strip() or None, "list_dir", {"path": path})
        return _result_from_rpc("NODE_FILE_LIST", "list_dir", res)

    async def run_terminal(
        command: str,
        session_id: str = "default",
        cwd: str = "",
        shell: str = "",
        timeout_ms: int = 15_000,
        device_id: str = "",
        _confirmed: bool = False,
    ) -> ToolResult:
        tier = classify_terminal_command(command)
        if tier == "blocked":
            probe = node_bridge.safety_probe.evaluate("RUN_TERMINAL", {"command": command}, confirmed=False)
            reason = probe.reason if probe.action == "block" else "Command blocked by safety policy."
            return ToolResult(
                ok=False,
                tool="RUN_TERMINAL",
                summary=reason,
                error=reason,
                data={"blocked": True, "risk_tier": "critical", "rule": probe.rule},
            )

        mode = os.environ.get("PARADOX_PC_TERMINAL_MODE", "tiered").strip().lower()
        needs_confirm = False
        if not _confirmed:
            if mode == "confirm_all":
                needs_confirm = True
            elif mode == "trusted_session":
                needs_confirm = False
            else:  # default: "tiered" (auto-allow safe read-only, confirm mutating)
                needs_confirm = tier != "read_only"

        if needs_confirm:
            return ToolResult(
                ok=False,
                tool="RUN_TERMINAL",
                summary="Confirmation required before running mutating terminal command on target PC.",
                requires_confirmation=True,
                confirmation_prompt=f"Run terminal command on target PC ({session_id}): {command}?",
                data={"command": command, "session_id": session_id, "cwd": cwd, "tier": tier, "device_id": device_id.strip() or node_bridge.default_target},
            )

        res = await node_bridge.terminal_exec(
            command,
            session_id=session_id,
            cwd=cwd,
            shell=shell,
            timeout_ms=int(timeout_ms),
            device_id=device_id.strip() or None,
            confirmed=True,
        )
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        if res.get("ok"):
            stdout = str(data.get("stdout") or "").strip()
            stderr = str(data.get("stderr") or "").strip()
            cwd_out = str(data.get("cwd") or cwd or "")
            exit_code = int(data.get("exit_code", 0) or 0)
            timed_out = bool(data.get("timed_out", False))
            elapsed_ms = int(data.get("elapsed_ms", 0) or 0)
            parts: list[str] = []
            if stdout:
                parts.append(stdout[:1200])
            if stderr:
                parts.append(f"[stderr]\n{stderr[:600]}")
            preview = "\n".join(parts) if parts else "(no output)"
            status_tag = "TIMED OUT" if timed_out else f"exit={exit_code}"
            ok_cmd = (exit_code == 0) and not timed_out
            err_msg = (
                f"Command timed out after {elapsed_ms}ms."
                if timed_out
                else (f"Command exited with code {exit_code}." if exit_code != 0 else None)
            )
            return ToolResult(
                ok=ok_cmd,
                tool="RUN_TERMINAL",
                summary=f"[{cwd_out or 'terminal'}] {status_tag} ({elapsed_ms}ms):\n{preview}",
                error=err_msg,
                data={"device_id": res.get("device_id", ""), "tier": tier, **data},
            )
        return _result_from_rpc("RUN_TERMINAL", "terminal_exec", res)

    async def terminal_list(device_id: str = "") -> ToolResult:
        res = await node_bridge.call_tool(device_id.strip() or None, "terminal_list", {})
        return _result_from_rpc("TERMINAL_LIST", "terminal_list", res)

    async def terminal_close(session_id: str = "default", device_id: str = "") -> ToolResult:
        res = await node_bridge.call_tool(device_id.strip() or None, "terminal_close", {"session_id": session_id})
        return _result_from_rpc("TERMINAL_CLOSE", "terminal_close", res)

    registry.register(
        ToolSpec(
            name="NODE_LIST",
            category="node",
            description="List connected paired desktop nodes and the active default execution target",
            parameters={},
            handler=node_list,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_USE_TARGET",
            category="node",
            description="Switch default execution target between 'cloud' and a paired desktop device_id",
            parameters={"target": "'cloud' or paired device_id"},
            required_params=("target",),
            handler=node_use_target,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_SCREENSHOT",
            category="node",
            description="Capture a screenshot from a paired remote desktop node over E2EE pnp/1",
            parameters={"device_id": "optional paired device_id (defaults to active target)"},
            handler=node_screenshot,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_CLICK",
            category="node",
            description="Perform a mouse click on a paired remote desktop node",
            parameters={"x": "x pixel", "y": "y pixel", "button": "'left', 'right', or 'middle'", "double": "true/false double click", "device_id": "optional paired device_id"},
            required_params=("x", "y"),
            handler=node_click,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_TYPE",
            category="node",
            description="Type text on a paired remote desktop node",
            parameters={"text": "text to type", "device_id": "optional paired device_id"},
            required_params=("text",),
            handler=node_type,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_KEY",
            category="node",
            description="Press a keyboard key or shortcut chord on a paired remote desktop node",
            parameters={"keys": "key or shortcut chord (e.g. ctrl+c, Return)", "device_id": "optional paired device_id"},
            required_params=("keys",),
            handler=node_key,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_OPEN_APP",
            category="node",
            description="Open an application or URL on a paired remote desktop node",
            parameters={"target": "app name or URL", "device_id": "optional paired device_id"},
            required_params=("target",),
            handler=node_open_app,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_RUN_COMMAND",
            category="node",
            description="Execute a shell command on a paired remote desktop node (SafetyProbe + confirmation gated)",
            parameters={"command": "shell command to run", "timeout_ms": "timeout in milliseconds (default 15000)", "device_id": "optional paired device_id"},
            required_params=("command",),
            requires_confirmation=True,
            handler=node_run_command,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_FILE_READ",
            category="node",
            description="Read a file on a paired remote desktop node",
            parameters={"path": "remote file path", "device_id": "optional paired device_id"},
            required_params=("path",),
            handler=node_file_read,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_FILE_WRITE",
            category="node",
            description="Write a file on a paired remote desktop node (confirmation gated)",
            parameters={"path": "remote file path", "content": "file content to write", "device_id": "optional paired device_id"},
            required_params=("path", "content"),
            requires_confirmation=True,
            handler=node_file_write,
        )
    )
    registry.register(
        ToolSpec(
            name="NODE_FILE_LIST",
            category="node",
            description="List directory entries on a paired remote desktop node",
            parameters={"path": "remote directory path (default '.')", "device_id": "optional paired device_id"},
            handler=node_file_list,
        )
    )
    registry.register(
        ToolSpec(
            name="RUN_TERMINAL",
            category="node",
            description="Run a shell command in a persistent working-directory-aware terminal on the paired target PC (tiered safety: read-only auto-runs, mutating confirms, catastrophic blocked)",
            parameters={
                "command": "shell command to execute",
                "session_id": "persistent session name (default 'default')",
                "cwd": "optional working directory",
                "shell": "optional shell ('powershell' or 'bash')",
                "timeout_ms": "timeout in milliseconds (default 15000, max 180000)",
                "device_id": "optional paired device_id",
            },
            required_params=("command",),
            handler=run_terminal,
        )
    )
    registry.register(
        ToolSpec(
            name="TERMINAL_LIST",
            category="node",
            description="List active persistent terminal sessions on the paired target PC",
            parameters={"device_id": "optional paired device_id"},
            handler=terminal_list,
        )
    )
    registry.register(
        ToolSpec(
            name="TERMINAL_CLOSE",
            category="node",
            description="Close a persistent terminal session on the paired target PC",
            parameters={"session_id": "session name (default 'default')", "device_id": "optional paired device_id"},
            handler=terminal_close,
        )
    )
