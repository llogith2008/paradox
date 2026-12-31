"""Short-term and long-term memory persistence for PARADOX."""

from typing import TYPE_CHECKING, Any

from paradox.memory.store import MemoryStore, SensitiveDataError

if TYPE_CHECKING:
    from paradox.memory.context import ConversationManager


def __getattr__(name: str) -> Any:
    if name == "ConversationManager":
        from paradox.memory.context import ConversationManager

        return ConversationManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["MemoryStore", "SensitiveDataError", "ConversationManager"]
