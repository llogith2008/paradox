"""Safe drop-in user plugin loader for ~/.paradox/plugins/*.py."""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
from typing import Any

from paradox.config import PLUGINS_DIR
from paradox.tools.base import ToolRegistry

logger = logging.getLogger(__name__)


def load_user_plugins(
    registry: ToolRegistry,
    *,
    plugins_dir: Path = PLUGINS_DIR,
    context: dict[str, Any] | None = None,
) -> list[str]:
    """Load optional *.py plugin modules from ~/.paradox/plugins cleanly without crashing core startup."""
    loaded: list[str] = []
    if not plugins_dir.is_dir():
        return loaded

    for py_path in sorted(plugins_dir.glob("*.py")):
        if py_path.name.startswith("_"):
            continue
        mod_name = f"paradox_user_plugin_{py_path.stem}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(py_path))
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            reg_fn = getattr(mod, "register", None)
            if callable(reg_fn):
                reg_fn(registry, context or {})
                loaded.append(py_path.name)
        except Exception as exc:
            logger.warning("Failed loading user plugin %s: %s", py_path.name, exc)
    return loaded
