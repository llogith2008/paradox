"""Stage 2 verification tests: native tool schemas, retry backoff, DAG piping, and parallel execution."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from paradox.ai.base import AIProvider, ChatMessage, ModelResponse, ProviderError, ToolCall
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.memory.store import MemoryStore
from paradox.planner.engine import TaskPlanner
from paradox.tools import build_default_registry
from paradox.tools.base import ToolResult, ToolSpec


def test_stage2_tool_json_schema_and_native_tool_calls(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "s2.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")
    schemas = registry.to_tool_schemas(query="open chrome", max_tools=10)
    assert len(schemas) == 10
    assert all("name" in s and s["parameters"]["type"] == "object" for s in schemas)

    tc = ToolCall(id="tc_1", name="OPEN_APP", args={"app_name": "Chrome"})
    assert tc.name == "OPEN_APP"


def test_stage2_router_retry_with_backoff() -> None:
    settings = ParadoxSettings()
    router = ModelRouter(settings)
    attempts = {"count": 0}

    class _FlakyProvider(AIProvider):
        name = "gemini"

        def is_configured(self) -> bool:
            return True

        async def check_health(self, timeout_sec: float = 6.0):
            return True, "ok"

        async def generate(self, *, model, system_prompt, messages, temperature=0.65, timeout_sec=25.0, tools=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ProviderError("gemini", "HTTP 429 rate limited", 429, retry_after=0.01)
            return ModelResponse(text="Recovered after retry", provider="gemini", model=model, latency_ms=5)

    router.providers["gemini"] = _FlakyProvider()
    resp = asyncio.run(router.generate(system_prompt="sys", messages=[ChatMessage(role="user", content="hi")]))
    assert attempts["count"] == 2
    assert resp.text == "Recovered after retry"


def test_stage2_dag_variable_piping_and_parallel_execution(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "dag.db")
    registry = build_default_registry(store, plugins_dir=tmp_path / "plugins")
    active = {"count": 0, "max_concurrent": 0}

    async def _fetch_a(q: str) -> ToolResult:
        active["count"] += 1
        active["max_concurrent"] = max(active["max_concurrent"], active["count"])
        await asyncio.sleep(0.05)
        active["count"] -= 1
        return ToolResult(ok=True, tool="FETCH_A", summary=f"Got {q}", data={"url": "https://example.com/a"})

    async def _fetch_b(q: str) -> ToolResult:
        active["count"] += 1
        active["max_concurrent"] = max(active["max_concurrent"], active["count"])
        await asyncio.sleep(0.05)
        active["count"] -= 1
        return ToolResult(ok=True, tool="FETCH_B", summary=f"Got {q}", data={"items": ["x", "y"]})

    async def _consume(url: str, item: str) -> ToolResult:
        return ToolResult(ok=True, tool="CONSUME", summary=f"Used {url} + {item}", data={"url": url, "item": item})

    registry.register(ToolSpec(name="FETCH_A", category="test", description="A", parameters={"q": "q"}, handler=_fetch_a))
    registry.register(ToolSpec(name="FETCH_B", category="test", description="B", parameters={"q": "q"}, handler=_fetch_b))
    registry.register(ToolSpec(name="CONSUME", category="test", description="C", parameters={"url": "u", "item": "i"}, handler=_consume))

    class _FakeRouter:
        async def generate(self, *, system_prompt: str, messages, **kw):
            return ModelResponse(text="All DAG steps completed.", provider="gemini", model="fake", latency_ms=5)

    planner = TaskPlanner(registry=registry, router=_FakeRouter())  # type: ignore[arg-type]
    task, reply = asyncio.run(
        planner.run_plan(
            goal="Run parallel fetch then consume",
            raw_steps=[
                {"id": "step1", "tool": "FETCH_A", "args": {"q": "one"}},
                {"id": "step2", "tool": "FETCH_B", "args": {"q": "two"}},
                {"id": "step3", "tool": "CONSUME", "args": {"url": "$step1.data.url", "item": "$step2.data.items[1]"}},
            ],
            language="english",
            source="text",
            system_prompt="base",
        )
    )
    assert task.status == "completed"
    assert active["max_concurrent"] == 2
    assert task.steps[2].data == {"url": "https://example.com/a", "item": "y"}
    assert "DAG" in reply
