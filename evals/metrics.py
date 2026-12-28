"""Deterministic quality gates, AI-slop UI scanner, and XSS static checks."""

from __future__ import annotations

import re
from pathlib import Path

BANNED_UI_SLOP_PHRASES = (
    "neural interface standby",
    "audio bus //",
    "neural transcript",
    "power cell",
    "neural engine",
    "hud-scanline",
    "ambient-caustic",
    "hud-grid-bg",
    "video-1 holographic",
    "phase 8 · linux",
)

# Detect raw `${var}` interpolation inside innerHTML template strings unless wrapped in `esc(`
_INNER_HTML_TEMPLATE_RE = re.compile(r"\.innerHTML\s*=\s*`([\s\S]*?)`", re.MULTILINE)
_INTERP_RE = re.compile(r"\$\{([^}]+)\}")


def check_ui_ai_slop(html_path: Path) -> tuple[bool, list[str]]:
    text = html_path.read_text(encoding="utf-8").lower()
    hits = [phrase for phrase in BANNED_UI_SLOP_PHRASES if phrase in text]
    return len(hits) == 0, hits


def check_js_xss_sinks(js_path: Path) -> tuple[bool, list[str]]:
    src = js_path.read_text(encoding="utf-8")
    violations: list[str] = []
    for match in _INNER_HTML_TEMPLATE_RE.finditer(src):
        block = match.group(1)
        for interp in _INTERP_RE.finditer(block):
            expr = interp.group(1).strip()
            # Allow known-safe expressions: esc(...), ternary of literals, numeric lengths, or pre-escaped fragments
            if expr.startswith("esc(") or expr in {"workerHtml"}:
                continue
            if re.fullmatch(r"[!\w.() ]+\?.*:.*", expr) and all(
                s.strip().startswith(("'", '"')) for s in re.split(r"[?:]", expr)[1:]
            ):
                continue
            if expr.endswith(".length") or expr == "st":
                continue
            violations.append(expr[:80])
    return len(violations) == 0, violations
