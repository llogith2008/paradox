"""Skydive-Neo-inspired distant observation folding and token budget manager.

Keeps recent turns and high-signal facts verbatim while folding older verbose
tool outputs, logs, and screenshot observations into compact structured digests
to preserve context quality and cut token spend.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from paradox.ai.base import ChatMessage

_PATH_OR_URL_RE = re.compile(r"(?:https?://\S+|(?:/[A-Za-z0-9._-]+){2,}|~/[A-Za-z0-9._/\-]+)")
_ERROR_LINE_RE = re.compile(r"\b(error|failed|exception|timeout|429|404|500|traceback)\b", re.IGNORECASE)


def estimate_tokens(text: str) -> int:
    """Fast conservative token estimate (~4 chars/token for English/code)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


@dataclass(frozen=True)
class FoldedContext:
    """Output produced by ContextFolder.fold()."""

    messages: list[ChatMessage]
    folded_summary: str
    folded_count: int
    original_chars: int
    folded_chars: int

    @property
    def compression_ratio(self) -> float:
        if self.original_chars <= 0:
            return 1.0
        return round(self.folded_chars / self.original_chars, 4)

    @property
    def savings_ratio(self) -> float:
        if self.original_chars <= 0:
            return 0.0
        return round(max(0.0, 1.0 - (self.folded_chars / self.original_chars)), 4)


def _distill_turn(role: str, content: str, max_chars: int = 180) -> str:
    """Extract high-signal summary preserving URLs, file paths, and error cues."""
    clean = " ".join((content or "").split())
    if len(clean) <= max_chars:
        return f"- {role.upper()}: {clean}"

    anchors: list[str] = []
    for match in _PATH_OR_URL_RE.findall(clean)[:2]:
        if match not in anchors:
            anchors.append(match[:72])

    err_hint = ""
    if _ERROR_LINE_RE.search(clean):
        for seg in re.split(r"[.!?\n]", content or ""):
            if _ERROR_LINE_RE.search(seg):
                err_hint = " ".join(seg.split())[:80]
                break

    head = clean[: max(60, max_chars - (len(err_hint) + 40))]
    parts = [f"- {role.upper()}: {head}..."]
    if err_hint:
        parts.append(f"[err: {err_hint}]")
    if anchors:
        parts.append(f"[refs: {', '.join(anchors)}]")
    return " ".join(parts)


class ContextFolder:
    """Single-spine context budgeter implementing distant observation folding."""

    def __init__(
        self,
        *,
        keep_recent_turns: int = 8,
        max_total_chars: int = 6000,
        max_summary_chars: int = 2200,
        max_single_older_chars: int = 180,
    ) -> None:
        self.keep_recent_turns = max(2, int(keep_recent_turns))
        self.max_total_chars = max(1000, int(max_total_chars))
        self.max_summary_chars = max(300, int(max_summary_chars))
        self.max_single_older_chars = max(80, int(max_single_older_chars))
        self._cache: dict[tuple[int, int], str] = {}

    def fold(self, recent: list[dict[str, Any]]) -> FoldedContext:
        """Keep the tail verbatim and fold older turns when count or size exceeds budget."""
        orig_chars = sum(len(str(m.get("content") or "")) for m in recent)
        if not recent:
            return FoldedContext(messages=[], folded_summary="", folded_count=0, original_chars=0, folded_chars=0)

        if len(recent) <= self.keep_recent_turns + 1 and orig_chars <= self.max_total_chars:
            msgs = [ChatMessage(role=str(m["role"]), content=str(m["content"])) for m in recent]
            return FoldedContext(
                messages=msgs,
                folded_summary="",
                folded_count=0,
                original_chars=orig_chars,
                folded_chars=orig_chars,
            )

        split_idx = max(1, len(recent) - self.keep_recent_turns)
        older = recent[:split_idx]
        tail = recent[split_idx:]

        last_id = int(older[-1].get("id") or 0)
        cache_key = (len(older), last_id)
        summary = self._cache.get(cache_key)
        if summary is None:
            digest_lines: list[str] = []
            used = 0
            for item in older[-32:]:
                txt = str(item.get("content") or "").strip()
                if not txt:
                    continue
                line = _distill_turn(str(item.get("role") or "user"), txt, max_chars=self.max_single_older_chars)
                if used + len(line) + 1 > self.max_summary_chars:
                    digest_lines.append(f"... ({len(older) - len(digest_lines)} earlier turn(s) folded)")
                    break
                digest_lines.append(line)
                used += len(line) + 1
            summary = "\n".join(digest_lines)
            if len(self._cache) > 64:
                self._cache.clear()
            self._cache[cache_key] = summary

        # Also trim exceptionally huge individual non-final messages in the tail if still over budget
        tail_budget = max(800, self.max_total_chars - len(summary))
        msgs: list[ChatMessage] = []
        for idx, m in enumerate(tail):
            role = str(m["role"])
            content = str(m["content"])
            is_last = idx == len(tail) - 1
            per_msg_cap = max(1200, tail_budget // 2) if is_last else max(500, tail_budget // max(2, len(tail)))
            if len(content) > per_msg_cap and not is_last:
                content = content[: per_msg_cap - 120] + "\n...[middle observation folded]...\n" + content[-90:]
            msgs.append(ChatMessage(role=role, content=content))

        folded_chars = len(summary) + sum(len(m.content) for m in msgs)
        return FoldedContext(
            messages=msgs,
            folded_summary=summary,
            folded_count=len(older),
            original_chars=orig_chars,
            folded_chars=folded_chars,
        )


@dataclass(frozen=True)
class ObservationEntry:
    """Compact folded digest of a visual/screen observation on the active spine."""

    id: int
    timestamp: float
    dhash: str
    change_ratio: float
    roi_box: tuple[int, int, int, int] | None
    ocr_digest: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "dhash": self.dhash,
            "change_ratio": round(self.change_ratio, 4),
            "roi_box": list(self.roi_box) if self.roi_box else None,
            "ocr_digest": self.ocr_digest,
            "reason": self.reason,
        }


class ObservationSpine:
    """Distant screenshot folding + rolling context with selective recall (Skydive-Neo / MiniSkydive)."""

    def __init__(self, *, active_window: int = 6, max_archive: int = 200) -> None:
        self.active_window = max(2, int(active_window))
        self.max_archive = max(20, int(max_archive))
        self._next_id = 1
        self._active: list[ObservationEntry] = []
        self._archive: list[ObservationEntry] = []

    def record(
        self,
        *,
        dhash: str,
        change_ratio: float,
        roi_box: tuple[int, int, int, int] | None = None,
        ocr_digest: str = "",
        reason: str = "delta",
        timestamp: float | None = None,
    ) -> ObservationEntry:
        import time as _time

        clean_digest = " ".join((ocr_digest or "").split())[:240]
        entry = ObservationEntry(
            id=self._next_id,
            timestamp=_time.time() if timestamp is None else float(timestamp),
            dhash=dhash,
            change_ratio=float(change_ratio),
            roi_box=roi_box,
            ocr_digest=clean_digest,
            reason=reason,
        )
        self._next_id += 1
        self._active.append(entry)
        while len(self._active) > self.active_window:
            folded = self._active.pop(0)
            # Compress archived OCR digest further to keep recall index tiny
            if len(folded.ocr_digest) > 120:
                folded = ObservationEntry(
                    id=folded.id,
                    timestamp=folded.timestamp,
                    dhash=folded.dhash,
                    change_ratio=folded.change_ratio,
                    roi_box=folded.roi_box,
                    ocr_digest=folded.ocr_digest[:120],
                    reason=folded.reason,
                )
            self._archive.append(folded)
        if len(self._archive) > self.max_archive:
            self._archive = self._archive[-self.max_archive :]
        return entry

    def active_entries(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._active]

    def recall(self, query: str = "", *, dhash: str = "", limit: int = 5) -> list[dict[str, Any]]:
        """Recall relevant folded observations by keyword overlap or perceptual dHash proximity."""
        all_items = self._archive + self._active
        if not all_items:
            return []
        q_toks = {t for t in re.findall(r"[a-z0-9]{2,}", (query or "").lower())}
        scored: list[tuple[float, ObservationEntry]] = []
        for entry in all_items:
            score = 0.0
            if q_toks:
                hay = f"{entry.ocr_digest} {entry.reason}".lower()
                hits = sum(1 for t in q_toks if t in hay)
                if hits:
                    score += hits * 2.0
            if dhash and entry.dhash and len(dhash) == len(entry.dhash):
                dist = (int(dhash, 16) ^ int(entry.dhash, 16)).bit_count()
                if dist <= 12:
                    score += (13 - dist) * 0.25
            if not q_toks and not dhash:
                score = float(entry.id)
            if score > 0:
                scored.append((score, entry))
        scored.sort(key=lambda pair: (pair[0], pair[1].id), reverse=True)
        return [entry.to_dict() for _, entry in scored[: max(1, min(20, int(limit)))]]

    def stats(self) -> dict[str, Any]:
        return {
            "active_count": len(self._active),
            "folded_count": len(self._archive),
            "total_recorded": self._next_id - 1,
        }
