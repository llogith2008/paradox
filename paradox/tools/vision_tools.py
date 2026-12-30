"""Phase 2B tools: Screen capture, Vision analysis, Mouse/Keyboard automation, Camera, and OCR."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable

from paradox.ai.router import ModelRouter
from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec
from paradox.tools.clipboard_tools import write_clipboard_sync
from paradox.tools.file_tools import _resolve_safe_path
from paradox.vision.camera import CameraManager
from paradox.vision.input_ctrl import LinuxInputController
from paradox.vision.screen import ScreenCaptureManager, VisionScreenAnalyzer, extract_ocr_text

_RESTRICTED_PAGE_RE = re.compile(
    r"\b(proctored|certification\s+exam|final\s+exam|compliance\s+training|graded\s+quiz|recaptcha|hcaptcha|turnstile|verify\s+you\s+are\s+human)\b",
    re.IGNORECASE,
)


def register_vision_tools(
    registry: ToolRegistry,
    *,
    router: ModelRouter,
    screen_mgr: ScreenCaptureManager,
    input_ctrl: LinuxInputController,
    camera_mgr: CameraManager,
    on_camera_state: Callable[[bool], Any] | None = None,
    node_bridge: Any | None = None,
) -> None:
    """Register Phase 2B visual, input, camera, and OCR tools."""
    analyzer = VisionScreenAnalyzer(capture=screen_mgr, router=router)

    def _use_remote_node() -> bool:
        return bool(node_bridge is not None and node_bridge.is_remote_target_active())

    async def take_screenshot() -> ToolResult:
        if _use_remote_node():
            res = await node_bridge.call_tool(None, "screenshot", {})
            if not res.get("ok"):
                err = str(res.get("error") or "Remote screenshot failed.")
                return ToolResult(ok=False, tool="SCREENSHOT", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="SCREENSHOT",
                summary=f"Captured screenshot on remote node '{res.get('device_id', '')}'.",
                data=res,
            )
        shot = await asyncio.to_thread(screen_mgr.capture_screen)
        if not shot.ok:
            return ToolResult(ok=False, tool="SCREENSHOT", summary=shot.error or "Screenshot failed.", error=shot.error)
        ocr_preview = await asyncio.to_thread(extract_ocr_text, shot.png_bytes, 600)
        fname = shot.path.name if shot.path else ""
        return ToolResult(
            ok=True,
            tool="SCREENSHOT",
            summary=f"Captured screenshot ({shot.width}x{shot.height}) via {shot.source}.",
            data={
                "path": str(shot.path) if shot.path else "",
                "filename": fname,
                "artifact_url": f"/api/vision/artifact/screenshots/{fname}" if fname else "",
                "width": shot.width,
                "height": shot.height,
                "source": shot.source,
                "ocr_preview": ocr_preview,
            },
        )

    async def vision_analysis(
        question: str = "Describe what is visible on the screen and any key UI elements.",
        image_path: str = "",
    ) -> ToolResult:
        if image_path.strip():
            try:
                resolved = _resolve_safe_path(image_path)
            except ValueError as exc:
                return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=str(exc), error=str(exc))
            if not resolved.is_file():
                return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=f"Image not found: {resolved}", error="File not found.")
            img_bytes = resolved.read_bytes()
            ext = resolved.suffix.lower()
            mime = "image/jpeg" if ext in {".jpg", ".jpeg"} else "image/png"
            info = await camera_mgr.analyze_image_bytes(
                router=router,
                image_bytes=img_bytes,
                mime_type=mime,
                question=question,
            )
            return ToolResult(
                ok=True,
                tool="VISION_ANALYSIS",
                summary=info["analysis"],
                data={"path": str(resolved), **info},
            )

        res = await analyzer.analyze_screen(question)
        if not res.get("ok"):
            return ToolResult(ok=False, tool="VISION_ANALYSIS", summary=str(res.get("error")), error=res.get("error"))
        fname = res.get("filename", "")
        if fname:
            res["artifact_url"] = f"/api/vision/artifact/screenshots/{fname}"
        return ToolResult(
            ok=True,
            tool="VISION_ANALYSIS",
            summary=res["analysis"],
            data=res,
        )

    async def click_screen(
        target: str = "",
        x: int | None = None,
        y: int | None = None,
        button: str = "left",
    ) -> ToolResult:
        # Capture -> Analyze -> Identify -> Validate -> Execute -> Verify
        chosen_x = x
        chosen_y = y
        identified: dict[str, Any] = {}
        if target.strip() and (chosen_x is None or chosen_y is None):
            identified = await analyzer.identify_ui_target(target.strip())
            if not identified.get("found"):
                return ToolResult(
                    ok=False,
                    tool="CLICK_SCREEN",
                    summary=f"Could not confidently locate '{target}' on screen ({identified.get('reason') or identified.get('error')}). Refusing blind click.",
                    error="UI target not confidently identified.",
                    data=identified,
                )
            chosen_x = int(identified["x"])
            chosen_y = int(identified["y"])

        if chosen_x is None or chosen_y is None:
            return ToolResult(
                ok=False,
                tool="CLICK_SCREEN",
                summary="Specify either a UI 'target' description or explicit (x, y) coordinates.",
                error="Missing click target or coordinates.",
            )

        if _use_remote_node():
            res = await node_bridge.call_tool(
                None,
                "click",
                {"x": int(chosen_x), "y": int(chosen_y), "button": button, "double": button == "double"},
            )
            if not res.get("ok"):
                err = str(res.get("error") or "Remote click failed.")
                return ToolResult(ok=False, tool="CLICK_SCREEN", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="CLICK_SCREEN",
                summary=f"Performed {button} click at ({chosen_x}, {chosen_y}) on remote node '{res.get('device_id', '')}'.",
                data={"x": chosen_x, "y": chosen_y, "button": button, "remote": res},
            )

        ok, err = await asyncio.to_thread(input_ctrl.click, int(chosen_x), int(chosen_y), button)
        if not ok:
            return ToolResult(ok=False, tool="CLICK_SCREEN", summary=f"Click failed: {err}", error=err)

        # Verify screen after action
        await asyncio.sleep(0.25)
        verify_shot = await asyncio.to_thread(screen_mgr.capture_screen)
        verify_fname = verify_shot.path.name if verify_shot.ok and verify_shot.path else ""
        return ToolResult(
            ok=True,
            tool="CLICK_SCREEN",
            summary=f"Performed {button} click at ({chosen_x}, {chosen_y})"
            + (f" on '{identified.get('element_label', target)}'" if target.strip() else "")
            + (" and verified screen state." if verify_shot.ok else "."),
            data={
                "x": chosen_x,
                "y": chosen_y,
                "button": button,
                "identified": identified,
                "verified": verify_shot.ok,
                "artifact_url": f"/api/vision/artifact/screenshots/{verify_fname}" if verify_fname else "",
            },
        )

    async def type_text(text: str, auto_indent_editor: bool = False) -> ToolResult:
        if _use_remote_node():
            res = await node_bridge.call_tool(None, "type_text", {"text": text})
            if not res.get("ok"):
                err = str(res.get("error") or "Remote type failed.")
                return ToolResult(ok=False, tool="TYPE_TEXT", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="TYPE_TEXT",
                summary=f"Typed {len(text)} character(s) on remote node '{res.get('device_id', '')}'.",
                data={"length": len(text), "remote": res},
            )
        ok, err = await asyncio.to_thread(input_ctrl.type_code_text, text, auto_indent_editor=bool(auto_indent_editor))
        if not ok:
            return ToolResult(ok=False, tool="TYPE_TEXT", summary=f"Type failed: {err}", error=err)
        return ToolResult(ok=True, tool="TYPE_TEXT", summary=f"Typed {len(text)} character(s).", data={"length": len(text)})

    async def screen_type_answer(
        text: str = "",
        question: str = "Solve the visible practice coding/text question concisely and provide ONLY the exact answer/code to enter.",
        target: str = "answer input field or code editor",
        method: str = "type",
        auto_indent_editor: bool = True,
        x: int | None = None,
        y: int | None = None,
        _confirmed: bool = False,
    ) -> ToolResult:
        shot = await asyncio.to_thread(screen_mgr.capture_screen)
        if not shot.ok:
            return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=shot.error or "Screen capture failed.", error=shot.error)

        ocr_txt = await asyncio.to_thread(extract_ocr_text, shot.png_bytes, 2500)
        if _RESTRICTED_PAGE_RE.search(ocr_txt):
            return ToolResult(
                ok=False,
                tool="SCREEN_TYPE_ANSWER",
                summary="Refused: this appears to be a graded/proctored exam, compliance quiz, or CAPTCHA check.",
                error="Restricted exam or anti-bot check detected.",
            )

        answer_text = text.strip()
        if not answer_text:
            solved = await router.analyze_image(
                prompt=f"{question}\nReply with ONLY the exact clean code or answer text (no extra explanation).",
                image_bytes=shot.png_bytes,
                mime_type="image/png",
            )
            answer_text = re.sub(r"^```[a-zA-Z0-9_-]*\n|\n```$", "", solved.text.strip()).strip()
            if not answer_text:
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary="Could not generate a clear answer from the screen.", error="Empty answer.")

        chosen_x, chosen_y = x, y
        identified: dict[str, Any] = {}
        if chosen_x is None or chosen_y is None:
            identified = await analyzer.identify_ui_target(target.strip() or "answer input field")
            if not identified.get("found"):
                return ToolResult(
                    ok=False,
                    tool="SCREEN_TYPE_ANSWER",
                    summary=f"Could not locate '{target}' on screen ({identified.get('reason') or identified.get('error')}). Answer ready:\n{answer_text}",
                    error="Answer box not located.",
                    data={"answer": answer_text, "identified": identified},
                )
            chosen_x, chosen_y = int(identified["x"]), int(identified["y"])

        mode = method.strip().lower()
        if mode not in {"type", "paste"}:
            mode = "type"

        if not _confirmed:
            preview = answer_text[:140].replace("\n", " ") + ("..." if len(answer_text) > 140 else "")
            return ToolResult(
                ok=False,
                tool="SCREEN_TYPE_ANSWER",
                summary=f"Confirmation required before clicking ({chosen_x}, {chosen_y}) and entering answer via {mode}.",
                requires_confirmation=True,
                confirmation_prompt=f"Click '{target}' at ({chosen_x}, {chosen_y}) and {mode} answer: \"{preview}\"?",
                data={"x": chosen_x, "y": chosen_y, "method": mode, "answer": answer_text},
            )

        sw, sh = int(identified.get("width") or 0), int(identified.get("height") or 0)
        click_kw = {"screen_w": sw, "screen_h": sh} if sw > 0 and sh > 0 else {}
        ok_click, click_err = await asyncio.to_thread(input_ctrl.click, int(chosen_x), int(chosen_y), "left", **click_kw)
        if not ok_click:
            return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Click failed: {click_err}", error=click_err)
        await asyncio.sleep(0.25)

        if mode == "paste":
            cb_res = await asyncio.to_thread(write_clipboard_sync, answer_text)
            if not cb_res.get("ok"):
                return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Clipboard copy failed: {cb_res.get('error')}", error=cb_res.get("error"))
            ok_type, type_err = await asyncio.to_thread(input_ctrl.press_key, "ctrl+v")
        else:
            ok_type, type_err = await asyncio.to_thread(
                input_ctrl.type_code_text,
                answer_text,
                auto_indent_editor=bool(auto_indent_editor),
            )

        if not ok_type:
            return ToolResult(ok=False, tool="SCREEN_TYPE_ANSWER", summary=f"Typing answer failed: {type_err}", error=type_err)

        await asyncio.sleep(0.3)
        verify_shot = await asyncio.to_thread(screen_mgr.capture_screen)
        verify_fname = verify_shot.path.name if verify_shot.ok and verify_shot.path else ""
        return ToolResult(
            ok=True,
            tool="SCREEN_TYPE_ANSWER",
            summary=f"Clicked ({chosen_x}, {chosen_y}) and entered {len(answer_text)} character(s) via {mode}.",
            data={
                "x": chosen_x,
                "y": chosen_y,
                "method": mode,
                "chars": len(answer_text),
                "verified": verify_shot.ok,
                "artifact_url": f"/api/vision/artifact/screenshots/{verify_fname}" if verify_fname else "",
            },
        )

    async def press_key(keys: str) -> ToolResult:
        if _use_remote_node():
            res = await node_bridge.call_tool(None, "press_key", {"keys": keys})
            if not res.get("ok"):
                err = str(res.get("error") or "Remote key press failed.")
                return ToolResult(ok=False, tool="PRESS_KEY", summary=err, error=err, data=res)
            return ToolResult(
                ok=True,
                tool="PRESS_KEY",
                summary=f"Pressed '{keys}' on remote node '{res.get('device_id', '')}'.",
                data={"keys": keys, "remote": res},
            )
        ok, err = await asyncio.to_thread(input_ctrl.press_key, keys)
        if not ok:
            return ToolResult(ok=False, tool="PRESS_KEY", summary=f"Key press failed: {err}", error=err)
        return ToolResult(ok=True, tool="PRESS_KEY", summary=f"Pressed key combination '{keys}'.", data={"keys": keys})

    async def scroll_screen(direction: str = "down", steps: int = 3) -> ToolResult:
        ok, err = await asyncio.to_thread(input_ctrl.scroll, direction, int(steps))
        if not ok:
            return ToolResult(ok=False, tool="SCROLL", summary=f"Scroll failed: {err}", error=err)
        return ToolResult(ok=True, tool="SCROLL", summary=f"Scrolled {direction} by {steps} step(s).", data={"direction": direction, "steps": steps})

    async def camera_capture(
        question: str = "Describe what is visible in this camera photo and read any visible text.",
        device_index: int = 0,
        _confirmed: bool = False,
    ) -> ToolResult:
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CAMERA_CAPTURE",
                summary="Authorization required before activating laptop camera.",
                requires_confirmation=True,
                confirmation_prompt="Activate laptop camera to capture and analyze a photo?",
                data={"device_index": device_index},
            )

        if on_camera_state is not None:
            on_camera_state(True)
        try:
            cap = await asyncio.to_thread(camera_mgr.capture_frame, int(device_index))
        finally:
            if on_camera_state is not None:
                on_camera_state(False)

        if not cap.ok:
            return ToolResult(ok=False, tool="CAMERA_CAPTURE", summary=cap.error or "Camera capture failed.", error=cap.error)

        fname = cap.path.name if cap.path else ""
        analysis = await camera_mgr.analyze_image_bytes(
            router=router,
            image_bytes=cap.jpeg_bytes,
            mime_type="image/jpeg",
            question=question,
        )
        return ToolResult(
            ok=True,
            tool="CAMERA_CAPTURE",
            summary=analysis["analysis"],
            data={
                "path": str(cap.path) if cap.path else "",
                "filename": fname,
                "artifact_url": f"/api/vision/artifact/camera/{fname}" if fname else "",
                "width": cap.width,
                "height": cap.height,
                **analysis,
            },
        )

    async def camera_study(
        question: str = "Read all handwritten/printed text, explain diagrams or math problems, and produce clear study notes.",
        device_index: int = 0,
        _confirmed: bool = False,
    ) -> ToolResult:
        if not _confirmed:
            return ToolResult(
                ok=False,
                tool="CAMERA_STUDY",
                summary="Camera authorization required before capturing notes/document for study mode.",
                requires_confirmation=True,
                confirmation_prompt="Turn on the camera indicator, capture a photo of your notes/document, and analyze it?",
                data={"device_index": device_index},
            )
        if on_camera_state is not None:
            on_camera_state(True)
        try:
            cap = await asyncio.to_thread(camera_mgr.capture_frame, int(device_index))
        finally:
            if on_camera_state is not None:
                on_camera_state(False)
        if not cap.ok:
            return ToolResult(ok=False, tool="CAMERA_STUDY", summary=cap.error or "Camera capture failed.", error=cap.error)
        fname = cap.path.name if cap.path else ""
        ocr_text = await asyncio.to_thread(extract_ocr_text, cap.jpeg_bytes, 3000)
        study_q = f"{question}\n\nOCR extract hint:\n{ocr_text}" if ocr_text else question
        analysis = await camera_mgr.analyze_image_bytes(
            router=router,
            image_bytes=cap.jpeg_bytes,
            mime_type="image/jpeg",
            question=study_q,
        )
        return ToolResult(
            ok=True,
            tool="CAMERA_STUDY",
            summary=analysis["analysis"],
            data={
                "path": str(cap.path) if cap.path else "",
                "filename": fname,
                "artifact_url": f"/api/vision/artifact/camera/{fname}" if fname else "",
                "ocr_text": ocr_text,
                **analysis,
            },
        )

    async def ocr_image(image_path: str) -> ToolResult:
        try:
            resolved = _resolve_safe_path(image_path)
        except ValueError as exc:
            return ToolResult(ok=False, tool="OCR_IMAGE", summary=str(exc), error=str(exc))
        if not resolved.is_file():
            return ToolResult(ok=False, tool="OCR_IMAGE", summary=f"Image not found: {resolved}", error="File not found.")
        text = await asyncio.to_thread(extract_ocr_text, resolved.read_bytes(), 4000)
        return ToolResult(
            ok=True,
            tool="OCR_IMAGE",
            summary=f"Extracted {len(text)} character(s) of text from {resolved.name}." if text else f"No readable text detected in {resolved.name}.",
            data={"path": str(resolved), "ocr_text": text},
        )

    async def circle_search(
        action: str = "launch_overlay",
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        prompt: str = "",
    ) -> ToolResult:
        act = (action or "launch_overlay").strip().lower()
        if act == "launch_overlay" or x is None or y is None or width is None or height is None:
            from paradox.desktop import launch_circle_overlay

            launched = await asyncio.to_thread(launch_circle_overlay, 8765)
            if not launched.get("ok"):
                return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=str(launched.get("error")), error=launched.get("error"))
            return ToolResult(
                ok=True,
                tool="CIRCLE_SEARCH",
                summary="Opened the Circle-to-Search lasso overlay. Draw a circle or box around anything on screen.",
                data=launched,
            )

        shot = await asyncio.to_thread(screen_mgr.capture_screen, False)
        if not shot.ok:
            return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=shot.error or "Screen capture failed.", error=shot.error)

        from paradox.vision.circle_search import crop_region_from_png, run_circle_action

        cropped = await asyncio.to_thread(
            crop_region_from_png,
            shot.png_bytes,
            int(x),
            int(y),
            int(width),
            int(height),
            output_dir=screen_mgr.output_dir,
            save_to_disk=False,
        )
        if not cropped.get("ok"):
            return ToolResult(ok=False, tool="CIRCLE_SEARCH", summary=str(cropped.get("error")), error=cropped.get("error"))

        res = await run_circle_action(
            act,
            crop_bytes=cropped["png_bytes"],
            router=router,
            prompt=prompt,
        )
        if cropped.get("artifact_url"):
            res["artifact_url"] = cropped["artifact_url"]
        return ToolResult(
            ok=bool(res.get("ok")),
            tool="CIRCLE_SEARCH",
            summary=str(res.get("summary") or res.get("error") or "Circle search completed."),
            error=res.get("error"),
            data={k: v for k, v in res.items() if k != "png_bytes"},
        )

    registry.register(
        ToolSpec(
            name="SCREENSHOT",
            category="vision",
            description="Capture a screenshot of the Linux desktop and extract OCR text preview",
            parameters={},
            handler=take_screenshot,
        )
    )
    registry.register(
        ToolSpec(
            name="VISION_ANALYSIS",
            category="vision",
            description="Analyze the current screen or a saved image using the multimodal vision model and OCR",
            parameters={"question": "what to inspect or answer about the screen/image", "image_path": "optional path to an image file (omit to analyze current screen)"},
            handler=vision_analysis,
        )
    )
    registry.register(
        ToolSpec(
            name="CLICK_SCREEN",
            category="input",
            description="Click on screen using Capture->Analyze->Identify->Validate->Execute->Verify (never clicks blindly)",
            parameters={"target": "visual description of button/field to locate and click", "x": "optional x pixel", "y": "optional y pixel", "button": "'left', 'double', or 'right'"},
            handler=click_screen,
        )
    )
    registry.register(
        ToolSpec(
            name="TYPE_TEXT",
            category="input",
            description="Type text (supporting newlines, tabs, and code auto-indent clearing) into the currently focused application input",
            parameters={"text": "text string to type", "auto_indent_editor": "true/false clear editor auto-indent after newlines"},
            required_params=("text",),
            handler=type_text,
        )
    )
    registry.register(
        ToolSpec(
            name="SCREEN_TYPE_ANSWER",
            category="vision",
            description="Capture practice question on screen, locate the answer box, ask confirmation, click it, and enter answer via real keystrokes (method='type' for no-paste editors) or Ctrl+V paste (method='paste')",
            parameters={
                "text": "optional answer/code to enter (if omitted, Vision AI solves the visible practice question)",
                "question": "optional solving instruction for Vision AI",
                "target": "visual description of the answer field or code editor",
                "method": "'type' (OS keystrokes, works when paste is blocked) or 'paste' (Ctrl+V)",
                "auto_indent_editor": "true/false clear editor auto-indent on newlines (default true)",
            },
            requires_confirmation=True,
            handler=screen_type_answer,
        )
    )
    registry.register(
        ToolSpec(
            name="PRESS_KEY",
            category="input",
            description="Press a keyboard key or shortcut (e.g. Return, Escape, ctrl+c, ctrl+v, ctrl+l, alt+tab)",
            parameters={"keys": "key name or shortcut combination"},
            required_params=("keys",),
            handler=press_key,
        )
    )
    registry.register(
        ToolSpec(
            name="SCROLL",
            category="input",
            description="Scroll the active window up or down",
            parameters={"direction": "'up' or 'down'", "steps": "number of scroll steps (1-15)"},
            handler=scroll_screen,
        )
    )
    registry.register(
        ToolSpec(
            name="CAMERA_CAPTURE",
            category="camera",
            description="Capture a photo from the laptop camera (authorization-gated with visible HUD indicator) and analyze/OCR it",
            parameters={"question": "what to analyze or read in the captured photo", "device_index": "camera index (default 0)"},
            requires_confirmation=True,
            handler=camera_capture,
        )
    )
    registry.register(
        ToolSpec(
            name="CAMERA_STUDY",
            category="camera",
            description="Capture notes, textbook pages, math problems, or diagrams via webcam (confirmation-gated + indicator) and explain/summarize them with OCR + Vision AI",
            parameters={"question": "what to explain or solve from the captured page", "device_index": "camera index (default 0)"},
            requires_confirmation=True,
            handler=camera_study,
        )
    )
    registry.register(
        ToolSpec(
            name="OCR_IMAGE",
            category="vision",
            description="Extract readable text from an image file using Tesseract OCR",
            parameters={"image_path": "path to image file inside user home"},
            required_params=("image_path",),
            handler=ocr_image,
        )
    )
    registry.register(
        ToolSpec(
            name="CIRCLE_SEARCH",
            category="vision",
            description="Launch interactive Circle-to-Search lasso overlay or run ask/ocr/translate/search/3d on a screen region",
            parameters={
                "action": "'launch_overlay', 'ask', 'ocr', 'translate', 'search', or '3d'",
                "x": "optional crop x",
                "y": "optional crop y",
                "width": "optional crop width",
                "height": "optional crop height",
                "prompt": "optional custom question",
            },
            handler=circle_search,
        )
    )

    async def screen_recall(query: str = "", action: str = "search", limit: int = 8) -> ToolResult:
        import json as _json
        from datetime import datetime as _dt, timezone as _tz
        from paradox.config import DATA_DIR as _DATA_DIR

        recall_path = _DATA_DIR / "screen_recall.json"
        act = (action or "search").strip().lower()
        if act == "clear":
            if recall_path.is_file():
                recall_path.unlink()
            return ToolResult(ok=True, tool="SCREEN_RECALL", summary="Cleared saved screen recall history.")

        entries: list[dict[str, Any]] = []
        if recall_path.is_file():
            try:
                loaded = _json.loads(recall_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    entries = loaded
            except Exception:
                entries = []

        if act == "capture":
            shot = await asyncio.to_thread(screen_mgr.capture_screen)
            if not shot.ok:
                return ToolResult(ok=False, tool="SCREEN_RECALL", summary=shot.error or "Screen capture failed.", error=shot.error)
            ocr_txt = await asyncio.to_thread(extract_ocr_text, shot.png_bytes, 1800)
            if _RESTRICTED_PAGE_RE.search(ocr_txt) or re.search(r"\b(password|1password|bitwarden|otp|cvv|incognito)\b", ocr_txt, re.I):
                return ToolResult(ok=True, tool="SCREEN_RECALL", summary="Skipped screen recall capture due to privacy filter (sensitive screen detected).")
            entries.insert(0, {"timestamp": _dt.now(_tz.utc).isoformat(), "text": ocr_txt[:1500]})
            recall_path.parent.mkdir(parents=True, exist_ok=True)
            recall_path.write_text(_json.dumps(entries[:60], ensure_ascii=False, indent=2), encoding="utf-8")
            return ToolResult(ok=True, tool="SCREEN_RECALL", summary=f"Saved screen snapshot to recall timeline ({len(ocr_txt)} chars).", data={"saved": entries[0]})

        q = (query or "").strip().lower()
        matched = [e for e in entries if not q or q in str(e.get("text", "")).lower()][:max(1, min(int(limit), 20))]
        return ToolResult(
            ok=True,
            tool="SCREEN_RECALL",
            summary=f"Found {len(matched)} screen recall snapshot(s)" + (f" matching '{query}'." if query else "."),
            data={"snapshots": matched},
        )

    registry.register(
        ToolSpec(
            name="SCREEN_RECALL",
            category="vision",
            description="Capture or search your local OCR Screen Recall timeline (skips sensitive/password screens)",
            parameters={"query": "optional keyword to search in past screen text", "action": "'search', 'capture', or 'clear'", "limit": "max snapshots (default 8)"},
            handler=screen_recall,
        )
    )
