"""Discover and load SKILL.md instruction files on demand."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent
USER_SKILLS_DIR = Path.home() / ".paradox" / "skills"

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


@dataclass(frozen=True)
class SkillSpec:
    name: str
    description: str
    path: Path
    body: str
    triggers: tuple[str, ...] = ()


def _parse_skill_file(path: Path) -> SkillSpec | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:
        return None
    m = _FRONTMATTER_RE.match(raw)
    if m:
        try:
            meta = yaml.safe_load(m.group(1)) or {}
        except Exception:
            meta = {}
        body = m.group(2).strip()
    else:
        meta = {}
        body = raw.strip()
    name = str(meta.get("name") or path.stem).strip()
    desc = str(meta.get("description") or "Domain workflow instructions.").strip()
    raw_triggers = meta.get("triggers") or ()
    if isinstance(raw_triggers, str):
        triggers = tuple(t.strip().lower() for t in raw_triggers.split(",") if t.strip())
    elif isinstance(raw_triggers, (list, tuple)):
        triggers = tuple(str(t).strip().lower() for t in raw_triggers if str(t).strip())
    else:
        triggers = ()
    if not name or not body:
        return None
    return SkillSpec(name=name, description=desc, path=path, body=body, triggers=triggers)


def discover_skills(extra_dirs: tuple[Path, ...] = ()) -> dict[str, SkillSpec]:
    """Discover built-in and user SKILL.md / *.md files (user overrides built-in by name)."""
    skills: dict[str, SkillSpec] = {}
    search_dirs = [BUILTIN_SKILLS_DIR, USER_SKILLS_DIR, *extra_dirs]
    for root in search_dirs:
        if not root.is_dir():
            continue
        for md_path in sorted(root.glob("*.md")):
            spec = _parse_skill_file(md_path)
            if spec is not None:
                skills[spec.name.lower()] = spec
        for sub_md in sorted(root.glob("*/SKILL.md")):
            spec = _parse_skill_file(sub_md)
            if spec is not None:
                skills[spec.name.lower()] = spec
    return skills


def list_skills_summary(extra_dirs: tuple[Path, ...] = ()) -> str:
    """Return a compact catalog of available skills for the system prompt."""
    skills = discover_skills(extra_dirs=extra_dirs)
    if not skills:
        return ""
    lines = [f"- {s.name}: {s.description}" for s in skills.values()]
    return "AVAILABLE SKILLS (call LOAD_SKILL(name) when relevant):\n" + "\n".join(lines)


def load_skill_content(name: str, extra_dirs: tuple[Path, ...] = ()) -> SkillSpec | None:
    """Load full SKILL.md instructions by exact or partial skill name."""
    key = (name or "").strip().lower()
    if not key:
        return None
    skills = discover_skills(extra_dirs=extra_dirs)
    if key in skills:
        return skills[key]
    for k, spec in skills.items():
        if key in k:
            return spec
    return None


def match_relevant_skills(
    user_text: str,
    *,
    limit: int = 2,
    max_chars: int = 4200,
    extra_dirs: tuple[Path, ...] = (),
) -> str:
    """Auto-select up to `limit` SKILL.md bodies whose triggers match `user_text`."""
    low = (user_text or "").strip().lower()
    if not low or limit <= 0:
        return ""
    skills = discover_skills(extra_dirs=extra_dirs)
    scored: list[tuple[int, SkillSpec]] = []
    for spec in skills.values():
        score = 0
        for trig in spec.triggers:
            if trig and trig in low:
                score += 3 if " " in trig else 2
        if spec.name.lower().replace("-", " ") in low:
            score += 3
        if score > 0:
            scored.append((score, spec))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1].name))
    per_skill_cap = max(800, max_chars // max(1, min(limit, len(scored))))
    blocks: list[str] = []
    for _, spec in scored[:limit]:
        excerpt = spec.body[:per_skill_cap].strip()
        if len(spec.body) > per_skill_cap:
            excerpt += "\n... (call LOAD_SKILL for full instructions)"
        blocks.append(f"### AUTO-LOADED SKILL: {spec.name}\n{excerpt}")
    return "MATCHED DOMAIN SKILLS:\n" + "\n\n".join(blocks)
