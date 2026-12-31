"""Tests for PARADOX's hierarchical two-brain vision router (Role 3) & host router (Role 1)."""

from __future__ import annotations

import asyncio
import io
from typing import Any

from PIL import Image

from paradox.ai.base import ModelResponse, ProviderError
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.memory.context import _match_fast_path_plan
from paradox.runtime.skydive_cursor import SkydiveCursorAgent


class _StubVisionProvider:
    def __init__(self, name: str, *, fail: bool = False, text: str = "ok") -> None:
        self.name = name
        self.fail = fail
        self.text = text
        self.calls: list[tuple[str, str]] = []

    def is_configured(self) -> bool:
        return True

    async def analyze_image(self, *, model: str, prompt: str, **kwargs: Any) -> ModelResponse:
        self.calls.append((self.name, model))
        if self.fail:
            raise ProviderError(self.name, f"{self.name} boom", status_code=503)
        return ModelResponse(text=self.text, provider=self.name, model=model, latency_ms=12)

    async def stream_analyze_image(self, *, model: str, prompt: str, **kwargs: Any):
        self.calls.append((self.name, model))
        if self.fail:
            raise ProviderError(self.name, f"{self.name} stream boom", status_code=503)
        yield self.text


def _make_jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 120), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_router_vision_tiers_dedup_and_no_modal_override(monkeypatch) -> None:
    monkeypatch.delenv("VISION_EXPERT_BASE_URL", raising=False)
    settings = ParadoxSettings(
        vision_provider="gemini",
        vision_model="gemini-3.1-flash-lite",
        vision_fallback_provider="nvidia",
        vision_fallback_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        vision_expert_provider="nvidia",
        vision_expert_model="nvidia/nemotron-3.5-super-vl-120b-a12b",
    )
    router = ModelRouter(settings)

    fast_attempts = router._vision_attempts("fast")
    assert fast_attempts[0][:2] == ("gemini", "gemini-3.1-flash-lite")
    assert ("modal_qwen", "qwen4-35b-a3b") not in [(p, m) for p, m, _ in fast_attempts[:2]]

    expert_attempts = router._vision_attempts("expert")
    assert expert_attempts[0][:2] == ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b")
    assert expert_attempts[1][:2] == ("gemini", "gemini-3-flash-preview")

    # Expert failure falls back cleanly to Gemini and records health failure.
    router.providers["nvidia"] = _StubVisionProvider("nvidia", fail=True)  # type: ignore[assignment]
    router.providers["gemini"] = _StubVisionProvider("gemini", text='{"pass": true, "observed": "ok", "missing": ""}')  # type: ignore[assignment]
    router.providers["modal_qwen"] = _StubVisionProvider("modal_qwen", text="fast")  # type: ignore[assignment]

    resp = asyncio.run(router.analyze_image(prompt="audit", image_bytes=_make_jpeg((10, 10, 10)), tier="expert"))
    assert resp.provider == "gemini" and resp.used_fallback is True
    assert router.last_vision_tier == "expert"
    assert router.health_snapshot()

    # Backwards-compatible call without tier= defaults to "fast".
    resp_fast = asyncio.run(router.analyze_image(prompt="scan", image_bytes=_make_jpeg((20, 20, 20))))
    assert resp_fast.provider == "gemini" and router.last_vision_tier == "fast"


def test_router_registers_optional_expert_vision_slot(monkeypatch) -> None:
    monkeypatch.setenv("VISION_EXPERT_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("VISION_EXPERT_API_KEY", "sk-or-test")
    monkeypatch.setenv("PARADOX_VISION_EXPERT_MODEL", "anthropic/claude-sonnet-4.5")
    router = ModelRouter(ParadoxSettings())
    assert "expert_vision" in router.providers
    assert router.providers["expert_vision"].is_configured() is True


def test_skydive_escalates_only_on_hard_steps_and_audit() -> None:
    b0, b1, b2 = _make_jpeg((15, 15, 15)), _make_jpeg((235, 235, 235)), _make_jpeg((40, 180, 90))
    frames = iter([b0, b0, b1, b2, b2])  # step 1 unchanged -> step 2 escalates; step 2 & 3 change -> drops back to fast!
    tiers_seen: list[tuple[str, str]] = []
    progress: list[str] = []

    class _StubBridge:
        default_target = "dev1"

        def is_remote_target_active(self) -> bool:
            return True

        def active_device_os(self, device_id=None) -> str:
            return "windows"

        def session_has_capability(self, cap: str, device_id=None) -> bool:
            return False

        async def screenshot_bytes(self, **kwargs: Any):
            return (True, next(frames, b1), 1920, 1080, "test", None)

        async def call_batch(self, steps: list[dict[str, Any]], **kwargs: Any):
            return {"ok": True, "data": {"screenshot": {"jpeg_b64": "", "width": 1920, "height": 1080}}}

    replies = iter([
        ['«click 400,400»'],         # step 1: routine -> fast (no pixel change)
        ['«click 500,500»'],         # step 2: no_change_streak==1 -> expert! (pixels change)
        ['«click 600,600»'],         # step 3: recovered -> drops back to fast!
        ['«done "finished"»'],       # step 4: QA audit -> expert!
    ])

    class _TwoBrainRouter:
        last_vision_provider = "modal_qwen/qwen4-35b-a3b"

        async def stream_analyze_image(self, *, tier: str = "fast", **kwargs: Any):
            tiers_seen.append(("stream", tier))
            for ch in next(replies):
                yield ch

        async def analyze_image(self, *, tier: str = "fast", **kwargs: Any):
            tiers_seen.append(("audit", tier))
            return ModelResponse(
                text='{"pass": true, "observed": "verified ok", "missing": ""}',
                provider="nvidia",
                model="nvidia/nemotron-3.5-super-vl-120b-a12b",
                latency_ms=25,
            )

    async def _on_step(evt: dict[str, Any]) -> None:
        progress.append(str(evt.get("text") or ""))

    res = asyncio.run(
        SkydiveCursorAgent(router=_TwoBrainRouter(), node_bridge=_StubBridge()).run_goal(
            "click buttons and verify", max_steps=6, on_step=_on_step
        )
    )
    assert res["ok"] is True and res["done"] is True
    assert tiers_seen == [
        ("stream", "fast"),
        ("stream", "expert"),
        ("stream", "fast"),
        ("stream", "fast"),
        ("audit", "expert"),
    ]
    assert res["expert_steps"] == 1
    assert res["fast_steps"] == 2
    assert any("[S2]" in p for p in progress)


def test_role1_host_router_prefers_native_api_and_terminal(monkeypatch) -> None:
    monkeypatch.setenv("PARADOX_CURSOR_FIRST", "1")

    sw = _match_fast_path_plan("switch to Paint")
    assert sw is not None and sw["steps"][0] == {"tool": "SWITCH_WINDOW", "args": {"title_query": "Paint"}, "reason": "Host router window switch"}

    sw2 = _match_fast_path_plan("focus Apple Music")
    assert sw2 is not None and sw2["steps"][0]["tool"] == "SWITCH_WINDOW"

    url1 = _match_fast_path_plan("open blender.org/download")
    assert url1 is not None and url1["steps"][0]["tool"] == "OPEN_URL" and url1["steps"][0]["args"]["url"] == "https://blender.org/download"

    url2 = _match_fast_path_plan("go to https://github.com/llogith2008/paradox")
    assert url2 is not None and url2["steps"][0]["tool"] == "OPEN_URL"

    wg = _match_fast_path_plan("check winget")
    assert wg is not None and wg["steps"][0]["tool"] == "RUN_TERMINAL" and "winget" in wg["steps"][0]["args"]["command"]

    ps = _match_fast_path_plan("list processes")
    assert ps is not None and ps["steps"][0]["tool"] == "RUN_TERMINAL"

    # Pure app launch routes natively via OPEN_APP; compound GUI goals stay on SKYDIVE_CURSOR_TASK!
    oa = _match_fast_path_plan("open chrome")
    assert oa is not None and oa["steps"][0]["tool"] == "OPEN_APP"

    gui = _match_fast_path_plan("open ms paint and draw a house")
    assert gui is not None and gui["steps"][0]["tool"] == "SKYDIVE_CURSOR_TASK"
