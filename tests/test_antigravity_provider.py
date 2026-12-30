"""Tests for the official Antigravity (`agy` CLI) provider integration."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from paradox.ai.antigravity_provider import AntigravityProvider, _format_prompt
from paradox.ai.base import ChatMessage
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings


class _FakeProc:
    def __init__(self, stdout_lines: list[bytes], stderr: bytes = b"", returncode: int = 0) -> None:
        self._lines = list(stdout_lines)
        self._stdout_all = b"".join(stdout_lines)
        self._stderr = stderr
        self.returncode = returncode
        self.stdout = self
        self.stderr = self

    async def readline(self) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)

    async def read(self) -> bytes:
        return self._stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout_all, self._stderr

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


def test_format_prompt_constrains_role_without_tools() -> None:
    p = _format_prompt("Be helpful.", [ChatMessage(role="user", content="Hi")])
    assert "TEXT BRAIN for PARADOX" in p
    assert "Do NOT call any of your own built-in tools" in p
    assert "USER: Hi" in p


def test_antigravity_provider_generate_parses_json() -> None:
    payload = {
        "conversation_id": "abc",
        "status": "SUCCESS",
        "response": "Hello from Antigravity!\n",
        "duration_seconds": 1.2,
        "usage": {"input_tokens": 100, "output_tokens": 12},
    }
    fake_proc = _FakeProc([b"warning: ignored\n", (json.dumps(payload) + "\n").encode("utf-8")])
    prov = AntigravityProvider(binary_path="/usr/bin/fake-agy")

    async def _fake_exec(*cmd, **kwargs):
        assert "--disable-slash-commands" in cmd
        assert "--sandbox" in cmd
        assert "--model" in cmd and "gemini-helium-low" in cmd
        return fake_proc

    with patch("paradox.ai.antigravity_provider.asyncio.create_subprocess_exec", side_effect=_fake_exec):
        resp = asyncio.run(
            prov.generate(
                model="gemini-helium-low",
                system_prompt="You are PARADOX.",
                messages=[ChatMessage(role="user", content="Say hi")],
            )
        )
    assert resp.text == "Hello from Antigravity!"
    assert resp.provider == "antigravity"
    assert resp.model == "gemini-helium-low"
    assert resp.usage == {"input_tokens": 100, "output_tokens": 12}


def test_antigravity_provider_stream_parses_ndjson() -> None:
    lines = [
        (json.dumps({"event": "init"}) + "\n").encode("utf-8"),
        (json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Hello "}}) + "\n").encode("utf-8"),
        (json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "Logith!"}}) + "\n").encode("utf-8"),
        (json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Hello Logith!"}}) + "\n").encode("utf-8"),
    ]
    fake_proc = _FakeProc(lines)
    prov = AntigravityProvider(binary_path="/usr/bin/fake-agy")

    async def _fake_exec(*cmd, **kwargs):
        assert "stream-json" in cmd
        return fake_proc

    async def _collect() -> str:
        out: list[str] = []
        with patch("paradox.ai.antigravity_provider.asyncio.create_subprocess_exec", side_effect=_fake_exec):
            async for delta in prov.stream_generate(
                model="gemini-helium-low",
                system_prompt="Be concise.",
                messages=[ChatMessage(role="user", content="Greet")],
            ):
                out.append(delta)
        return "".join(out)

    assert asyncio.run(_collect()) == "Hello Logith!"


def test_router_registers_antigravity_models() -> None:
    router = ModelRouter(ParadoxSettings())
    assert "antigravity" in router.providers
    cat = router.catalog()
    agy_models = [m["id"] for m in cat if m["provider"] == "antigravity"]
    assert "gemini-helium-low" in agy_models
    assert "gemini-helium-high" in agy_models
    assert "gemini-4-hydrogen-high" in agy_models
    router.select_primary("antigravity", "gemini-helium-low")
    assert router.settings.primary_provider == "antigravity"
    assert router.settings.primary_model == "gemini-helium-low"
