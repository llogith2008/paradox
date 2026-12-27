"""Blender 3D Studio Bridge (scripted creation + live Blender add-on bridge)."""

from paradox.blender.assets import generate_ai_3d_model, import_polyhaven_model, search_polyhaven_models
from paradox.blender.bridge import (
    build_blender_wrapper_script,
    create_blender_model,
    install_blender_addon,
    render_blend_preview,
    send_live_blender_command,
    validate_blender_script,
)

__all__ = [
    "build_blender_wrapper_script",
    "validate_blender_script",
    "create_blender_model",
    "render_blend_preview",
    "send_live_blender_command",
    "install_blender_addon",
    "search_polyhaven_models",
    "import_polyhaven_model",
    "generate_ai_3d_model",
]
