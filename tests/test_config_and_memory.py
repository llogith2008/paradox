"""Tests for configuration persistence and SQLite memory/conversation store."""

from pathlib import Path
import pytest

from paradox.config import ParadoxSettings, load_settings, save_settings
from paradox.memory.store import MemoryStore, SensitiveDataError


def test_settings_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    s = ParadoxSettings(primary_provider="nvidia", primary_model="nvidia/nemotron-3.5-bolt-e4b", temperature=0.4)
    s.voice.speech_rate = 1.2
    save_settings(s, path)

    loaded = load_settings(path)
    assert loaded.primary_provider == "nvidia"
    assert loaded.primary_model == "nvidia/nemotron-3.5-bolt-e4b"
    assert loaded.temperature == 0.4
    assert loaded.voice.speech_rate == 1.2


def test_memory_crud_and_secret_guard(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "mem.db")

    created = store.upsert_memory("user_info", "name", "Logith")
    assert created["value"] == "Logith"

    updated = store.update_memory_by_id(created["id"], "Logith Kumar")
    assert updated is not None
    assert updated["value"] == "Logith Kumar"

    items = store.list_memories()
    assert len(items) == 1

    with pytest.raises(SensitiveDataError):
        store.upsert_memory("user_info", "gmail_password", "hunter2")

    with pytest.raises(SensitiveDataError):
        store.upsert_memory("notes", "key", "nvapi-abcdefghijklmnopqrstuvwxyz123456")

    assert store.delete_memory(created["id"]) is True
    assert store.list_memories() == []


def test_conversation_history_order_and_clear(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "hist.db")
    store.add_message("user", "Hello", language="english")
    store.add_message("assistant", "Hi there", language="english")
    store.add_message("user", "Epdi irukka?", language="tanglish")

    recent = store.get_recent_messages(limit=2)
    assert [m["content"] for m in recent] == ["Hi there", "Epdi irukka?"]

    deleted = store.clear_history()
    assert deleted == 3
    assert store.get_recent_messages() == []
