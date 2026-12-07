"""Per-turn context shared between the runtime and tools without circular imports."""

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

# Set by Runtime._turn() for the duration of each chat/trigger turn.
# Value is a mutable dict; tools may append to its 'attachments' list.
_turn: ContextVar[dict] = ContextVar('adk_turn')


ToolProfile = Literal['all', 'read_only', 'none']


@dataclass(frozen=True)
class TurnOptions:
    """Per-turn choices a /webhook caller can make. The defaults are a normal turn; every option only narrows it."""

    instructions: str | None = None  # extra system instructions for this turn only
    tools: ToolProfile = 'all'
    ephemeral: bool = False  # fresh session, deleted afterwards, no automatic memory recall
    # 'replace': the system prompt is the caller's instructions only (plus the tools note and memory block).
    instructions_mode: Literal['append', 'replace'] = 'append'
    integrations: tuple[str, ...] | None = None  # MCP integrations this turn may use; None is all enabled
