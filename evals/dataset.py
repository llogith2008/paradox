"""Stratified evaluation dataset (52 deterministic cases across 4 complexity tiers)."""

from __future__ import annotations

from typing import Any

# Each case: id, stratum (simple|medium|complex|very_complex), kind, input, expected
EVAL_CASES: list[dict[str, Any]] = [
    # --- Simple: Fast-path routing (14) ---
    {"id": "fp_01", "stratum": "simple", "kind": "fast_path", "input": "take a screenshot", "expected": "SCREENSHOT"},
    {"id": "fp_02", "stratum": "simple", "kind": "fast_path", "input": "screenshot", "expected": "SCREENSHOT"},
    {"id": "fp_03", "stratum": "simple", "kind": "fast_path", "input": "battery status", "expected": "SYSTEM_INFO"},
    {"id": "fp_04", "stratum": "simple", "kind": "fast_path", "input": "cpu usage", "expected": "SYSTEM_INFO"},
    {"id": "fp_05", "stratum": "simple", "kind": "fast_path", "input": "what is on my screen?", "expected": "VISION_ANALYSIS"},
    {"id": "fp_06", "stratum": "simple", "kind": "fast_path", "input": "analyze my screen", "expected": "VISION_ANALYSIS"},
    {"id": "fp_07", "stratum": "simple", "kind": "fast_path", "input": "play lo-fi beats on youtube", "expected": "YOUTUBE_PLAY"},
    {"id": "fp_08", "stratum": "simple", "kind": "fast_path", "input": "pause music", "expected": "MEDIA_CONTROL"},
    {"id": "fp_09", "stratum": "simple", "kind": "fast_path", "input": "next song", "expected": "MEDIA_CONTROL"},
    {"id": "fp_10", "stratum": "simple", "kind": "fast_path", "input": "set volume to 65%", "expected": "SYSTEM_MEDIA_CTRL"},
    {"id": "fp_11", "stratum": "simple", "kind": "fast_path", "input": "mute audio", "expected": "SYSTEM_MEDIA_CTRL"},
    {"id": "fp_12", "stratum": "simple", "kind": "fast_path", "input": "turn on focus mode for 30 minutes", "expected": "FOCUS_MODE"},
    {"id": "fp_13", "stratum": "simple", "kind": "fast_path", "input": "start coding workspace", "expected": "WORKSPACE_PROFILE"},
    {"id": "fp_14", "stratum": "simple", "kind": "fast_path", "input": "calc 12 * 8 + 4", "expected": "CALC_CONVERT"},

    # --- Simple/Medium: Language & mood detection (12) ---
    {"id": "lang_01", "stratum": "simple", "kind": "lang", "input": "Hello, how are you?", "expected": "english"},
    {"id": "lang_02", "stratum": "simple", "kind": "lang", "input": "Hey Paradox, epdi irukka?", "expected": "tanglish"},
    {"id": "lang_03", "stratum": "simple", "kind": "lang", "input": "vanakkam macha nalla irukkiya", "expected": "tanglish"},
    {"id": "lang_04", "stratum": "simple", "kind": "lang", "input": "வணக்கம் எப்படி இருக்கீங்க", "expected": "tamil"},
    {"id": "lang_05", "stratum": "medium", "kind": "lang", "input": "indha code error solve pannunga bro", "expected": "tanglish"},
    {"id": "lang_06", "stratum": "medium", "kind": "lang", "input": "Open Chrome and summarize the docs", "expected": "english"},
    {"id": "mood_01", "stratum": "simple", "kind": "mood", "input": "This build is broken and not working again!!!", "expected": "stressed"},
    {"id": "mood_02", "stratum": "medium", "kind": "mood", "input": "How does topological sort work in DAG schedulers?", "expected": "curious"},
    {"id": "mood_03", "stratum": "simple", "kind": "mood", "input": "Sounds good, thanks.", "expected": "calm"},
    {"id": "mood_04", "stratum": "medium", "kind": "mood", "input": "work aagala romba tension ah irukku", "expected": "stressed"},
    {"id": "conf_01", "stratum": "simple", "kind": "confirm", "input": "yes", "expected": True},
    {"id": "conf_02", "stratum": "simple", "kind": "confirm", "input": "cancel", "expected": False},

    # --- Medium: Plan parsing & DAG metadata preservation (10) ---
    {"id": "plan_01", "stratum": "medium", "kind": "plan_parse", "input": '```paradox-plan\n{"mode":"plan","goal":"check","steps":[{"id":"s1","tool":"SYSTEM_INFO","args":{},"reason":"baseline"}]}\n```', "expected": {"steps": 1, "id": "s1", "reason": "baseline"}},
    {"id": "plan_02", "stratum": "medium", "kind": "plan_parse", "input": '```paradox-plan\n{"mode":"plan","goal":"dag","steps":[{"id":"a","tool":"WEB_SEARCH","args":{"query":"x"}},{"id":"b","tool":"READ_WEBPAGE","args":{"url":"$a.data.url"},"depends_on":["a"]}]}\n```', "expected": {"steps": 2, "depends_on": ["a"]}},
    {"id": "plan_03", "stratum": "medium", "kind": "plan_parse", "input": '<tool_call>{"tool":"FIND_FILE","args":{"query":"README"}}</tool_call>', "expected": {"steps": 1, "tool": "FIND_FILE"}},
    {"id": "plan_04", "stratum": "medium", "kind": "plan_parse", "input": "Just a normal helpful explanation with no tool call.", "expected": None},
    {"id": "plan_05", "stratum": "medium", "kind": "fast_path", "input": "put Chrome on left and Terminal on right", "expected": "WORKSPACE_TILE"},
    {"id": "plan_06", "stratum": "medium", "kind": "fast_path", "input": "open Firefox", "expected": "OPEN_APP"},
    {"id": "plan_07", "stratum": "medium", "kind": "fast_path", "input": "weather in Chennai", "expected": "GET_WEATHER"},
    {"id": "plan_08", "stratum": "medium", "kind": "fast_path", "input": "start pomodoro for 25 minutes", "expected": "POMODORO_TIMER"},
    {"id": "plan_09", "stratum": "medium", "kind": "confirm", "input": "seri", "expected": True},
    {"id": "plan_10", "stratum": "medium", "kind": "confirm", "input": "vendaam", "expected": False},

    # --- Complex: Secret blocking & safety (8) ---
    {"id": "sec_01", "stratum": "complex", "kind": "secret_block", "input": ("user_info", "api_key", "nvapi-1234567890abcdef123456"), "expected": True},
    {"id": "sec_02", "stratum": "complex", "kind": "secret_block", "input": ("notes", "wifi", "AIzaSyD12345678901234567890123"), "expected": True},
    {"id": "sec_03", "stratum": "complex", "kind": "secret_block", "input": ("user_info", "password", "hunter2"), "expected": True},
    {"id": "sec_04", "stratum": "complex", "kind": "secret_block", "input": ("user_info", "github_token", "ghp_1234567890abcdefghij12345"), "expected": True},
    {"id": "sec_05", "stratum": "complex", "kind": "secret_block", "input": ("user_info", "favorite_editor", "VS Code"), "expected": False},
    {"id": "sec_06", "stratum": "complex", "kind": "secret_block", "input": ("project", "stack", "FastAPI + SQLite WAL"), "expected": False},
    {"id": "sec_07", "stratum": "complex", "kind": "dag_waves", "input": [("a", []), ("b", []), ("c", ["a", "b"])], "expected": [["a", "b"], ["c"]]},
    {"id": "sec_08", "stratum": "complex", "kind": "dag_cycle", "input": [("a", ["b"]), ("b", ["a"])], "expected": "ValueError"},

    # --- Very Complex: Multi-agent, folding, frame-delta & AI-slop UI gates (8) ---
    {"id": "vc_01", "stratum": "very_complex", "kind": "dag_waves", "input": [("r1", []), ("r2", []), ("r3", []), ("v", ["r1", "r2"]), ("s", ["v", "r3"])], "expected": [["r1", "r2", "r3"], ["v"], ["s"]]},
    {"id": "vc_02", "stratum": "very_complex", "kind": "no_ai_slop_ui", "input": "index.html", "expected": True},
    {"id": "vc_03", "stratum": "very_complex", "kind": "no_xss_innerhtml", "input": "app.js", "expected": True},
    {"id": "vc_04", "stratum": "very_complex", "kind": "frame_delta_efficiency", "input": "static_and_roi", "expected": 0.60},
    {"id": "vc_05", "stratum": "very_complex", "kind": "context_folding", "input": "30_verbose_turns", "expected": 0.50},
    {"id": "vc_06", "stratum": "very_complex", "kind": "circuit_breaker", "input": "failover_after_2", "expected": True},
    {"id": "vc_07", "stratum": "very_complex", "kind": "dag_parallel_speedup", "input": "3_workers_80ms", "expected": 1.8},
    {"id": "vc_08", "stratum": "very_complex", "kind": "secret_block", "input": ("notes", "openai", "sk-1234567890abcdefghij"), "expected": True},
]
