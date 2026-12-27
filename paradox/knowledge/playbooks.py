"""Domain Knowledge Playbooks, Bad-vs-Good Few-Shot Examples, and Self-Check Gates.

Instead of giving PARADOX only a flat list of 100 tools, these playbooks inject
targeted reasoning knowledge (when to use/skip tools, how to read observations,
and how to verify quality) based on the user's current request.
"""

from __future__ import annotations

import re

UNIVERSAL_THINKING_RULES = """REASONING & VERIFICATION DISCIPLINE:
- Pick ONLY the minimal tool(s) needed. Never create a PDF, PPTX, or screenshot unless the user explicitly asks for one.
- Never chain a blind multi-tool plan when Step 2 depends on Step 1's output (e.g., search first, READ the returned items, then act on the best item).
- Self-check before replying: Did I actually retrieve real content/answers, or only a link/title? If a tool failed or lacked captions, adapt to an alternative source (e.g., WEB_SEARCH) or state the gap honestly."""

SEARCH_YOUTUBE_PLAYBOOK = """SEARCH & YOUTUBE KNOWLEDGE PLAYBOOK:
1. When the user says "today", "latest", or "recent", ALWAYS include today's exact date in your search query (never guess an old year).
2. If the user asks to find/summarize info from YouTube (and did NOT ask for a PDF):
   - Step 1 ONLY: Run YOUTUBE_SEARCH (open_browser=false) to get real video IDs, titles, and URLs.
   - Then READ the results and call YOUTUBE_WATCH(url_or_id="<best_video_id>", question="<user question>") — YOUTUBE_WATCH watches and listens to the video directly even when captions are disabled (e.g., Tamil/regional videos), or use YOUTUBE_TRANSCRIPT for quick captions.
   - NEVER pass a youtube.com/results search URL to YOUTUBE_WATCH or YOUTUBE_TRANSCRIPT.
   - Do NOT call BROWSER_INTERACT or YOUTUBE_TO_PDF unless the user explicitly asked to click in a browser or create a PDF.
3. If the user says "watch the video", "tell content", or "tell about that" referring to a previous YouTube video, call YOUTUBE_WATCH(url_or_id="that", question="...") directly (do NOT apologize for missing captions).
4. If the user gives a direct YouTube URL, skip YOUTUBE_SEARCH and call YOUTUBE_WATCH or YOUTUBE_TRANSCRIPT directly.

FEW-SHOT EXAMPLES (BAD vs GOOD):
- BAD: User: "in YouTube find today rasi palan and tell me the results"
  -> Calling YOUTUBE_SEARCH + BROWSER_INTERACT + YOUTUBE_TO_PDF all at once. (Wrong: unrequested PDF, brittle browser click, search URL passed to transcript.)
- GOOD: User: "in YouTube find today rasi palan and tell me the results"
  -> First call ONLY YOUTUBE_SEARCH(query="today rasi palan <CURRENT_DATE>", open_browser=false). After reading results, call YOUTUBE_WATCH(url_or_id="<best_video_id>", question="Summarize today's rasi palan predictions from this video"), then summarize.
- GOOD: User: "watch the video and tell content"
  -> Call YOUTUBE_WATCH(url_or_id="that", question="Watch and summarize the full content of this video") and present the content clearly."""

DOCS_PPTX_PLAYBOOK = """DOCUMENTS & PRESENTATION CRAFT PLAYBOOK:
- Honor the exact requested page/slide count (`pages` or `slides`) and any `custom_instructions`.
- For presentations, use CREATE_PRESENTATION with clear topic + `slides` count so it builds multi-layout slides (KPI cards, comparison tables, split visuals, charts).
- For PDFs/case studies, use CREATE_CASE_STUDY / CREATE_ASSIGNMENT with `pages`; for a YouTube video study PDF, use YOUTUBE_TO_PDF only when a PDF was explicitly requested."""

SCREEN_DESKTOP_PLAYBOOK = """SCREEN & DESKTOP AUTOMATION PLAYBOOK:
- To inspect what is on screen, use VISION_ANALYSIS (silent RAM capture) — avoid SCREENSHOT unless the user explicitly asked to take/save a screenshot.
- Never blindly click coordinates; verify window/element state via APP_WINDOWS / APP_INSPECT_UI / VISION_ANALYSIS first."""

DEV_TROUBLESHOOT_PLAYBOOK = """CODE & ENGINEERING WORKFLOW PLAYBOOK:
- Follow the senior engineering loop: Inspect (`REPO_MAP` / `GREP_FILES` / `READ_TEXT_FILE`) -> Plan -> Scaffold or Edit (`PROJECT_CREATE` / `EDIT_FILE`) -> Verify (`CODE_TEST` / `CODE_EXEC`) -> Fix any failure before claiming done.
- Prefer targeted patches (`EDIT_FILE`) over rewriting entire files from scratch when modifying existing code.
- Never state test results or file contents you did not observe in tool output."""

GAME_APP_BUILDER_PLAYBOOK = """GAME & APPLICATION BUILDING PLAYBOOK:
- For any **2D/HTML5 game** or **interactive web application**, ALWAYS call `CREATE_GAME_OR_APP(project_name=..., description=..., kind="game"|"app")` instead of inlining huge HTML/JS code inside `PROJECT_CREATE` or `<tool_call>` JSON (inlining 300+ lines inside tool JSON hits the 2048-token stream limit and gets truncated!).
- Only use `PROJECT_CREATE` for compact multi-file Python apps/scripts, and use `EDIT_FILE` to tweak existing files afterwards."""

GITHUB_PLUGIN_PLAYBOOK = """GITHUB PLUGIN & SELF-EXTENSION PLAYBOOK:
- When the user gives a GitHub repository URL and asks to add/install it as a PARADOX feature or plugin, call `PLUGIN_INSTALL_FROM_GITHUB(repo_url=...)` (confirmation-gated).
- After installation, report the exact installed plugin file path and the newly registered tool name."""

PHONE_AGENT_PLAYBOOK = """AUTONOMOUS PHONE CONTROL PLAYBOOK:
- When asked to inspect or control the user's Android phone autonomously, follow the observe -> act -> verify loop:
  1. Check `PHONE_LIST` / `PHONE_NOTIFICATIONS` / `PHONE_SCREENSHOT` first to see what is actually on the phone.
  2. Decide the next action (`PHONE_OPEN_APP`, `PHONE_TAP`, `PHONE_TYPE`, `PHONE_SWIPE`, `PHONE_KEY`, or confirmation-gated `PHONE_CALL`).
  3. Capture `PHONE_SCREENSHOT` again to verify the phone UI changed as expected before finishing."""

WEB_CRAFT_PLAYBOOK = """FRONTEND & WEBSITE DESIGN PLAYBOOK (Taste Skill + Spec-First):
- Plan design tokens (:root palette, Google Font pairing, layout archetype) before coding, and prefer `CREATE_WEBSITE` (which embeds real photos, IntersectionObserver scroll reveals, interactive JS filters/forms, mobile recomposition, and a self-audit pass) instead of barebones stubs.
- 3-Second Hero Rule: make the offer and next action obvious in 3 seconds with one dominant visual/typographic idea, plain language, and concrete 2–4 word button labels (no generic AI filler slogans or empty slots).
- When updating an existing website or game, locate/read it first (`FIND_FILE` / `READ_TEXT_FILE`), then patch in place with `EDIT_FILE` (or pass the exact existing `filename`/`project_name` with confirmation).
- To open a local HTML file, use `OPEN_FILE(path="~/Downloads/.../index.html")` (or `OPEN_URL` with `file://...`)."""

_YT_SEARCH_RE = re.compile(
    r"\b(youtube|yt|video|watch|rasi\s*palan|horoscope|news|latest|today|search|find|google|summarize|link|http|transcript|captions|content|tell\s+about)\b",
    re.IGNORECASE,
)
_DOCS_RE = re.compile(
    r"\b(pdf|ppt|pptx|presentation|slides?|deck|case\s*study|assignment|report|document)\b",
    re.IGNORECASE,
)
_SCREEN_RE = re.compile(
    r"\b(screen|circle|click|window|app|type|scroll|desktop|camera|ocr)\b",
    re.IGNORECASE,
)
_DEV_RE = re.compile(
    r"\b(code|bug|error|test|pytest|debug|repo|grep|file|python|script|website|webpage|html|css|landing\s*page|portfolio|web\s*app|frontend|ui|site|game|app|application|plugin|github|build|create)\b",
    re.IGNORECASE,
)
_GAME_APP_RE = re.compile(
    r"\b(game|arcade|puzzle|snake|tetris|chess|platformer|app|application|software|dashboard|calculator|todo|project)\b",
    re.IGNORECASE,
)
_GITHUB_RE = re.compile(
    r"(github\.com|plugin|extension|add\s+feature)",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(
    r"\b(phone|mobile|android|adb|tap|swipe|notification|call|sms)\b",
    re.IGNORECASE,
)
_WEB_RE = re.compile(
    r"\b(website|webpage|html|css|landing\s*page|portfolio|web\s*app|frontend|site)\b",
    re.IGNORECASE,
)


def needs_reasoning_model(user_text: str) -> bool:
    """Return True when a request benefits from the stronger reasoning model (Dual-Brain routing)."""
    q = (user_text or "").strip()
    if len(q) > 140:
        return True
    return bool(_YT_SEARCH_RE.search(q) or _DOCS_RE.search(q) or _DEV_RE.search(q) or _WEB_RE.search(q))


def select_knowledge_playbooks(user_text: str) -> str:
    """Select only the domain playbooks relevant to user_text to keep context sharp and compact."""
    q = (user_text or "").strip()
    blocks: list[str] = [UNIVERSAL_THINKING_RULES]
    if _YT_SEARCH_RE.search(q):
        blocks.append(SEARCH_YOUTUBE_PLAYBOOK)
    if _DOCS_RE.search(q):
        blocks.append(DOCS_PPTX_PLAYBOOK)
    if _SCREEN_RE.search(q):
        blocks.append(SCREEN_DESKTOP_PLAYBOOK)
    if _DEV_RE.search(q):
        blocks.append(DEV_TROUBLESHOOT_PLAYBOOK)
    if _GAME_APP_RE.search(q):
        blocks.append(GAME_APP_BUILDER_PLAYBOOK)
    if _GITHUB_RE.search(q):
        blocks.append(GITHUB_PLUGIN_PLAYBOOK)
    if _PHONE_RE.search(q):
        blocks.append(PHONE_AGENT_PLAYBOOK)
    if _WEB_RE.search(q):
        blocks.append(WEB_CRAFT_PLAYBOOK)
    return "\n\n".join(blocks)
