"""The memory tools the model can call. The user id is bound here, never taken from tool arguments."""

import hashlib
from collections.abc import Awaitable, Callable

from .context import _turn
from .memory import MemoryService


def memory_tools(
    memory: MemoryService, user_id: str, *, read_only: bool = False
) -> list[Callable[[str], Awaitable[dict]]]:
    """memory_recall, memory_reflect and memory_retain as plain functions ADK wraps into tools.

    read_only leaves out memory_retain."""

    async def memory_recall(query: str) -> dict:
        """Recall relevant personal context. Query narrowly, without secrets."""
        return await memory.recall(user_id, query)

    async def memory_reflect(query: str) -> dict:
        """Synthesize remembered experience; results are interpretations."""
        return await memory.reflect(user_id, query)

    async def memory_retain(content: str) -> dict:
        """Store one concise durable non-sensitive user fact. No transcripts or secrets."""
        turn = _turn.get()
        request_id = turn['request_id'] + ':fact:' + hashlib.sha256(content.encode()).hexdigest()
        result = await memory.retain(user_id, content, request_id)
        turn['retention'].append(result)
        return result

    return [memory_recall, memory_reflect] + ([] if read_only else [memory_retain])
