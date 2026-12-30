"""Official Antigravity CLI (`agy`) model provider for PARADOX.

Wraps the documented, sanctioned ``agy -p`` / ``--output-format stream-json``
interface so PARADOX stays intact (HUD, 167 tools, SafetyProbe, DuplexRuntime)
while delegating reasoning/replies to the selected Antigravity model
(e.g. ``gemini-helium-low``, ``gemini-helium-high``, ``gemini-4-hydrogen-high``).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError

_FALLBACK_AGY_BIN = Path("/data/workspace/Logith_P/bin/agy")
_FALLBACK_AGY_HOME = Path("/data/workspace/Logith_P/.agy-home")


def find_agy_binary() -> str | None:
    """Locate the official ``agy`` CLI binary."""
    explicit = os.environ.get("AGY_BIN", "").strip()
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return explicit
    found = shutil.which("agy")
    if found:
        return found
    if _FALLBACK_AGY_BIN.is_file() and os.access(_FALLBACK_AGY_BIN, os.X_OK):
        return str(_FALLBACK_AGY_BIN)
    return None


def _build_agy_env() -> dict[str, str]:
    env = os.environ.copy()
    explicit_home = os.environ.get("AGY_HOME", "").strip()
    if explicit_home and Path(explicit_home).is_dir():
        env["HOME"] = explicit_home
    elif _FALLBACK_AGY_HOME.is_dir() and (Path(env.get("HOME", "")) / ".gemini").exists() is False:
        env["HOME"] = str(_FALLBACK_AGY_HOME)
    return env


def _format_prompt(system_prompt: str, messages: list[ChatMessage]) -> str:
    """Format PARADOX's system prompt and history for a single-turn ``agy -p`` call."""
    parts: list[str] = [
        "IMPORTANT RUNTIME ROLE:\n"
        "You are serving strictly as the TEXT BRAIN for PARADOX (an external desktop assistant).\n"
        "Do NOT call any of your own built-in tools (run_command, read_file, write_file, search_web, etc.).\n"
        "Respond directly with your reply (or PARADOX's ```paradox-plan``` / «RIL» action format when asked to act)."
    ]
    if system_prompt.strip():
        parts.append(f"SYSTEM INSTRUCTIONS:\n{system_prompt.strip()}")
    convo_lines: list[str] = []
    for msg in messages:
        if msg.role == "system" or not msg.content.strip():
            continue
        label = "ASSISTANT" if msg.role == "assistant" else "USER"
        convo_lines.append(f"{label}: {msg.content.strip()}")
    if not convo_lines:
        raise ProviderError("antigravity", "Cannot send an empty conversation")
    parts.append("CONVERSATION:\n" + "\n\n".join(convo_lines))
    parts.append("Respond now as ASSISTANT only (no tool invocations):")
    return "\n\n".join(parts)


class AntigravityProvider(AIProvider):
    """Official ``agy`` CLI backend letting PARADOX use Antigravity's selected model."""

    name = "antigravity"

    def __init__(self, binary_path: str | None = None) -> None:
        self._explicit_bin = binary_path

    def _bin(self) -> str | None:
        if self._explicit_bin:
            return self._explicit_bin
        return find_agy_binary()

    def is_configured(self) -> bool:
        return self._bin() is not None

    async def check_health(self, timeout_sec: float = 10.0) -> tuple[bool, str]:
        agy_bin = self._bin()
        if not agy_bin:
            return False, "agy CLI binary not found (set AGY_BIN)"
        try:
            proc = await asyncio.create_subprocess_exec(
                agy_bin,
                "models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_build_agy_env(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return False, f"agy models timed out after {timeout_sec:g}s"
            if proc.returncode != 0:
                detail = (stderr or stdout).decode("utf-8", errors="replace").strip()[:160]
                return False, detail or f"agy exited {proc.returncode}"
            lines = [
                ln.strip()
                for ln in stdout.decode("utf-8", errors="replace").splitlines()
                if ln.strip() and "Fetching" not in ln and "gemini" in ln.lower()
            ]
            return True, f"Connected via agy CLI ({len(lines)} model(s) visible)"
        except Exception as exc:
            return False, str(exc)

    def _build_cmd(self, agy_bin: str, prompt: str, *, model: str, output_format: str, timeout_sec: float) -> list[str]:
        t_int = max(10, int(timeout_sec))
        cmd = [
            agy_bin,
            "-p",
            prompt,
            "--output-format",
            output_format,
            "--disable-slash-commands",
            "--sandbox",
            "--print-timeout",
            f"{t_int}s",
        ]
        if model and model.strip():
            cmd.extend(["--model", model.strip()])
        return cmd

    async def generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 60.0,
        tools: list[dict[str, Any]] | None = None,
    ) -> ModelResponse:
        _ = (temperature, tools)
        agy_bin = self._bin()
        if not agy_bin:
            raise ProviderError(self.name, "agy CLI binary not found")

        prompt = _format_prompt(system_prompt, messages)
        eff_timeout = max(float(timeout_sec), 45.0)
        cmd = self._build_cmd(agy_bin, prompt, model=model, output_format="json", timeout_sec=eff_timeout)
        t0 = time.perf_counter()

        with tempfile.TemporaryDirectory(prefix="paradox_agy_") as cwd:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_build_agy_env(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=eff_timeout + 10.0)
            except asyncio.TimeoutError as exc:
                proc.kill()
                await proc.wait()
                raise ProviderError(self.name, f"agy timed out after {eff_timeout:g}s") from exc

        latency_ms = int((time.perf_counter() - t0) * 1000)
        raw_out = stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            err_txt = (stderr or stdout).decode("utf-8", errors="replace").strip()[:240]
            raise ProviderError(self.name, f"agy exit {proc.returncode}: {err_txt}")

        # Find the JSON payload line (warnings may precede it)
        parsed: dict[str, Any] | None = None
        for line in reversed(raw_out.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict) and ("response" in obj or "status" in obj):
                        parsed = obj
                        break
                except json.JSONDecodeError:
                    continue

        if parsed is None:
            raise ProviderError(self.name, f"Unexpected agy output: {raw_out[:200]}")

        if str(parsed.get("status") or "").upper() not in {"SUCCESS", ""}:
            raise ProviderError(self.name, f"agy status={parsed.get('status')}: {raw_out[:200]}")

        text = str(parsed.get("response") or "").strip()
        if not text:
            raise ProviderError(self.name, "Empty response from agy")

        u = parsed.get("usage") or {}
        usage = {
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
        }
        return ModelResponse(
            text=text,
            provider=self.name,
            model=model,
            latency_ms=latency_ms,
            usage=usage,
        )

    async def stream_generate(
        self,
        *,
        model: str,
        system_prompt: str,
        messages: list[ChatMessage],
        temperature: float = 0.65,
        timeout_sec: float = 60.0,
    ) -> AsyncIterator[str]:
        _ = temperature
        agy_bin = self._bin()
        if not agy_bin:
            raise ProviderError(self.name, "agy CLI binary not found")

        prompt = _format_prompt(system_prompt, messages)
        eff_timeout = max(float(timeout_sec), 45.0)
        cmd = self._build_cmd(agy_bin, prompt, model=model, output_format="stream-json", timeout_sec=eff_timeout)
        emitted = False

        with tempfile.TemporaryDirectory(prefix="paradox_agy_") as cwd:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_build_agy_env(),
            )
            try:
                assert proc.stdout is not None
                deadline = time.monotonic() + eff_timeout + 10.0
                while True:
                    remaining = max(0.1, deadline - time.monotonic())
                    try:
                        raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                    except asyncio.TimeoutError as exc:
                        proc.kill()
                        await proc.wait()
                        raise ProviderError(self.name, f"agy stream timed out after {eff_timeout:g}s") from exc
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    kind = evt.get("event")
                    if kind == "step_update":
                        su = evt.get("step_update") or {}
                        if su.get("step_type") == "agent_response":
                            delta = str(su.get("text_delta") or "")
                            if delta:
                                emitted = True
                                yield delta
                    elif kind == "result":
                        res = evt.get("result") or {}
                        if not emitted:
                            fallback_txt = str(res.get("response") or "")
                            if fallback_txt:
                                emitted = True
                                yield fallback_txt
                        if str(res.get("status") or "").upper() not in {"SUCCESS", ""}:
                            raise ProviderError(self.name, f"agy stream status={res.get('status')}")
                await proc.wait()
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

        if not emitted:
            err_txt = ""
            if proc.stderr is not None:
                try:
                    err_txt = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()[:200]
                except Exception:
                    pass
            raise ProviderError(self.name, f"Empty stream from agy. {err_txt}".strip())
