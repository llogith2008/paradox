"""Teacher Distillation Script for 'apex-mind-7b'.

Generates a ChatML JSONL training dataset using PARADOX's strongest configured
cloud teacher model (e.g. openai/gpt-oss-120b or gemini-3-flash-preview) with
zero heavy local GPU/RAM load.

Usage:
    .venv/bin/python scripts/distill_apex_mind.py --count 100 --out ~/Downloads/apex_mind_dataset.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paradox.ai.base import ChatMessage
from paradox.ai.router import ModelRouter
from paradox.config import load_settings

APEX_SYSTEM_PROMPT = (
    "You are Apex Mind, a high-precision AI software architect and personal assistant. "
    "You think clearly, write clean bug-free code, respect user preferences, reply naturally in "
    "English, Tamil, or Tanglish, and never fabricate file creations or test results."
)

SEED_PROMPTS: list[tuple[str, str]] = [
    ("coding", "Write a clean FastAPI endpoint with SQLite WAL persistence and parameterized queries for a task tracker."),
    ("coding", "Explain how to fix an async race condition in Python asyncio and show a minimal working example."),
    ("coding", "Write a Python function that safely validates and resolves user file paths inside a base directory without path traversal."),
    ("coding", "Refactor a 60-line nested if/elif handler in Python into a clean table-driven mapping with type hints."),
    ("coding", "Write a responsive CSS Grid + Flexbox layout for a dark-mode analytics dashboard with zero horizontal overflow."),
    ("web", "Design the hero section and interactive filter tabs (vanilla JS + CSS variables) for a modern specialty coffee roastery website."),
    ("web", "Write a vanilla JS form validator with accessible aria-invalid states and inline error messages for a booking form."),
    ("web", "Create a compact, accessible mobile drawer navbar in HTML/CSS/JS that closes on Escape and link click."),
    ("debugging", "A Python web server returns HTTP 429 rate-limit errors mid-task. Show how to implement Retry-After aware backoff without blocking the event loop."),
    ("debugging", "An LLM-generated HTML file got truncated before </html>. Write a Python function to detect missing closing tags and broken #anchor links."),
    ("security", "List the top 5 security checks before deploying a local FastAPI app to a public cloud URL."),
    ("security", "Show how to sanitize user-supplied URLs in Python to prevent SSRF attacks on localhost and private IP ranges."),
    ("tool_use", "User asks: 'Create a neon arcade space shooter game in ~/Downloads/space_neon'. Output ONLY a <tool_call> JSON for CREATE_GAME_OR_APP."),
    ("tool_use", "User asks: 'Build a modern bakery website called Hearth & Crumb and save it as hearth.html'. Output ONLY a <tool_call> JSON for CREATE_WEBSITE."),
    ("tool_use", "User asks: 'Search YouTube for today's AI news and summarize the top video'. Explain the two-step tool order (search first, then watch) and emit Step 1 <tool_call>."),
    ("multilingual", "User says: 'enna da coding error varuthu, konjam quick ah fix sollu'. Reply helpfully in natural Tanglish/English."),
    ("multilingual", "User says: 'எனக்கு ஒரு simple Python script வேணும், folder-ல இருக்குற duplicate files-ஐ கண்டுபிடிக்கணும்'. Reply clearly with working code."),
    ("multilingual", "User says: 'explain REST vs WebSocket simply'. Give a crisp, practical comparison with when to use each."),
    ("architecture", "Design a lightweight persistent memory system using SQLite that stores compact session summaries and expands details by ID on demand."),
    ("architecture", "Explain how progressive disclosure in SKILL.md files reduces token usage while improving agent accuracy."),
]

VARIATION_TOPICS = [
    "an e-commerce checkout API",
    "a real-time chat server",
    "a personal finance tracker",
    "a weather dashboard",
    "a Markdown notes app",
    "a Pomodoro focus timer",
    "a restaurant reservation system",
    "a CLI log analyzer",
]


def _build_prompt_batch(count: int) -> list[str]:
    prompts: list[str] = [p for _, p in SEED_PROMPTS]
    rng = random.Random(42)
    while len(prompts) < count:
        cat, base = rng.choice(SEED_PROMPTS)
        topic = rng.choice(VARIATION_TOPICS)
        prompts.append(f"[{cat.upper()} VARIATION for {topic}] {base} Tailor the solution specifically for {topic}.")
    return prompts[:count]


async def distill_dataset(count: int, out_path: Path) -> None:
    settings = load_settings()
    router = ModelRouter(settings)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    existing_prompts: set[str] = set()
    if out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                msgs = rec.get("messages") or []
                if len(msgs) >= 2:
                    existing_prompts.add(msgs[1].get("content", ""))
            except Exception:
                continue

    prompts = [p for p in _build_prompt_batch(count) if p not in existing_prompts]
    print(f"Target={count} | Already saved={len(existing_prompts)} | Remaining={len(prompts)}")

    written = 0
    try:
        with out_path.open("a", encoding="utf-8") as fh:
            for idx, prompt in enumerate(prompts, start=1):
                try:
                    resp = await router.generate(
                        system_prompt=APEX_SYSTEM_PROMPT,
                        messages=[ChatMessage(role="user", content=prompt)],
                        temperature=0.4,
                        reasoning_mode=True,
                        patience_mode=True,
                    )
                    answer = (resp.text or "").strip()
                    if len(answer) < 30:
                        print(f"[{idx}/{len(prompts)}] Skipped short answer.")
                        continue
                    record = {
                        "messages": [
                            {"role": "system", "content": APEX_SYSTEM_PROMPT},
                            {"role": "user", "content": prompt},
                            {"role": "assistant", "content": answer},
                        ],
                        "teacher": f"{resp.provider}/{resp.model}",
                    }
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    fh.flush()
                    written += 1
                    print(f"[{idx}/{len(prompts)}] Saved via {resp.provider}/{resp.model} ({len(answer)} chars)")
                except Exception as exc:
                    print(f"[{idx}/{len(prompts)}] Error: {exc}")
    finally:
        await router.aclose()

    print(f"Done. Added {written} examples to {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Distill training dataset for apex-mind-7b")
    parser.add_argument("--count", type=int, default=40, help="Total dataset examples to generate")
    parser.add_argument(
        "--out",
        type=str,
        default=str(Path.home() / "Downloads" / "apex_mind_dataset.jsonl"),
        help="Output JSONL path",
    )
    args = parser.parse_args()
    asyncio.run(distill_dataset(args.count, Path(args.out).expanduser()))


if __name__ == "__main__":
    main()
