"""Phase 2A/2B/2C dynamic tool registry and Linux execution tools."""

import re as _re

from paradox.config import BLENDER_DIR, CALENDAR_ICS_PATH, ENV_PATH, PLUGINS_DIR, SCREENSHOTS_DIR, SETTINGS_PATH
from paradox.plugins import load_user_plugins
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.agent_tools import register_agent_tools
from paradox.tools.app_control import AppDiscovery, register_app_tools
from paradox.tools.blender_tools import register_blender_tools
from paradox.tools.calendar_tools import register_calendar_tools
from paradox.tools.cli_anything_tools import register_cli_anything_tools
from paradox.tools.clipboard_tools import register_clipboard_tools
from paradox.tools.deep_app_tools import register_deep_app_tools
from paradox.tools.dev_tools import register_dev_tools
from paradox.tools.doc_tools import register_doc_tools
from paradox.tools.email_tools import register_email_tools
from paradox.tools.file_tools import register_file_tools
from paradox.tools.mcp_tools import register_mcp_tools
from paradox.tools.node_tools import register_node_tools
from paradox.tools.phone_tools import register_phone_tools
from paradox.tools.power_tools import register_power_tools
from paradox.tools.routine_tools import register_routine_tools
from paradox.tools.self_tools import register_self_tools
from paradox.tools.study_tools import register_study_tools
from paradox.tools.system_tools import register_system_tools
from paradox.tools.vision_tools import register_vision_tools
from paradox.tools.web_tools import WebSessionState, register_web_tools
from paradox.tools.whatsapp_tools import register_whatsapp_tools
from paradox.tools.workflow_tools import register_workflow_tools


def build_default_registry(
    store,
    *,
    router=None,
    settings=None,
    settings_path=SETTINGS_PATH,
    env_path=ENV_PATH,
    plugins_dir=PLUGINS_DIR,
    blender_dir=BLENDER_DIR,
    calendar_ics_path=CALENDAR_ICS_PATH,
    screenshots_dir=SCREENSHOTS_DIR,
    offline_stt=None,
    on_settings_updated=None,
    screen_mgr=None,
    input_ctrl=None,
    camera_mgr=None,
    on_camera_state=None,
    web_state: WebSessionState | None = None,
    wa_bridge=None,
    orchestrator=None,
    on_agent_event=None,
    node_bridge=None,
) -> ToolRegistry:
    """Create a ToolRegistry populated with all Linux tools and optional plugins."""

    _SECRET_KEY_RE = _re.compile(r"(password|token|secret|api[_-]?key|authorization|cookie)", _re.I)
    _SECRET_VAL_RE = _re.compile(r"(Bearer\s+\S+|AIza[0-9A-Za-z\-_]{20,}|nvapi-[0-9A-Za-z\-_]{16,}|gsk_[0-9A-Za-z]{16,}|sk-[0-9A-Za-z]{16,})")

    def _redact_secrets(val):
        if isinstance(val, dict):
            return {
                k: ("***REDACTED***" if _SECRET_KEY_RE.search(str(k)) else _redact_secrets(v))
                for k, v in val.items()
            }
        if isinstance(val, list):
            return [_redact_secrets(v) for v in val]
        if isinstance(val, str):
            return _SECRET_VAL_RE.sub("***REDACTED***", val)
        return val

    def _audit_hook(spec: ToolSpec, args: dict, res: ToolResult) -> None:
        if store is not None and hasattr(store, "add_audit_entry") and spec.name != "AUDIT_LOG":
            store.add_audit_entry(
                tool_name=spec.name,
                category=spec.category,
                ok=res.ok,
                summary=str(_redact_secrets(res.summary)),
                args=_redact_secrets(args),
            )

    registry = ToolRegistry(on_executed=_audit_hook)
    register_app_tools(registry, store, input_ctrl=input_ctrl, router=router, screen_mgr=screen_mgr, node_bridge=node_bridge)
    register_deep_app_tools(registry, store, input_ctrl=input_ctrl, router=router, screen_mgr=screen_mgr, node_bridge=node_bridge)
    register_cli_anything_tools(registry)
    register_file_tools(registry, node_bridge=node_bridge)
    register_system_tools(registry, store, node_bridge=node_bridge)
    register_clipboard_tools(registry, node_bridge=node_bridge)
    register_routine_tools(registry, store)
    register_calendar_tools(registry, ics_path=calendar_ics_path)
    register_dev_tools(registry, plugins_dir=plugins_dir, router=router, node_bridge=node_bridge)
    register_web_tools(registry, web_state if web_state is not None else WebSessionState(), screenshots_dir=screenshots_dir, node_bridge=node_bridge)
    register_whatsapp_tools(registry, store, wa_bridge=wa_bridge)
    register_email_tools(registry)
    register_phone_tools(registry)
    register_power_tools(registry, store)
    register_workflow_tools(registry, store)
    register_agent_tools(registry, router=router, orchestrator=orchestrator, on_event=on_agent_event)
    register_mcp_tools(registry)
    register_blender_tools(registry, router=router, output_dir=blender_dir)
    register_self_tools(
        registry,
        store,
        router=router,
        settings=settings,
        settings_path=settings_path,
        env_path=env_path,
        offline_stt=offline_stt,
        on_settings_updated=on_settings_updated,
    )
    if router is not None:
        register_doc_tools(registry, router)
        register_study_tools(registry, router=router, screen_mgr=screen_mgr)
    if node_bridge is not None:
        register_node_tools(registry, node_bridge)
    if router is not None and screen_mgr is not None and input_ctrl is not None and camera_mgr is not None:
        register_vision_tools(
            registry,
            router=router,
            screen_mgr=screen_mgr,
            input_ctrl=input_ctrl,
            camera_mgr=camera_mgr,
            on_camera_state=on_camera_state,
            node_bridge=node_bridge,
        )
    load_user_plugins(registry, plugins_dir=plugins_dir, context={"store": store, "router": router})
    return registry


__all__ = [
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "AppDiscovery",
    "WebSessionState",
    "build_default_registry",
]
