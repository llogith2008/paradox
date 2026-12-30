"""Skydive / FlashCUA-inspired continuous visual-motor cursor controller.

Drives a paired target PC strictly through visible OS cursor & keyboard actions
(move -> click -> drag -> scroll -> type -> key) in a tight closed-loop:
    capture/cached frame -> Qwen4-35B-A3B (or Gemini/NVIDIA VL) -> normalized 0..1000
    cursor action/batch -> smooth Win32/X11 execution -> ROI delta check -> repeat.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import time
from typing import Any

from PIL import Image

from paradox.ai.router import ModelRouter
from paradox.tools.vision_tools import compute_frame_diff_info

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")


def _parse_cursor_response(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    m = _JSON_BLOCK_RE.search(text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _norm_to_px(norm_val: Any, size: int) -> int:
    v = float(norm_val)
    if v <= 1000.0 and v >= 0.0:
        return max(0, min(size - 1, round((v / 1000.0) * size)))
    return max(0, min(size - 1, round(v)))


class SkydiveCursorAgent:
    """Closed-loop visual-motor cursor agent modeled after OpenAI Skydive & FlashCUA."""

    def __init__(self, *, router: ModelRouter, node_bridge: Any) -> None:
        self.router = router
        self.node_bridge = node_bridge

    async def run_goal(
        self,
        goal: str,
        *,
        max_steps: int = 8,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a desktop goal strictly using visible cursor & keyboard actions."""
        if not self.node_bridge or not self.node_bridge.is_remote_target_active():
            return {
                "ok": False,
                "goal": goal,
                "error": "No paired target PC is connected.",
                "steps": [],
            }

        clamped_steps = max(1, min(16, int(max_steps)))
        history: list[dict[str, Any]] = []
        last_action_sig = ""
        no_change_streak = 0
        last_action_ts = time.monotonic()
        t_start = time.perf_counter()

        for step_idx in range(1, clamped_steps + 1):
            ok_s, raw, w, h, src, err = await self.node_bridge.screenshot_bytes(
                device_id=device_id,
                prefer_cached=(step_idx == 1),
                max_age_sec=0.45,
            )
            if not ok_s or not raw:
                return {
                    "ok": False,
                    "goal": goal,
                    "error": err or "Remote screenshot failed.",
                    "steps": history,
                }
            if w <= 0 or h <= 0:
                try:
                    with Image.open(io.BytesIO(raw)) as im:
                        w, h = im.size
                except Exception:
                    return {"ok": False, "goal": goal, "error": "Invalid frame dimensions.", "steps": history}

            dt_ms = int((time.monotonic() - last_action_ts) * 1000)
            hist_lines = [
                f"{i + 1}. {h_item.get('action')} {h_item.get('detail', '')} (changed={h_item.get('changed')})"
                for i, h_item in enumerate(history[-6:])
            ]
            stall_note = (
                "\nWARNING: Previous cursor action produced NO visible pixel change. "
                "Adjust coordinates carefully or click a different visible control."
                if no_change_streak >= 1
                else ""
            )
            prompt = (
                f"You are PARADOX Skydive, a real-time CURSOR-ONLY visual computer-use agent.\n"
                f"Screen: {w}x{h} | Step {step_idx}/{clamped_steps} | Δt={dt_ms}ms\n"
                f"Goal: {goal}\n"
                f"Recent actions:\n" + ("\n".join(hist_lines) if hist_lines else "(none yet)") + stall_note + "\n\n"
                "Rules:\n"
                "- Drive the desktop ONLY with real cursor & keyboard actions (click visible taskbar/Start/app icons, search bars, buttons, menus).\n"
                "- Use normalized coordinates (0..1000) where (0,0) is top-left and (1000,1000) is bottom-right.\n"
                "- You may return ONE action OR a short 'actions' batch (e.g. click an input box then type then press enter).\n"
                "- When the goal is visibly complete on screen, return action='done'.\n"
                "Return ONLY valid JSON matching one of:\n"
                '{"action": "click", "x": 0-1000, "y": 0-1000, "button": "left|right|middle", "double": false, "label": "what you click"}\n'
                '{"action": "move", "x": 0-1000, "y": 0-1000, "label": "hover target"}\n'
                '{"action": "drag", "x1": 0-1000, "y1": 0-1000, "x2": 0-1000, "y2": 0-1000, "label": "drag desc"}\n'
                '{"action": "scroll", "direction": "up|down|left|right", "amount": 3}\n'
                '{"action": "type", "text": "text to type", "press_enter": false}\n'
                '{"action": "key", "keys": "enter|ctrl+l|win|alt+tab|..."}\n'
                '{"action": "batch", "actions": [{"action": "click", "x": 500, "y": 500}, {"action": "type", "text": "hello"}, {"action": "key", "keys": "enter"}]}\n'
                '{"action": "done", "summary": "concise confirmation of what is now visible on screen"}'
            )

            resp = await self.router.analyze_image(prompt=prompt, image_bytes=raw, mime_type="image/jpeg")
            parsed = _parse_cursor_response(resp.text)
            if not parsed:
                history.append({"step": step_idx, "action": "parse_error", "detail": (resp.text or "")[:140], "changed": False})
                no_change_streak += 1
                if no_change_streak >= 2:
                    break
                continue

            act = str(parsed.get("action") or "").strip().lower()
            if act == "done":
                return {
                    "ok": True,
                    "goal": goal,
                    "done": True,
                    "summary": str(parsed.get("summary") or f"Completed '{goal}' via cursor control."),
                    "steps": history,
                    "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
                    "provider": resp.provider,
                    "model": resp.model,
                }

            batch_steps = self._to_batch_steps(parsed, w, h)
            if not batch_steps:
                history.append({"step": step_idx, "action": act or "unknown", "detail": "invalid args", "changed": False})
                no_change_streak += 1
                continue

            sig = json.dumps(batch_steps, sort_keys=True)
            if sig == last_action_sig and no_change_streak >= 2:
                return {
                    "ok": False,
                    "goal": goal,
                    "error": "Cursor loop stalled repeating the same action without visual change.",
                    "steps": history,
                    "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
                }
            last_action_sig = sig

            exec_res = await self.node_bridge.call_batch(
                batch_steps,
                device_id=device_id,
                stop_on_error=True,
                capture_after=False,
            )
            last_action_ts = time.monotonic()
            if not exec_res.get("ok"):
                err_msg = str(exec_res.get("error") or "Remote cursor batch failed.")
                history.append({"step": step_idx, "action": act, "detail": err_msg, "changed": False})
                return {
                    "ok": False,
                    "goal": goal,
                    "error": err_msg,
                    "steps": history,
                    "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
                }

            await asyncio.sleep(0.18)
            ok_after, after_raw, _, _, _, _ = await self.node_bridge.screenshot_bytes(
                device_id=device_id,
                prefer_cached=False,
            )
            diff = compute_frame_diff_info(raw, after_raw) if (ok_after and after_raw) else {"changed": True}
            changed = bool(diff.get("changed", False))
            no_change_streak = 0 if changed else (no_change_streak + 1)

            history.append(
                {
                    "step": step_idx,
                    "action": act,
                    "detail": str(parsed.get("label") or parsed.get("text") or parsed.get("keys") or f"{len(batch_steps)} ops"),
                    "batch_len": len(batch_steps),
                    "changed": changed,
                    "provider": resp.provider,
                    "model": resp.model,
                    "vlm_ms": resp.latency_ms,
                }
            )

        return {
            "ok": True,
            "goal": goal,
            "done": False,
            "summary": f"Executed {len(history)} cursor step(s) toward '{goal}'.",
            "steps": history,
            "elapsed_ms": int((time.perf_counter() - t_start) * 1000),
        }

    def _to_batch_steps(self, item: dict[str, Any], w: int, h: int) -> list[dict[str, Any]]:
        act = str(item.get("action") or "").strip().lower()
        if act == "batch" and isinstance(item.get("actions"), list):
            out: list[dict[str, Any]] = []
            for sub in item["actions"][:16]:
                if isinstance(sub, dict):
                    out.extend(self._to_batch_steps(sub, w, h))
            return out
        if act in {"click", "double_click", "right_click"} and "x" in item and "y" in item:
            px, py = _norm_to_px(item["x"], w), _norm_to_px(item["y"], h)
            btn = "right" if act == "right_click" else str(item.get("button") or "left").lower()
            dbl = (act == "double_click") or bool(item.get("double", False))
            return [{"action": "click", "args": {"x": px, "y": py, "button": btn, "double": dbl, "fast": True}}]
        if act == "move" and "x" in item and "y" in item:
            px, py = _norm_to_px(item["x"], w), _norm_to_px(item["y"], h)
            return [{"action": "move_mouse", "args": {"x": px, "y": py}}]
        if act == "drag" and all(k in item for k in ("x1", "y1", "x2", "y2")):
            return [
                {
                    "action": "drag_mouse",
                    "args": {
                        "x1": _norm_to_px(item["x1"], w),
                        "y1": _norm_to_px(item["y1"], h),
                        "x2": _norm_to_px(item["x2"], w),
                        "y2": _norm_to_px(item["y2"], h),
                        "button": str(item.get("button") or "left").lower(),
                        "steps": int(item.get("steps", 12)),
                    },
                }
            ]
        if act == "scroll":
            return [
                {
                    "action": "scroll",
                    "args": {
                        "direction": str(item.get("direction") or "down").lower(),
                        "amount": max(1, min(20, int(item.get("amount", 3)))),
                    },
                }
            ]
        if act == "type" and isinstance(item.get("text"), str):
            steps: list[dict[str, Any]] = [
                {
                    "action": "type_text",
                    "args": {
                        "text": item["text"],
                        "paste_fast": len(item["text"]) >= 128 and "\n" in item["text"],
                    },
                }
            ]
            if item.get("press_enter"):
                steps.append({"action": "press_key", "args": {"keys": "enter"}})
            return steps
        if act == "key" and (item.get("keys") or item.get("chord")):
            return [{"action": "press_key", "args": {"keys": str(item.get("keys") or item.get("chord"))}}]
        if act == "wait":
            return [{"action": "sleep_ms", "args": {"ms": max(50, min(2000, int(item.get("ms", 300))))}}]
        return []
