"""SQLite-backed short-term conversation history and long-term memory store."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from paradox.config import DB_PATH

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|pwd|secret|api[_-]?key|token|otp|pin|auth[_-]?code|private[_-]?key)",
    re.IGNORECASE,
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(nvapi-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,})"
)


class SensitiveDataError(ValueError):
    """Raised when attempting to persist secrets or credentials in long-term memory."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MemoryStore:
    """Thread-safe SQLite store compatible with ~/.paradox/memory.db."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(category, key)
                );
                CREATE TABLE IF NOT EXISTS app_usage (
                    app_name TEXT PRIMARY KEY,
                    launch_count INTEGER NOT NULL DEFAULT 1,
                    last_used TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    language TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS macros (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL DEFAULT '',
                    steps_json TEXT NOT NULL,
                    run_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_run_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tool_name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    ok INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    args_json TEXT NOT NULL DEFAULT '{}',
                    timestamp TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS routines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    time_hhmm TEXT NOT NULL,
                    task_prompt TEXT NOT NULL,
                    days TEXT NOT NULL DEFAULT 'daily',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_date TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS open_loops (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL,
                    context TEXT NOT NULL DEFAULT '',
                    importance INTEGER NOT NULL DEFAULT 3,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    follow_up_after TEXT NOT NULL DEFAULT '',
                    closed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    summary TEXT NOT NULL,
                    importance INTEGER NOT NULL DEFAULT 3,
                    kind TEXT NOT NULL DEFAULT 'observation',
                    created_at TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    category,
                    key,
                    value,
                    content='memories',
                    content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(rowid, category, key, value) VALUES (new.id, new.category, new.key, new.value);
                END;
                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, category, key, value) VALUES('delete', old.id, old.category, old.key, old.value);
                END;
                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, category, key, value) VALUES('delete', old.id, old.category, old.key, old.value);
                    INSERT INTO memories_fts(rowid, category, key, value) VALUES (new.id, new.category, new.key, new.value);
                END;
                """
            )
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")

    # --- Long-term memories ---

    @staticmethod
    def _validate_memory_entry(category: str, key: str, value: str) -> None:
        if not category.strip() or not key.strip() or not value.strip():
            raise ValueError("Category, key, and value must be non-empty.")
        if _SENSITIVE_KEY_RE.search(key) or _SENSITIVE_VALUE_RE.search(value):
            raise SensitiveDataError(
                "Passwords, API keys, OTPs, and auth tokens cannot be stored in long-term memory."
            )

    def upsert_memory(self, category: str, key: str, value: str) -> dict[str, Any]:
        """Insert or update a long-term memory item."""
        cat = category.strip().lower()
        k = key.strip()
        val = value.strip()
        self._validate_memory_entry(cat, k, val)
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories (category, key, value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(category, key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (cat, k, val, now),
            )
            row = conn.execute(
                "SELECT id, category, key, value, updated_at FROM memories WHERE category = ? AND key = ?",
                (cat, k),
            ).fetchone()
        return dict(row)

    def list_memories(self, category: str | None = None) -> list[dict[str, Any]]:
        """List all stored long-term memories (optionally filtered by category)."""
        with self._connect() as conn:
            if category:
                rows = conn.execute(
                    "SELECT id, category, key, value, updated_at FROM memories WHERE category = ? ORDER BY updated_at DESC",
                    (category.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, category, key, value, updated_at FROM memories ORDER BY updated_at DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def search_memories(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        """BM25 hybrid keyword search over long-term memories with LIKE fallback."""
        tokens = [t for t in re.findall(r"[a-zA-Z0-9_]+", query or "") if len(t) >= 2]
        if not tokens:
            return self.list_memories()[:limit]
        fts_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT m.id, m.category, m.key, m.value, m.updated_at
                    FROM memories_fts f
                    JOIN memories m ON m.id = f.rowid
                    WHERE memories_fts MATCH ?
                    ORDER BY bm25(memories_fts), m.updated_at DESC
                    LIMIT ?
                    """,
                    (fts_expr, limit),
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            except Exception:
                pass
            like_pat = f"%{tokens[0]}%"
            rows = conn.execute(
                """
                SELECT id, category, key, value, updated_at
                FROM memories
                WHERE key LIKE ? OR value LIKE ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_memory_by_id(self, memory_id: int, value: str, key: str | None = None, category: str | None = None) -> dict[str, Any] | None:
        """Update an existing memory item by ID."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, category, key, value FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            if existing is None:
                return None
            new_cat = (category or existing["category"]).strip().lower()
            new_key = (key or existing["key"]).strip()
            new_val = value.strip()
            self._validate_memory_entry(new_cat, new_key, new_val)
            now = _utc_now()
            conn.execute(
                "UPDATE memories SET category = ?, key = ?, value = ?, updated_at = ? WHERE id = ?",
                (new_cat, new_key, new_val, now, memory_id),
            )
            row = conn.execute(
                "SELECT id, category, key, value, updated_at FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
        return dict(row)

    def delete_memory(self, memory_id: int) -> bool:
        """Delete a long-term memory entry by ID."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            return cur.rowcount > 0

    # --- Conversation history ---

    def add_message(
        self,
        role: str,
        content: str,
        language: str = "english",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append a turn to conversation_history."""
        now = _utc_now()
        meta_str = json.dumps(metadata or {})
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO conversation_history (role, content, language, metadata_json, timestamp)
                VALUES (?, ?, ?, ?, ?)
                """,
                (role, content, language, meta_str, now),
            )
            msg_id = cur.lastrowid
        return {
            "id": msg_id,
            "role": role,
            "content": content,
            "language": language,
            "metadata": metadata or {},
            "timestamp": now,
        }

    def get_recent_messages(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent messages in chronological order."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, role, content, language, metadata_json, timestamp
                FROM conversation_history
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in reversed(rows):
            try:
                meta = json.loads(r["metadata_json"])
            except Exception:
                meta = {}
            items.append(
                {
                    "id": r["id"],
                    "role": r["role"],
                    "content": r["content"],
                    "language": r["language"],
                    "metadata": meta,
                    "timestamp": r["timestamp"],
                }
            )
        return items

    def clear_history(self) -> int:
        """Delete all conversation history entries and return count deleted."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM conversation_history")
            return cur.rowcount

    # --- App usage tracking ---

    def record_app_launch(self, app_name: str) -> None:
        """Increment launch counter for an application."""
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_usage (app_name, launch_count, last_used)
                VALUES (?, 1, ?)
                ON CONFLICT(app_name) DO UPDATE SET
                    launch_count = app_usage.launch_count + 1,
                    last_used = excluded.last_used
                """,
                (app_name.strip(), now),
            )

    def get_frequent_apps(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return most frequently launched applications."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT app_name, launch_count, last_used FROM app_usage ORDER BY launch_count DESC, last_used DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_memories(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        """BM25 hybrid keyword search over long-term memories with LIKE fallback."""
        tokens = [t for t in re.findall(r"[a-zA-Z0-9_]+", query or "") if len(t) >= 2]
        if not tokens:
            return self.list_memories()[:limit]
        fts_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT m.id, m.category, m.key, m.value, m.updated_at
                    FROM memories_fts f
                    JOIN memories m ON m.id = f.rowid
                    WHERE memories_fts MATCH ?
                    ORDER BY bm25(memories_fts), m.updated_at DESC
                    LIMIT ?
                    """,
                    (fts_expr, limit),
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            except Exception:
                pass
            like_pat = f"%{tokens[0]}%"
            rows = conn.execute(
                """
                SELECT id, category, key, value, updated_at
                FROM memories
                WHERE key LIKE ? OR value LIKE ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Reminders ---

    def add_reminder(self, title: str, due_at: str = "today") -> dict[str, Any]:
        """Persist a new reminder."""
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Reminder title cannot be empty.")
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO reminders (title, due_at, status, created_at) VALUES (?, ?, 'pending', ?)",
                (clean_title, due_at.strip() or "today", now),
            )
            row = conn.execute(
                "SELECT id, title, due_at, status, created_at FROM reminders WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        return dict(row)

    def list_reminders(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return reminders, optionally filtered by status."""
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT id, title, due_at, status, created_at FROM reminders WHERE status = ? ORDER BY id DESC",
                    (status.strip().lower(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, title, due_at, status, created_at FROM reminders ORDER BY id DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def search_memories(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        """BM25 hybrid keyword search over long-term memories with LIKE fallback."""
        tokens = [t for t in re.findall(r"[a-zA-Z0-9_]+", query or "") if len(t) >= 2]
        if not tokens:
            return self.list_memories()[:limit]
        fts_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT m.id, m.category, m.key, m.value, m.updated_at
                    FROM memories_fts f
                    JOIN memories m ON m.id = f.rowid
                    WHERE memories_fts MATCH ?
                    ORDER BY bm25(memories_fts), m.updated_at DESC
                    LIMIT ?
                    """,
                    (fts_expr, limit),
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            except Exception:
                pass
            like_pat = f"%{tokens[0]}%"
            rows = conn.execute(
                """
                SELECT id, category, key, value, updated_at
                FROM memories
                WHERE key LIKE ? OR value LIKE ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def complete_reminder(self, reminder_id: int) -> bool:
        """Mark a reminder as completed."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE reminders SET status = 'completed' WHERE id = ?",
                (reminder_id,),
            )
            return cur.rowcount > 0

    def delete_reminder(self, reminder_id: int) -> bool:
        """Delete a reminder by ID."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            return cur.rowcount > 0

    # --- Custom Workflow Macros ---

    def save_macro(self, name: str, steps: list[dict[str, Any]], description: str = "") -> dict[str, Any]:
        """Save or update a reusable named multi-step workflow macro."""
        clean_name = name.strip().lower().replace(" ", "_")
        if not clean_name:
            raise ValueError("Macro name cannot be empty.")
        if not steps or not isinstance(steps, list):
            raise ValueError("Macro must contain at least one step.")
        now = _utc_now()
        steps_str = json.dumps(steps[:12])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO macros (name, description, steps_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = excluded.description,
                    steps_json = excluded.steps_json
                """,
                (clean_name, description.strip(), steps_str, now),
            )
            row = conn.execute(
                "SELECT id, name, description, steps_json, run_count, created_at, last_run_at FROM macros WHERE name = ?",
                (clean_name,),
            ).fetchone()
        return self._decode_macro(dict(row))

    @staticmethod
    def _decode_macro(raw: dict[str, Any]) -> dict[str, Any]:
        try:
            raw["steps"] = json.loads(raw.pop("steps_json", "[]"))
        except Exception:
            raw["steps"] = []
        return raw

    def list_macros(self) -> list[dict[str, Any]]:
        """List all saved workflow macros."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, description, steps_json, run_count, created_at, last_run_at FROM macros ORDER BY run_count DESC, name ASC"
            ).fetchall()
        return [self._decode_macro(dict(r)) for r in rows]

    def get_macro(self, name: str) -> dict[str, Any] | None:
        """Fetch one saved workflow macro by name (case-insensitive)."""
        clean_name = name.strip().lower().replace(" ", "_")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, description, steps_json, run_count, created_at, last_run_at FROM macros WHERE name = ?",
                (clean_name,),
            ).fetchone()
        return self._decode_macro(dict(row)) if row else None

    def mark_macro_run(self, name: str) -> None:
        """Increment run count and update last_run_at for a macro."""
        clean_name = name.strip().lower().replace(" ", "_")
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE macros SET run_count = run_count + 1, last_run_at = ? WHERE name = ?",
                (now, clean_name),
            )

    def delete_macro(self, name: str) -> bool:
        """Delete a workflow macro by name."""
        clean_name = name.strip().lower().replace(" ", "_")
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM macros WHERE name = ?", (clean_name,))
            return cur.rowcount > 0

    # --- Tool Audit Log ---

    def add_audit_entry(
        self,
        *,
        tool_name: str,
        category: str,
        ok: bool,
        summary: str,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an executed tool event for user transparency."""
        redacted: dict[str, Any] = {}
        for k, v in (args or {}).items():
            if _SENSITIVE_KEY_RE.search(str(k)) or (
                tool_name.upper() == "SELF_UPDATE_ENV" and str(k) == "value"
            ):
                redacted[k] = "••••••••" if v else ""
            else:
                redacted[k] = str(v)[:180] if isinstance(v, str) else v
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO audit_log (tool_name, category, ok, summary, args_json, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                (tool_name.upper(), category, 1 if ok else 0, summary[:400], json.dumps(redacted, default=str), now),
            )
            conn.execute(
                "DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY id DESC LIMIT 300)"
            )
            row = conn.execute(
                "SELECT id, tool_name, category, ok, summary, args_json, timestamp FROM audit_log WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
        d = dict(row)
        d["ok"] = bool(d["ok"])
        d["args"] = json.loads(d.pop("args_json", "{}"))
        return d

    def list_audit_entries(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return recent tool audit entries, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, tool_name, category, ok, summary, args_json, timestamp FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["ok"] = bool(d["ok"])
            try:
                d["args"] = json.loads(d.pop("args_json", "{}"))
            except Exception:
                d["args"] = {}
            out.append(d)
        return out

    # --- Scheduled Routines ---

    def save_routine(
        self,
        name: str,
        time_hhmm: str,
        task_prompt: str,
        days: str = "daily",
        enabled: bool = True,
    ) -> dict[str, Any]:
        clean_name = name.strip().lower().replace(" ", "_")
        if not clean_name or not task_prompt.strip():
            raise ValueError("Routine name and task_prompt are required.")
        if not re.match(r"^(?:[01]?\d|2[0-3]):[0-5]\d$", time_hhmm.strip()):
            raise ValueError("time_hhmm must be in 24-hour HH:MM format (e.g., '08:00' or '19:30').")
        hh, mm = time_hhmm.strip().split(":")
        norm_time = f"{int(hh):02d}:{int(mm):02d}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO routines (name, time_hhmm, task_prompt, days, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    time_hhmm = excluded.time_hhmm,
                    task_prompt = excluded.task_prompt,
                    days = excluded.days,
                    enabled = excluded.enabled
                """,
                (clean_name, norm_time, task_prompt.strip(), days.strip().lower() or "daily", 1 if enabled else 0, now),
            )
            row = conn.execute(
                "SELECT id, name, time_hhmm, task_prompt, days, enabled, last_run_date, created_at FROM routines WHERE name = ?",
                (clean_name,),
            ).fetchone()
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d

    def list_routines(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if enabled_only:
                rows = conn.execute(
                    "SELECT id, name, time_hhmm, task_prompt, days, enabled, last_run_date, created_at FROM routines WHERE enabled = 1 ORDER BY time_hhmm ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, name, time_hhmm, task_prompt, days, enabled, last_run_date, created_at FROM routines ORDER BY time_hhmm ASC"
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            out.append(d)
        return out

    def mark_routine_run(self, name: str, run_date: str) -> None:
        clean_name = name.strip().lower().replace(" ", "_")
        with self._connect() as conn:
            conn.execute(
                "UPDATE routines SET last_run_date = ? WHERE name = ?",
                (run_date, clean_name),
            )

    def get_routine(self, name: str) -> dict[str, Any] | None:
        clean_name = name.strip().lower().replace(" ", "_")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, time_hhmm, task_prompt, days, enabled, last_run_date, created_at FROM routines WHERE name = ?",
                (clean_name,),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        return d

    def update_routine(
        self,
        name: str,
        *,
        time_hhmm: str | None = None,
        task_prompt: str | None = None,
        days: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_routine(name)
        if existing is None:
            return None
        new_time = existing["time_hhmm"]
        if time_hhmm is not None and time_hhmm.strip():
            if not re.match(r"^(?:[01]?\d|2[0-3]):[0-5]\d$", time_hhmm.strip()):
                raise ValueError("time_hhmm must be in 24-hour HH:MM format (e.g., '08:00' or '19:30').")
            hh, mm = time_hhmm.strip().split(":")
            new_time = f"{int(hh):02d}:{int(mm):02d}"
        new_prompt = task_prompt.strip() if (task_prompt is not None and task_prompt.strip()) else existing["task_prompt"]
        new_days = days.strip().lower() if (days is not None and days.strip()) else existing["days"]
        new_enabled = existing["enabled"] if enabled is None else bool(enabled)
        clean_name = existing["name"]
        with self._connect() as conn:
            conn.execute(
                "UPDATE routines SET time_hhmm = ?, task_prompt = ?, days = ?, enabled = ? WHERE name = ?",
                (new_time, new_prompt, new_days, 1 if new_enabled else 0, clean_name),
            )
        return self.get_routine(clean_name)

    def delete_routine(self, name: str) -> bool:
        clean_name = name.strip().lower().replace(" ", "_")
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM routines WHERE name = ?", (clean_name,))
            return cur.rowcount > 0

    # --- Open Loops & Episodic Memory ---

    def add_open_loop(
        self,
        topic: str,
        context: str = "",
        importance: int = 3,
        follow_up_after: str = "",
    ) -> dict[str, Any]:
        clean_topic = " ".join((topic or "").split())[:160]
        if not clean_topic:
            raise ValueError("Open loop topic is required.")
        now = _utc_now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM open_loops WHERE status = 'open' AND lower(topic) = lower(?)",
                (clean_topic,),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE open_loops SET context = ?, importance = MAX(importance, ?) WHERE id = ?",
                    (context.strip()[:400], max(1, min(int(importance), 5)), existing["id"]),
                )
                row = conn.execute("SELECT * FROM open_loops WHERE id = ?", (existing["id"],)).fetchone()
            else:
                cur = conn.execute(
                    "INSERT INTO open_loops (topic, context, importance, status, created_at, follow_up_after) VALUES (?, ?, ?, 'open', ?, ?)",
                    (clean_topic, context.strip()[:400], max(1, min(int(importance), 5)), now, follow_up_after),
                )
                row = conn.execute("SELECT * FROM open_loops WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_open_loops(self, status: str = "open", limit: int = 8) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status == "all":
                rows = conn.execute(
                    "SELECT * FROM open_loops ORDER BY importance DESC, id DESC LIMIT ?",
                    (max(1, min(int(limit), 50)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM open_loops WHERE status = ? ORDER BY importance DESC, id DESC LIMIT ?",
                    (status, max(1, min(int(limit), 50))),
                ).fetchall()
        return [dict(r) for r in rows]

    def close_open_loop(self, loop_id: int | None = None, keyword: str = "") -> int:
        now = _utc_now()
        with self._connect() as conn:
            if loop_id is not None:
                cur = conn.execute(
                    "UPDATE open_loops SET status = 'closed', closed_at = ? WHERE id = ? AND status = 'open'",
                    (now, int(loop_id)),
                )
                return cur.rowcount
            kw = (keyword or "").strip().lower()
            if kw:
                cur = conn.execute(
                    "UPDATE open_loops SET status = 'closed', closed_at = ? WHERE status = 'open' AND (lower(topic) LIKE ? OR lower(context) LIKE ?)",
                    (now, f"%{kw}%", f"%{kw}%"),
                )
                return cur.rowcount
        return 0

    def add_episode(self, summary: str, importance: int = 3, kind: str = "observation") -> dict[str, Any]:
        clean = " ".join((summary or "").split())[:400]
        if not clean:
            raise ValueError("Episode summary is required.")
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO episodes (summary, importance, kind, created_at) VALUES (?, ?, ?, ?)",
                (clean, max(1, min(int(importance), 5)), kind.strip() or "observation", now),
            )
            row = conn.execute("SELECT * FROM episodes WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_episodes(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM episodes ORDER BY importance DESC, id DESC LIMIT ?",
                (max(1, min(int(limit), 30)),),
            ).fetchall()
        return [dict(r) for r in rows]
