"""Short-term task context and conversation orchestration."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from paradox.ai.base import ChatMessage
from paradox.ai.personality import (
    build_system_prompt,
    detect_language_style,
    detect_mood,
    wants_detailed_answer,
)
from paradox.ai.router import ModelRouter
from paradox.config import ParadoxSettings
from paradox.memory.folding import ContextFolder
from paradox.memory.store import MemoryStore, SensitiveDataError
from paradox.planner.engine import (
    EventCallback,
    TaskPlanner,
    parse_confirmation_intent,
    parse_plan_from_response,
    planner_instructions,
)

_REMEMBER_PATTERNS = (
    re.compile(r"^(?:please\s+)?remember\s+(?:that\s+)?my\s+([a-zA-Z0-9 _-]{2,40}?)\s+is\s+(.+)$", re.IGNORECASE),
    re.compile(r"^(?:please\s+)?remember\s+(?:that\s+)?(.+)$", re.IGNORECASE),
)


@dataclass
class ShortTermContext:
    """In-memory working state for the current session."""

    active_language: str = "english"
    last_mood: str = "calm"
    active_topic: str = ""
    recent_notes: list[str] = field(default_factory=list)


_FAST_YT_PLAY_RE = re.compile(r"^(?:play|stream)\s+(.+?)\s+(?:on|in)\s+youtube[.!?]*$", re.IGNORECASE)
_FAST_TILE_RE = re.compile(
    r"^(?:put|set|tile|snap|place|open)\s+(.+?)\s+(?:on\s+(?:the\s+)?)?left(?:\s+side)?\s+(?:and|&)\s+(.+?)\s+(?:on\s+(?:the\s+)?)?right(?:\s+side)?[.!?]*$",
    re.IGNORECASE,
)
_FAST_SCREENSHOT_RE = re.compile(r"^(?:take\s+(?:a\s+)?)?screenshot[.!?]*$", re.IGNORECASE)
_FAST_VISION_RE = re.compile(
    r"^(?:(?:scan|check|analyze|read|describe|explain|summarize)\s+(?:my\s+|the\s+)?screen|what(?:'s| is)\s+(?:on\s+)?(?:my\s+|the\s+)?screen(?:\s+now|\s+right\s+now)?)[.!?]*$",
    re.IGNORECASE,
)
_FAST_SYSINFO_RE = re.compile(
    r"^(?:what(?:'s| is)?\s+(?:my\s+)?)?(?:battery|cpu|ram|memory|disk|storage|system)\s*(?:status|info|usage|level|percent)?[.!?]*$",
    re.IGNORECASE,
)
_FAST_MEDIA_RE = re.compile(
    r"^(pause|resume|play|next|previous|prev|skip|stop)\s+(?:the\s+)?(?:music|media|song|track|spotify|audio|playback)[.!?]*$",
    re.IGNORECASE,
)
_FAST_OPEN_APP_RE = re.compile(r"^(?:open|launch|start)\s+([a-zA-Z0-9 ._-]{2,28})[.!?]*$", re.IGNORECASE)
_FAST_CURSOR_OPEN_RE = re.compile(
    r"^(?:(?:ok|okay|now|next|then|please|also|hey|do\s+again|try\s+again|again|repeat|can\s+you)[\s,]+)*(?:open|launch|start)\s+.{2,110}$",
    re.IGNORECASE,
)
_FAST_CURSOR_GUI_RE = re.compile(
    r"^(?:(?:ok|okay|now|next|then|please|also|hey|do\s+again|try\s+again|again|repeat)[\s,]+)*"
    r"(?:in\s+(?:that|it|this|paint|chrome|edge|browser|apple\s+music|spotify|youtube|whatsapp|there)[\s,]+)?"
    r"(?:please\s+|now\s+|try\s+to\s+|go\s+ahead\s+and\s+)*"
    r"(?:draw|paint|sketch|colou?r|fill|click(?:\s+on)?|double[- ]?click|right[- ]?click|drag|"
    r"play|pause|resume|skip|next|previous|chang+e|switch|search|find|select|scroll|type)\s+.+",
    re.IGNORECASE,
)


_FAST_TERMINAL_RE = re.compile(
    r"^(?:(?:run|exec(?:ute)?)\s+(?:in\s+)?(?:cmd|terminal|powershell|shell)\s*[:\-]?\s*|(?:cmd|terminal|powershell|shell|exec)\s*:\s*)(.+)$",
    re.IGNORECASE,
)
_BARE_RETRY_RE = re.compile(
    r"^(?:hey\s+|ok(?:ay)?\s+|please\s+|pls\s+|bro\s+|da\s+)*"
    r"(?:try\s+again|retry(?:\s+it|\s+that|\s+now)?|do\s+(?:it\s+|that\s+)?again|again|one\s+more\s+time|"
    r"same\s+thing|repeat(?:\s+it|\s+that)?|fix\s+it|still\s+not\s+(?:done|working)|not\s+(?:done|working)|"
    r"continue|finish\s+it|do\s+properly)(?:\s+(?:bro|da|pls|please))*[.!?]*$",
    re.IGNORECASE,
)


_NON_GOAL_FOLLOWUP_RE = re.compile(
    r"^(?:hey\s+|ok(?:ay)?\s+|please\s+|pls\s+|bro\s+|da\s+)*"
    r"(?:yes|yeah|yep|yup|no|nope|nah|ok|okay|sure|cancel|stop|abort|approve|proceed|go\s+ahead|do\s+it|"
    r"opt(?:ion)?\s*#?\d+|#?\d+|(?:the\s+)?(?:first|second|third|fourth|last|that|this)(?:\s+one)?)"
    r"(?:\s+(?:bro|da|pls|please))*[.!?]*$",
    re.IGNORECASE,
)


def _resolve_retry_goal(cleaned: str, recent_messages: list[dict[str, Any]]) -> str | None:
    """Resolve bare follow-up retries ('try again', 'retry', 'fix it') to the last real user task.

    Skips confirmations ('yes') and bare option selections ('option2'), preserving any
    selected option as a suffix so the planner/cursor agent keeps full context.
    """
    if not _BARE_RETRY_RE.match((cleaned or "").strip()):
        return None
    picked_option = ""
    for msg in reversed(recent_messages):
        if str(msg.get("role") or "") != "user":
            continue
        prev = str(msg.get("content") or "").strip()
        if not prev or prev.lower() == cleaned.strip().lower():
            continue
        if _BARE_RETRY_RE.match(prev):
            continue
        if _NON_GOAL_FOLLOWUP_RE.match(prev):
            if not picked_option and re.search(r"(?:opt(?:ion)?\s*#?\d+|\b(?:first|second|third|last)\b)", prev, re.I):
                picked_option = prev
            continue
        return f"{prev} (user selected: {picked_option})" if picked_option else prev
    return None


def _looks_like_hallucinated_action(cleaned: str, reply_text: str) -> tuple[bool, bool]:
    """Detect replies that claim a file, terminal, or GUI/media action succeeded without running any tool."""
    wants_file_action = bool(
        re.search(
            r"\b(create|build|make|generate|save|CREATE_GAME_OR_APP|CREATE_WEBSITE|PROJECT_CREATE|WRITE_FILE)\b",
            cleaned,
            re.IGNORECASE,
        )
        and re.search(
            r"\b(ready|saved|created|built|wrapped|downloads|index\.html|\.html)\b",
            reply_text,
            re.IGNORECASE,
        )
    )
    has_gui_verb = bool(
        re.search(
            r"\b(draw|paint|sketch|colou?r|click|type|open|scroll|drag|move|select|press|close|resize|"
            r"play|pause|chang+e|switch|search|find|send|message)\b",
            cleaned,
            re.IGNORECASE,
        )
    )
    has_gui_claim = bool(
        re.search(
            r"\b(drew|drawn|painted|clicked|opened|completed|ran through|all \d+ steps|visible on|verified|"
            r"canvas|house|should be there|played|playing|now playing|searched|search box|results|"
            r"player controls|song|playlist)\b",
            reply_text,
            re.IGNORECASE,
        )
    )
    # Also catch blatantly fabricated execution narration even when the user prompt had no action verb (e.g. "try again").
    strong_unprompted_claim = bool(
        re.search(
            r"(?:the agent (?:opened|drew|clicked|typed|tried|ran|searched)|"
            r"node kept timing out|all \d+ steps (?:went|ran) through|"
            r"search box-la type panni|player controls-la paatha|"
            r"color palette click didn't register|"
            r"tried to add a sun|screen changed each time)",
            reply_text,
            re.IGNORECASE,
        )
    )
    wants_gui_action = (has_gui_verb and has_gui_claim) or strong_unprompted_claim
    return wants_file_action, wants_gui_action


def _match_fast_path_plan(text: str) -> dict[str, Any] | None:
    """Match unambiguous single-step commands in <1ms without waiting for an LLM planner round-trip."""
    q = text.strip()
    if not q or len(q) > 120:
        return None
    m_yt = _FAST_YT_PLAY_RE.match(q)
    if m_yt:
        return {
            "goal": f"Play {m_yt.group(1).strip()} on YouTube",
            "steps": [{"tool": "YOUTUBE_PLAY", "args": {"query": m_yt.group(1).strip()}, "reason": "Fast-path YouTube play"}],
        }
    m_tile = _FAST_TILE_RE.match(q)
    if m_tile:
        return {
            "goal": f"Tile {m_tile.group(1).strip()} left and {m_tile.group(2).strip()} right",
            "steps": [{"tool": "WORKSPACE_TILE", "args": {"left_app": m_tile.group(1).strip(), "right_app": m_tile.group(2).strip()}, "reason": "Fast-path split screen"}],
        }
    if _FAST_SCREENSHOT_RE.match(q):
        return {
            "goal": "Capture desktop screenshot",
            "steps": [{"tool": "SCREENSHOT", "args": {}, "reason": "Fast-path screenshot"}],
        }
    if _FAST_VISION_RE.match(q):
        return {
            "goal": "Scan and explain what is on screen",
            "steps": [{"tool": "VISION_ANALYSIS", "args": {"question": q}, "reason": "Fast-path screen scan"}],
        }
    if _FAST_SYSINFO_RE.match(q):
        return {
            "goal": "Check system status",
            "steps": [{"tool": "SYSTEM_INFO", "args": {}, "reason": "Fast-path system info"}],
        }
    m_media = _FAST_MEDIA_RE.match(q)
    if m_media:
        verb = m_media.group(1).lower()
        action = {"resume": "play", "prev": "previous", "skip": "next"}.get(verb, verb)
        return {
            "goal": f"Media {action}",
            "steps": [{"tool": "MEDIA_CONTROL", "args": {"action": action}, "reason": "Fast-path media control"}],
        }
    m_vol = re.match(r"^(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})%?$", q, re.I)
    if m_vol:
        return {"goal": f"Set volume to {m_vol.group(1)}%", "steps": [{"tool": "SYSTEM_MEDIA_CTRL", "args": {"action": "volume", "value": int(m_vol.group(1))}, "reason": "Fast-path volume"}]}
    if re.match(r"^(mute|unmute)(?:\s+audio|\s+sound)?$", q, re.I):
        act = q.split()[0].lower()
        return {"goal": f"{act.title()} audio", "steps": [{"tool": "SYSTEM_MEDIA_CTRL", "args": {"action": act}, "reason": "Fast-path mute"}]}
    m_focus = re.match(r"^(?:turn\s+)?(on|off)\s+focus\s+mode(?:\s+for\s+(\d+)\s*min(?:ute)?s?)?$|^focus\s+mode\s+(on|off)$", q, re.I)
    if m_focus:
        act = (m_focus.group(1) or m_focus.group(3) or "on").lower()
        mins = int(m_focus.group(2) or 45)
        return {"goal": f"Focus mode {act}", "steps": [{"tool": "FOCUS_MODE", "args": {"action": act, "minutes": mins}, "reason": "Fast-path focus mode"}]}
    m_ws = re.match(r"^(?:activate|start|open)\s+(coding|study|meeting)\s+(?:workspace|mode)(?:\s+profile)?$", q, re.I)
    if m_ws:
        prof = m_ws.group(1).lower()
        return {"goal": f"Activate {prof} workspace", "steps": [{"tool": "WORKSPACE_PROFILE", "args": {"profile": prof}, "reason": "Fast-path workspace"}]}
    m_pomo = re.match(r"^(start|stop|pause)\s+pomodoro(?:\s+for\s+(\d+)\s*min(?:ute)?s?)?$", q, re.I)
    if m_pomo:
        return {"goal": f"Pomodoro {m_pomo.group(1).lower()}", "steps": [{"tool": "POMODORO_TIMER", "args": {"action": m_pomo.group(1).lower(), "focus_minutes": int(m_pomo.group(2) or 25)}, "reason": "Fast-path pomodoro"}]}
    m_wth = re.match(r"^(?:what(?:'s| is)\s+the\s+)?weather(?:\s+(?:in|at)\s+(.+))?$", q, re.I)
    if m_wth:
        return {"goal": "Check weather", "steps": [{"tool": "GET_WEATHER", "args": {"location": (m_wth.group(1) or "").strip()}, "reason": "Fast-path weather"}]}
    m_calc = re.match(r"^(?:calc(?:ulate)?|eval)\s+([0-9+\-*/().%\s]+)$", q, re.I)
    if m_calc:
        return {"goal": f"Calculate {m_calc.group(1).strip()}", "steps": [{"tool": "CALC_CONVERT", "args": {"expression": m_calc.group(1).strip()}, "reason": "Fast-path calculator"}]}
    m_term = _FAST_TERMINAL_RE.match(q)
    if m_term:
        cmd_txt = m_term.group(1).strip()
        if cmd_txt:
            return {
                "goal": f"Run terminal command: {cmd_txt[:80]}",
                "steps": [{"tool": "RUN_TERMINAL", "args": {"command": cmd_txt}, "reason": "Fast-path terminal command"}],
            }

    # Role 1: Deterministic API / Terminal-first Host Router (<1ms, zero vision tokens).
    # Intercepts unambiguous window switches, direct URLs, safe read-only terminal queries,
    # and pure app opens BEFORE delegating compound GUI interactions to SKYDIVE_CURSOR_TASK.
    m_sw = re.match(
        r"^(?:switch\s+(?:window\s+)?to|focus(?:\s+on)?|bring\s+.+?\s+to\s+(?:the\s+)?front)(.*)$",
        q,
        re.IGNORECASE,
    )
    if m_sw:
        m_bring = re.match(r"^bring\s+(.+?)\s+to\s+(?:the\s+)?front[.!?]*$", q, re.IGNORECASE)
        target_win = (m_bring.group(1) if m_bring else m_sw.group(1)).strip(" .!?\"'")
        if target_win and len(target_win) <= 60:
            return {
                "goal": f"Switch to {target_win}",
                "steps": [{"tool": "SWITCH_WINDOW", "args": {"title_query": target_win}, "reason": "Host router window switch"}],
            }

    m_url = re.match(
        r"^(?:open|go\s+to|visit|navigate\s+to|browse)\s+"
        r"(https?://\S+|(?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|ai|edu|gov|in|app|tech)(?:/\S*)?)"
        r"(?:\s+in\s+(?:chrome|edge|browser))?[.!?]*$",
        q,
        re.IGNORECASE,
    )
    if m_url:
        raw_url = m_url.group(1).strip().rstrip(".,;!?")
        full_url = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"
        return {
            "goal": f"Open {full_url}",
            "steps": [{"tool": "OPEN_URL", "args": {"url": full_url}, "reason": "Host router direct URL open"}],
        }

    _ro_terminal_map: list[tuple[str, str, str]] = [
        (r"^(?:check|show|get)\s+winget(?:\s+version)?[.!?]*$", "winget --version", "Check winget availability"),
        (r"^(?:list|show)\s+(?:running\s+)?process(?:es)?[.!?]*$", "get-process | select-object -first 20 name,id", "List running processes"),
        (r"^(?:check|show|get)\s+(?:my\s+)?ip(?:\s+address)?[.!?]*$", "ipconfig", "Check IP address"),
        (r"^(?:check|show|get)\s+(?:free\s+)?disk\s+space[.!?]*$", "get-volume", "Check disk space"),
        (r"^(?:check|show|get)\s+python\s+version[.!?]*$", "python --version", "Check Python version"),
    ]
    for pat, ro_cmd, ro_goal in _ro_terminal_map:
        if re.match(pat, q, re.IGNORECASE):
            return {
                "goal": ro_goal,
                "steps": [{"tool": "RUN_TERMINAL", "args": {"command": ro_cmd}, "reason": "Host router read-only terminal"}],
            }

    # Pure app launch (no follow-up action verb) routes natively via OPEN_APP for zero taskbar misclicks.
    m_open = _FAST_OPEN_APP_RE.match(q)
    if m_open:
        app_q = m_open.group(1).strip()
        app_low = app_q.lower()
        words = app_low.split()
        is_compound = (
            len(words) > 3
            or any(
                tok in words
                for tok in (
                    "and", "then", "in", "on", "to", "for", "with", "from",
                    "draw", "paint", "search", "send", "write", "type", "click",
                    "play", "find", "create", "make", "tell", "message", "call",
                )
            )
        )
        # Allow literal app names like "paint" / "ms paint" when not paired with action verbs.
        if words in (["paint"], ["ms", "paint"], ["mspaint"]):
            is_compound = False
        if (
            not is_compound
            and app_low not in {"url", "link", "it", "that", "this", "the link", "the second result", "the first result"}
            and not app_low.startswith("http")
        ):
            return {
                "goal": f"Open {app_q}",
                "steps": [{"tool": "OPEN_APP", "args": {"app_name": app_q}, "reason": "Host router native app launch"}],
            }

    cursor_first = os.environ.get("PARADOX_CURSOR_FIRST", "").strip() == "1"
    if cursor_first and (_FAST_CURSOR_OPEN_RE.match(q) or _FAST_CURSOR_GUI_RE.match(q)):
        return {
            "goal": q,
            "steps": [{"tool": "SKYDIVE_CURSOR_TASK", "args": {"goal": q, "max_steps": 16}, "reason": "Cursor-first Skydive execution"}],
        }
    return None


class ConversationManager:
    """Coordinates personality, short-term/long-term memory, and AI routing."""

    def __init__(
        self,
        *,
        store: MemoryStore,
        router: ModelRouter,
        settings: ParadoxSettings,
        planner: TaskPlanner | None = None,
        web_state: Any = None,
    ) -> None:
        self.store = store
        self.router = router
        self.settings = settings
        self.planner = planner
        self.web_state = web_state
        self.short_term = ShortTermContext()
        self._compaction_cache: dict[tuple[int, int], str] = {}
        self._folder = ContextFolder(keep_recent_turns=8, max_total_chars=5500)

    def _compact_history(self, recent: list[dict[str, Any]], *, keep_tail: int = 8, max_chars: int = 5500) -> tuple[list[ChatMessage], str]:
        """Automatically fold older turns via Skydive-Neo-style distant observation folding."""
        self._folder.keep_recent_turns = keep_tail
        self._folder.max_total_chars = max_chars
        folded = self._folder.fold(recent)
        return folded.messages, folded.folded_summary

    def _maybe_capture_memory(self, user_text: str) -> tuple[bool, str | None]:
        """Capture explicit 'remember ...' statements into long-term memory."""
        stripped = user_text.strip()
        m1 = _REMEMBER_PATTERNS[0].match(stripped)
        if m1:
            key, val = m1.group(1).strip(), m1.group(2).strip().rstrip(".")
            try:
                self.store.upsert_memory("user_info", key, val)
                return True, f"Saved memory: {key} = {val}"
            except SensitiveDataError as exc:
                return False, str(exc)

        m2 = _REMEMBER_PATTERNS[1].match(stripped)
        if m2:
            val = m2.group(1).strip().rstrip(".")
            key = f"note_{hashlib.sha256(val.encode('utf-8')).hexdigest()[:10]}"
            try:
                self.store.upsert_memory("notes", key, val)
                return True, f"Saved note: {val}"
            except SensitiveDataError as exc:
                return False, str(exc)

        return False, None

    def _maybe_track_open_loops(self, user_text: str) -> None:
        """Track unresolved projects/exams/bugs/events as open loops and close resolved ones."""
        txt = (user_text or "").strip()
        if not txt or len(txt) < 6 or not hasattr(self.store, "add_open_loop"):
            return
        low = txt.lower()
        close_cues = ("it worked", "fixed it", "solved", "completed", "finished", "went well", "all done", "mudinjidhu", "ok aachu")
        if any(c in low for c in close_cues) and hasattr(self.store, "list_open_loops"):
            for lp in self.store.list_open_loops(status="open", limit=3):
                self.store.close_open_loop(loop_id=lp["id"])
            if hasattr(self.store, "add_episode"):
                self.store.add_episode(f"Logith resolved/completed: {txt[:180]}", importance=4, kind="milestone")
            return

        open_cues = ("exam", "interview", "deadline", "tomorrow", "stuck on", "not working", "error", "bug", "project", "college", "portal", "working on")
        if any(c in low for c in open_cues):
            imp = 4 if any(k in low for k in ("exam", "interview", "deadline", "stuck", "error", "urgent")) else 3
            self.store.add_open_loop(topic=txt[:120], context=txt[:300], importance=imp)
            if hasattr(self.store, "add_episode"):
                self.store.add_episode(f"Logith mentioned: {txt[:180]}", importance=imp, kind="open_loop")

    def _build_prompts(self, *, lang: str, mood: str, detail: bool, system_summary: str, user_text: str = "") -> tuple[str, str]:
        if user_text.strip() and hasattr(self.store, "search_memories"):
            rel = self.store.search_memories(user_text, limit=12)
            seen_ids = {m["id"] for m in rel}
            recent_mems = [m for m in self.store.list_memories()[:12] if m["id"] not in seen_ids][:8]
            raw_mems = rel + recent_mems
        else:
            raw_mems = self.store.list_memories()[:20]
        memories = [(m["category"], m["key"], m["value"]) for m in raw_mems]
        freq_apps = [a["app_name"] for a in self.store.get_frequent_apps(limit=8)]
        cursor_first = os.environ.get("PARADOX_CURSOR_FIRST", "").strip() == "1"
        tools_catalog = (
            self.planner.registry.prompt_catalog(query=user_text, max_tools=12 if cursor_first else 24)
            if self.planner
            else ""
        )
        recent_search = self.web_state.last_results if self.web_state else ()
        recent_events: list[str] = []
        if hasattr(self.store, "list_audit_entries"):
            try:
                for ent in self.store.list_audit_entries(limit=5):
                    tool_n = str(ent.get("tool") or "").strip()
                    st = str(ent.get("status") or "").strip()
                    summ = str(ent.get("summary") or "").strip()[:120]
                    if tool_n:
                        recent_events.append(f"[PAST TURN — HISTORICAL ONLY] [{st}] {tool_n}: {summ}")
            except Exception:
                pass
        if hasattr(self.store, "list_open_loops"):
            try:
                loops = self.store.list_open_loops(status="open", limit=3)
                for lp in loops:
                    recent_events.append(f"Open loop (follow up naturally if relevant): {lp.get('topic', '')}")
            except Exception:
                pass
        if hasattr(self.store, "list_episodes"):
            try:
                eps = self.store.list_episodes(limit=3)
                for ep in eps:
                    recent_events.append(f"Recent episode: {ep.get('summary', '')}")
            except Exception:
                pass
        if hasattr(self.store, "list_reminders"):
            try:
                pending_rem = self.store.list_reminders(status="pending")
                if pending_rem:
                    recent_events.append(f"Pending reminders: {len(pending_rem)} ({pending_rem[0].get('title', '')})")
            except Exception:
                pass
        base_prompt = build_system_prompt(
            language_style=lang,
            mood=mood,
            verbosity=self.settings.response_verbosity,
            personality=getattr(self.settings, "personality", "friend"),
            memories=memories,
            system_summary=system_summary,
            wants_detail=detail,
            tools_catalog=tools_catalog,
            frequent_apps=freq_apps,
            recent_search_results=recent_search,
            recent_events=recent_events,
        )
        from paradox.knowledge import select_knowledge_playbooks
        from paradox.skills import list_skills_summary, match_relevant_skills

        skills_block = "" if cursor_first else list_skills_summary()
        matched_skills = match_relevant_skills(user_text, limit=1 if cursor_first else 2) if self.planner else ""
        knowledge_block = f"\n\n{select_knowledge_playbooks(user_text)}" if (self.planner and not cursor_first) else ""
        if skills_block and self.planner:
            knowledge_block += f"\n\n{skills_block}"
        if matched_skills and self.planner:
            knowledge_block += f"\n\n{matched_skills}"
        full_prompt = base_prompt + knowledge_block + (planner_instructions() if self.planner else "")
        return base_prompt, full_prompt

    async def resolve_pending_task(
        self,
        *,
        approved: bool,
        system_summary: str = "",
        on_event: EventCallback | None = None,
    ) -> dict[str, Any]:
        """Resolve a confirmation-gated task triggered from UI buttons."""
        if not self.planner or not self.planner.pending_task:
            return {"ok": False, "detail": "No pending task awaiting confirmation."}

        lang = self.planner.pending_task.language or self.short_term.active_language
        base_prompt, _ = self._build_prompts(
            lang=lang,
            mood="calm",
            detail=False,
            system_summary=system_summary,
        )
        task, reply_text = await self.planner.resolve_confirmation(
            approved=approved,
            system_prompt=base_prompt,
            on_event=on_event,
        )
        assistant_entry = self.store.add_message(
            role="assistant",
            content=reply_text,
            language=lang,
            metadata={"provider": self.settings.primary_provider, "model": self.settings.primary_model, "task_id": task.task_id if task else None},
        )
        return {
            "ok": True,
            "assistant_message": assistant_entry,
            "language": lang,
            "task": task.to_dict() if task else None,
        }

    async def process_turn(
        self,
        user_text: str,
        *,
        source: str = "text",
        system_summary: str = "",
        on_event: EventCallback | None = None,
    ) -> dict[str, Any]:
        """Process one user turn, persist messages, and return PARADOX's response payload."""
        cleaned = user_text.strip()
        if not cleaned:
            raise ValueError("Input message cannot be empty.")

        lang = detect_language_style(cleaned)
        mood = detect_mood(cleaned)
        detail = wants_detailed_answer(cleaned)
        self.short_term.active_language = lang
        self.short_term.last_mood = mood

        mem_saved, mem_notice = self._maybe_capture_memory(cleaned)
        self._maybe_track_open_loops(cleaned)

        user_entry = self.store.add_message(
            role="user",
            content=cleaned,
            language=lang,
            metadata={"source": source, "mood": mood},
        )

        base_prompt, system_prompt = self._build_prompts(
            lang=lang,
            mood=mood,
            detail=detail,
            system_summary=system_summary,
            user_text=cleaned,
        )

        # If a consequential action is paused awaiting confirmation, handle yes/no directly.
        if self.planner and self.planner.pending_task is not None:
            decision = parse_confirmation_intent(cleaned)
            if decision is not None:
                task, reply_text = await self.planner.resolve_confirmation(
                    approved=decision,
                    system_prompt=base_prompt,
                    on_event=on_event,
                )
                assistant_entry = self.store.add_message(
                    role="assistant",
                    content=reply_text,
                    language=lang,
                    metadata={"source": source, "task_id": task.task_id if task else None},
                )
                return {
                    "user_message": user_entry,
                    "assistant_message": assistant_entry,
                    "language": lang,
                    "mood": mood,
                    "provider": self.settings.primary_provider,
                    "model": self.settings.primary_model,
                    "latency_ms": 0,
                    "used_fallback": False,
                    "memory_saved": mem_saved,
                    "memory_notice": mem_notice,
                    "task": task.to_dict() if task else None,
                }

        # Build context window from recent conversation history with automatic compaction.
        raw_limit = max(int(self.settings.max_context_turns), 30)
        recent = self.store.get_recent_messages(limit=raw_limit)
        chat_messages, compacted_summary = self._compact_history(recent)
        if compacted_summary:
            system_prompt += f"\n\nEARLIER SESSION SUMMARY (AUTO-COMPACTED):\n{compacted_summary}"

        fast_plan = _match_fast_path_plan(cleaned) if self.planner is not None else None
        if self.planner is not None and fast_plan is None and _BARE_RETRY_RE.match(cleaned):
            retry_goal = _resolve_retry_goal(cleaned, recent)
            if retry_goal:
                resolved = _match_fast_path_plan(retry_goal)
                if resolved is not None:
                    fast_plan = {"goal": f"{resolved['goal']} (retry)", "steps": resolved["steps"]}
                elif os.environ.get("PARADOX_CURSOR_FIRST", "").strip() == "1":
                    fast_plan = {
                        "goal": f"{retry_goal} (retry cleanly and verify result)",
                        "steps": [{"tool": "SKYDIVE_CURSOR_TASK", "args": {"goal": retry_goal, "max_steps": 16}, "reason": "Resolved bare retry"}],
                    }
        if self.planner is not None and fast_plan is not None:
            task, final_text = await self.planner.run_plan(
                goal=fast_plan["goal"],
                raw_steps=fast_plan["steps"],
                language=lang,
                source=source,
                system_prompt=base_prompt,
                on_event=on_event,
            )
            assistant_entry = self.store.add_message(
                role="assistant",
                content=final_text,
                language=lang,
                metadata={"source": source, "fast_path": True, "task_id": task.task_id},
            )
            return {
                "user_message": user_entry,
                "assistant_message": assistant_entry,
                "language": lang,
                "mood": mood,
                "provider": self.settings.primary_provider,
                "model": self.settings.primary_model,
                "latency_ms": 0,
                "used_fallback": False,
                "memory_saved": mem_saved,
                "memory_notice": mem_notice,
                "task": task.to_dict(),
            }

        if mem_notice and not mem_saved:
            system_prompt += f"\n\nSECURITY NOTICE FOR THIS TURN: {mem_notice}"
        elif mem_saved and mem_notice:
            system_prompt += f"\n\nMEMORY ACTION COMPLETED: {mem_notice}. Confirm naturally."

        response = await self.router.generate(
            system_prompt=system_prompt,
            messages=chat_messages,
        )

        final_text = response.text
        task_dict: dict[str, Any] | None = None
        if self.planner is not None:
            plan = parse_plan_from_response(response.text)
            wants_file_action, wants_gui_action = _looks_like_hallucinated_action(cleaned, response.text)
            if plan is None and (wants_file_action or wants_gui_action):
                nudge = ChatMessage(
                    role="user",
                    content=(
                        "SYSTEM CHECK: You did NOT output a ```paradox-plan``` or <tool_call> block, so ZERO tools ran "
                        "and NOTHING happened on the laptop. Do NOT pretend it succeeded or reuse past turns. "
                        "Output ONLY the ```paradox-plan``` JSON now to actually execute the task."
                    ),
                )
                retry_resp = await self.router.generate(
                    system_prompt=system_prompt,
                    messages=[*chat_messages, ChatMessage(role="assistant", content=response.text), nudge],
                )
                retry_plan = parse_plan_from_response(retry_resp.text)
                if retry_plan is not None:
                    plan = retry_plan
                    response = retry_resp
                    final_text = retry_resp.text
                elif wants_gui_action and os.environ.get("PARADOX_CURSOR_FIRST", "").strip() == "1":
                    plan = {
                        "goal": cleaned,
                        "steps": [{"tool": "SKYDIVE_CURSOR_TASK", "args": {"goal": cleaned, "max_steps": 16}, "reason": "Anti-hallucination cursor execution"}],
                    }
            if plan is not None:
                task, final_text = await self.planner.run_plan(
                    goal=plan["goal"],
                    raw_steps=plan["steps"],
                    language=lang,
                    source=source,
                    system_prompt=base_prompt,
                    on_event=on_event,
                )
                task_dict = task.to_dict()

        assistant_meta = {
            "provider": response.provider,
            "model": response.model,
            "latency_ms": response.latency_ms,
            "used_fallback": response.used_fallback,
            "source": source,
            "memory_saved": mem_saved,
            "task_id": task_dict["task_id"] if task_dict else None,
        }
        assistant_entry = self.store.add_message(
            role="assistant",
            content=final_text,
            language=lang,
            metadata=assistant_meta,
        )

        return {
            "user_message": user_entry,
            "assistant_message": assistant_entry,
            "language": lang,
            "mood": mood,
            "provider": response.provider,
            "model": response.model,
            "latency_ms": response.latency_ms,
            "used_fallback": response.used_fallback,
            "memory_saved": mem_saved,
            "memory_notice": mem_notice,
            "task": task_dict,
        }

    async def process_turn_stream(
        self,
        user_text: str,
        *,
        source: str = "text",
        system_summary: str = "",
        on_event: EventCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream conversation deltas and sentence events, handling plans cleanly."""
        cleaned = user_text.strip()
        if not cleaned:
            raise ValueError("Input message cannot be empty.")

        lang = detect_language_style(cleaned)
        mood = detect_mood(cleaned)
        detail = wants_detailed_answer(cleaned)
        self.short_term.active_language = lang
        self.short_term.last_mood = mood

        mem_saved, mem_notice = self._maybe_capture_memory(cleaned)
        self._maybe_track_open_loops(cleaned)
        user_entry = self.store.add_message(
            role="user",
            content=cleaned,
            language=lang,
            metadata={"source": source, "mood": mood},
        )
        yield {"type": "user_message", "user_message": user_entry, "language": lang}

        # Confirmation resolution shortcut
        if self.planner and self.planner.pending_task is not None:
            decision = parse_confirmation_intent(cleaned)
            if decision is not None:
                task, reply_text = await self.planner.resolve_confirmation(
                    approved=decision, system_prompt="You are PARADOX.", on_event=on_event
                )
                assistant_entry = self.store.add_message(
                    role="assistant",
                    content=reply_text,
                    language=lang,
                    metadata={"source": source, "task_id": task.task_id if task else None},
                )
                yield {"type": "sentence", "sentence": reply_text, "language": lang}
                yield {
                    "type": "done",
                    "user_message": user_entry,
                    "assistant_message": assistant_entry,
                    "language": lang,
                    "provider": self.settings.primary_provider,
                    "model": self.settings.primary_model,
                    "latency_ms": 0,
                    "used_fallback": False,
                    "task": task.to_dict() if task else None,
                }
                return

        # <1ms deterministic fast-path BEFORE prompt/history DB work (including bare 'try again' resolution)
        fast_plan = _match_fast_path_plan(cleaned) if self.planner is not None else None
        if self.planner is not None and fast_plan is None and _BARE_RETRY_RE.match(cleaned):
            retry_goal = _resolve_retry_goal(cleaned, self.store.get_recent_messages(limit=12))
            if retry_goal:
                resolved = _match_fast_path_plan(retry_goal)
                if resolved is not None:
                    fast_plan = {"goal": f"{resolved['goal']} (retry)", "steps": resolved["steps"]}
                elif os.environ.get("PARADOX_CURSOR_FIRST", "").strip() == "1":
                    fast_plan = {
                        "goal": f"{retry_goal} (retry cleanly and verify result)",
                        "steps": [{"tool": "SKYDIVE_CURSOR_TASK", "args": {"goal": retry_goal, "max_steps": 16}, "reason": "Resolved bare retry"}],
                    }
        if self.planner is not None and fast_plan is not None:
            t_fast = time.perf_counter()
            task, final_text = await self.planner.run_plan(
                goal=fast_plan["goal"],
                raw_steps=fast_plan["steps"],
                language=lang,
                source=source,
                system_prompt="You are PARADOX.",
                on_event=on_event,
                skip_llm_summary=True,
            )
            fast_ms = int((time.perf_counter() - t_fast) * 1000)
            assistant_entry = self.store.add_message(
                role="assistant",
                content=final_text,
                language=lang,
                metadata={"source": source, "fast_path": True, "latency_ms": fast_ms, "task_id": task.task_id},
            )
            yield {"type": "sentence", "sentence": final_text, "language": lang}
            yield {
                "type": "done",
                "user_message": user_entry,
                "assistant_message": assistant_entry,
                "language": lang,
                "provider": self.settings.primary_provider,
                "model": self.settings.primary_model,
                "latency_ms": fast_ms,
                "used_fallback": False,
                "task": task.to_dict(),
            }
            return

        base_prompt, system_prompt = self._build_prompts(
            lang=lang, mood=mood, detail=detail, system_summary=system_summary, user_text=cleaned
        )
        raw_limit = max(int(self.settings.max_context_turns), 30)
        recent = self.store.get_recent_messages(limit=raw_limit)
        chat_messages, compacted_summary = self._compact_history(recent)
        if compacted_summary:
            system_prompt += f"\n\nEARLIER SESSION SUMMARY (AUTO-COMPACTED):\n{compacted_summary}"
        if mem_notice and not mem_saved:
            system_prompt += f"\n\nSECURITY NOTICE FOR THIS TURN: {mem_notice}"
        elif mem_saved and mem_notice:
            system_prompt += f"\n\nMEMORY ACTION COMPLETED: {mem_notice}. Confirm naturally."

        t0 = time.perf_counter()
        full_chunks: list[str] = []
        sent_buf = ""
        is_plan_mode: bool | None = None
        plan_fence_started = False
        first_clause_emitted = False
        provider_used = self.settings.primary_provider
        model_used = self.settings.primary_model
        used_fallback = False

        from paradox.knowledge import needs_reasoning_model

        use_smart = needs_reasoning_model(cleaned)
        try:
            stream_it = self.router.stream_generate(system_prompt=system_prompt, messages=chat_messages, reasoning_mode=use_smart)
        except TypeError:
            stream_it = self.router.stream_generate(system_prompt=system_prompt, messages=chat_messages)

        async for pkt in stream_it:
            delta = pkt["delta"]
            provider_used = pkt["provider"]
            model_used = pkt["model"]
            used_fallback = pkt["used_fallback"]
            full_chunks.append(delta)
            joined_so_far = "".join(full_chunks).lstrip()

            if is_plan_mode is None:
                if not joined_so_far:
                    continue
                if joined_so_far[0] == "«":
                    is_plan_mode = True
                    plan_fence_started = True
                    continue
                if joined_so_far[0] in ("`", "{", "<"):
                    if len(joined_so_far) >= 14 or "\n" in joined_so_far:
                        is_plan_mode = joined_so_far.startswith(
                            ("```paradox-plan", "```json", '{"mode"', '{"tool"', '{"steps"', "<tool_call>")
                        )
                        if is_plan_mode:
                            plan_fence_started = True
                        else:
                            sent_buf = joined_so_far
                            yield {"type": "delta", "delta": joined_so_far}
                    continue
                is_plan_mode = False
                sent_buf = joined_so_far
                yield {"type": "delta", "delta": joined_so_far}
                continue

            if not plan_fence_started:
                combined = sent_buf + delta
                fence_idx = combined.find("```paradox-plan")
                json_idx = combined.find('{"mode"')
                tc_idx = combined.find("<tool_call>")
                tool_idx = combined.find('{"tool"')
                ril_idx = combined.find("«")
                cut_idx = min([i for i in (fence_idx, json_idx, tc_idx, tool_idx, ril_idx) if i >= 0], default=-1)
                if cut_idx >= 0:
                    plan_fence_started = True
                    is_plan_mode = True
                    prefix = combined[:cut_idx]
                    emitted_prefix = prefix[len(sent_buf):] if len(prefix) > len(sent_buf) else ""
                    if emitted_prefix:
                        yield {"type": "delta", "delta": emitted_prefix}
                    sent_buf = ""
                    continue

                yield {"type": "delta", "delta": delta}
                sent_buf += delta
                # Split first spoken chunk early (clause/punctuation or 32+ chars at word boundary)
                while True:
                    if not first_clause_emitted:
                        m = re.search(r"([.!?,;:\n—])", sent_buf)
                        if m and m.end() >= 14:
                            cut = m.end()
                        elif len(sent_buf) >= 34:
                            sp = sent_buf.rfind(" ", 18)
                            cut = sp + 1 if sp >= 18 else -1
                        else:
                            cut = -1
                        if cut <= 0:
                            break
                        sentence = sent_buf[:cut].strip()
                        sent_buf = sent_buf[cut:]
                    else:
                        m = re.search(r"([.!?]\s+|\n+)", sent_buf)
                        if not m or m.end() < 22:
                            break
                        sentence = sent_buf[:m.end()].strip()
                        sent_buf = sent_buf[m.end():]
                    if sentence:
                        first_clause_emitted = True
                        yield {"type": "sentence", "sentence": sentence, "language": lang}

        full_text = "".join(full_chunks).strip()
        latency_ms = int((time.perf_counter() - t0) * 1000)

        # Handle short replies that never crossed the 14-char threshold
        if is_plan_mode is None and full_text:
            low_ft = full_text.lower()
            is_plan_mode = (
                full_text.startswith(("```paradox-plan", "```json", '{"mode"', '{"tool"', '{"steps"', "<tool_call>", "«"))
                or "```paradox-plan" in low_ft
                or "<tool_call>" in low_ft
            )
            if not is_plan_mode:
                sent_buf = full_text
                yield {"type": "delta", "delta": full_text}

        task_dict: dict[str, Any] | None = None
        final_text = full_text
        plan = parse_plan_from_response(full_text) if self.planner is not None else None
        if self.planner is not None and plan is None and not is_plan_mode:
            wants_file_action, wants_gui_action = _looks_like_hallucinated_action(cleaned, full_text)
            if wants_gui_action and os.environ.get("PARADOX_CURSOR_FIRST", "").strip() == "1":
                plan = {
                    "goal": cleaned,
                    "steps": [{"tool": "SKYDIVE_CURSOR_TASK", "args": {"goal": cleaned, "max_steps": 16}, "reason": "Anti-hallucination cursor execution"}],
                }
                yield {"type": "delta", "delta": "\n\n(Executing directly on screen now...)\n"}
            elif wants_file_action or wants_gui_action:
                nudge = ChatMessage(
                    role="user",
                    content=(
                        "SYSTEM CHECK: You did NOT output a ```paradox-plan``` or <tool_call> block, so ZERO tools ran "
                        "and NOTHING happened on the laptop. Do NOT pretend it succeeded or reuse past turns. "
                        "Output ONLY the ```paradox-plan``` JSON now to actually execute the task."
                    ),
                )
                try:
                    retry_resp = await self.router.generate(
                        system_prompt=system_prompt,
                        messages=[*chat_messages, ChatMessage(role="assistant", content=full_text), nudge],
                    )
                    retry_plan = parse_plan_from_response(retry_resp.text)
                    if retry_plan is not None:
                        plan = retry_plan
                except Exception:
                    pass
        if self.planner is not None and plan is None and is_plan_mode:
            final_text = "Sorry, that action got cut off before it could run—please ask me again and I'll execute it directly."
            yield {"type": "delta", "delta": final_text}
        elif self.planner is not None and plan is not None:
            sent_buf = ""
            observation_tools = {
                "WEB_SEARCH",
                "GOOGLE_SEARCH",
                "YOUTUBE_SEARCH",
                "YOUTUBE_TRANSCRIPT",
                "YOUTUBE_WATCH",
                "BROWSE_PAGE",
                "READ_WEBPAGE",
                "DEEP_RESEARCH",
                "FIND_FILE",
                "LOAD_SKILL",
                "SUBAGENT_RUN",
                "PARALLEL_WORKFLOW",
                "MCP_LIST_TOOLS",
                "MCP_CALL_TOOL",
                "MCP_READ_RESOURCE",
                "CODE_TEST",
                "CODE_DIAGNOSE",
                "CODE_EXEC",
                "GREP_FILES",
                "REPO_MAP",
                "READ_TEXT_FILE",
                "READ_FILE",
                "WRITE_FILE",
                "EDIT_FILE",
                "PROJECT_CREATE",
                "CREATE_GAME_OR_APP",
                "CREATE_WEBSITE",
                "PLUGIN_INSTALL_FROM_GITHUB",
                "RUN_COMMAND",
                "PHONE_LIST",
                "PHONE_SCREENSHOT",
                "PHONE_NOTIFICATIONS",
                "EMERGENCY_WATCH",
                "AUDIT_DOCUMENT",
                "MEDIA_ANALYZE",
            }
            for _agent_turn in range(8):
                task, final_text = await self.planner.run_plan(
                    goal=plan["goal"],
                    raw_steps=plan["steps"],
                    language=lang,
                    source=source,
                    system_prompt=base_prompt,
                    on_event=on_event,
                )
                task_dict = task.to_dict()
                if task.status == "awaiting_confirmation":
                    break
                ran_discovery = any(s.tool in observation_tools for s in task.steps)
                has_failure = any(s.status != "done" for s in task.steps)
                if (not ran_discovery and not has_failure) or _agent_turn >= 7:
                    break
                # Feed real tool observations back to the AI brain to see if another edit/test/fix step is needed
                obs_summary = json.dumps(
                    [{"tool": s.tool, "ok": s.status == "done", "summary": (s.summary or "")[:300]} for s in task.steps],
                    default=str,
                )[:2000]
                follow_prompt = (
                    f"USER REQUEST: {cleaned}\n\n"
                    f"TURN {_agent_turn + 1}/8 OBSERVED TOOL RESULTS:\n{obs_summary}\n\n"
                    "If tests failed, an edit/fix is needed, a visual audit found issues, or another tool step is required "
                    "(e.g. reading search results, editing code, re-running tests), output ONLY a ```paradox-plan JSON block for the next step. "
                    "If the user's request is already completely verified and satisfied, reply with 'DONE'."
                )
                try:
                    follow_resp = await self.router.generate(
                        system_prompt=system_prompt,
                        messages=[ChatMessage(role="user", content=follow_prompt)],
                        temperature=0.25,
                        reasoning_mode=use_smart,
                    )
                    next_plan = parse_plan_from_response(follow_resp.text)
                    if next_plan is not None:
                        plan = next_plan
                        continue
                except Exception:
                    pass
                break
            yield {"type": "sentence", "sentence": final_text, "language": lang}
        elif is_plan_mode:
            yield {"type": "sentence", "sentence": final_text, "language": lang}
        elif sent_buf.strip():
            yield {"type": "sentence", "sentence": sent_buf.strip(), "language": lang}

        assistant_entry = self.store.add_message(
            role="assistant",
            content=final_text,
            language=lang,
            metadata={
                "provider": provider_used,
                "model": model_used,
                "latency_ms": latency_ms,
                "used_fallback": used_fallback,
                "source": source,
                "memory_saved": mem_saved,
                "task_id": task_dict["task_id"] if task_dict else None,
            },
        )
        yield {
            "type": "done",
            "user_message": user_entry,
            "assistant_message": assistant_entry,
            "language": lang,
            "provider": provider_used,
            "model": model_used,
            "latency_ms": latency_ms,
            "used_fallback": used_fallback,
            "task": task_dict,
        }

    def clear_conversation(self) -> int:
        """Clear persisted conversation history and reset short-term context."""
        self.short_term = ShortTermContext()
        return self.store.clear_history()
