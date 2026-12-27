"""On-demand SKILL.md loader for JARVIS (inspired by Antigravity Skills)."""

from jarvis.skills.loader import (
    SkillSpec,
    discover_skills,
    list_skills_summary,
    load_skill_content,
    match_relevant_skills,
)

__all__ = [
    "SkillSpec",
    "discover_skills",
    "list_skills_summary",
    "load_skill_content",
    "match_relevant_skills",
]
