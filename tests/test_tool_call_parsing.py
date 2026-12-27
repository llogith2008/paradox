"""Regression tests for parsing <tool_call>, single-tool JSON, and paradox-plan blocks."""

from __future__ import annotations

import paradox.tools  # noqa: F401
from paradox.planner.engine import parse_plan_from_response


def test_parse_tool_call_tags_and_single_json() -> None:
    xml_reply = '<tool_call>\n{"tool": "OPEN_URL", "args": {"url": "file:///tmp/index.html"}}\n</tool_call>'
    plan = parse_plan_from_response(xml_reply)
    assert plan is not None
    assert plan["steps"] == [{"tool": "OPEN_URL", "args": {"url": "file:///tmp/index.html"}}]

    multi_reply = (
        "Let me do that.\n"
        '<tool_call>{"tool": "CREATE_FOLDER", "args": {"path": "~/Downloads/demo"}}</tool_call>\n'
        '<tool_call>{"name": "OPEN_FILE", "arguments": {"path": "~/Downloads/demo"}}</tool_call>'
    )
    multi = parse_plan_from_response(multi_reply)
    assert multi is not None and len(multi["steps"]) == 2
    assert multi["steps"][1]["tool"] == "OPEN_FILE"

    raw_single = '{"tool": "TYPE_TEXT", "args": {"text": "print(1)"}}'
    single = parse_plan_from_response(raw_single)
    assert single is not None
    assert single["steps"][0]["tool"] == "TYPE_TEXT"
