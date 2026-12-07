"""Per-turn tool guard: loop caps, repeated-call detection, argument checks and integration argument fixes.

Runs as the agent's before_tool_callback. Returning a dict skips the tool and hands that dict
to the model as the tool result; raising ToolLoopError aborts the turn so it can be retried on
the fallback model.
"""

import json
import re
from collections import OrderedDict

from .integrations import REGISTRY
from .integrations.hooks import HOOKS

DEFAULT_MAX_CALLS = 20
# Recall tools return the same facts however often they are asked.
MAX_CALLS = {'memory_recall': 3, 'memory_reflect': 3}
MAX_IDENTICAL_CALLS = 2  # the third identical call is refused
ESCALATE_AFTER_BLOCKS = 2
# Arguments that only say which object to change. An update with nothing else changes nothing.
_IDENTIFIER = re.compile(r'(^|_)(id|uid|etag|task|project|calendar_name|calendar|note)$')


class ToolLoopError(RuntimeError):
    """The model keeps repeating blocked tool calls."""


def _required(tool) -> set[str]:
    try:
        declaration = tool._get_declaration()
    except Exception:  # noqa: BLE001 - ADK private API; unknown shape means no required fields are known
        return set()
    if declaration is None:
        return set()
    schema = getattr(declaration, 'parameters', None)
    required = getattr(schema, 'required', None)
    if required is None:
        required = (getattr(declaration, 'parameters_json_schema', None) or {}).get('required')
    return set(required or [])


class ToolGuard:
    """Tracks tool calls per invocation. escalate=True lets a persistent loop abort the turn."""

    def __init__(self, timezone: str = 'UTC', escalate: bool = False, remember: int = 64):
        self.timezone, self.escalate, self.remember = timezone, escalate, remember
        self._turns = OrderedDict()

    def _state(self, invocation_id: str) -> dict:
        state = self._turns.get(invocation_id)
        if state is None:
            state = self._turns[invocation_id] = {'calls': {}, 'seen': {}, 'blocks': 0}
            while len(self._turns) > self.remember:
                self._turns.popitem(last=False)
        return state

    def blocks(self, invocation_id) -> int:
        return self._turns.get(invocation_id, {}).get('blocks', 0)

    def forget(self, invocation_id: str) -> None:
        self._turns.pop(invocation_id, None)

    def _block(self, state: dict, message: str) -> dict:
        state['blocks'] += 1
        if self.escalate and state['blocks'] >= ESCALATE_AFTER_BLOCKS:
            raise ToolLoopError(message)
        return {'status': 'error', 'error': 'tool_call_refused', 'detail': message}

    def before_tool(self, tool, args: dict, tool_context) -> dict | None:
        state = self._state(tool_context.invocation_id)
        name = tool.name

        missing = sorted(_required(tool) - {k for k, v in args.items() if v is not None})
        if missing:
            return self._block(
                state,
                f'{name} is missing required arguments: {", ".join(missing)}. '
                'Call it again with every required argument filled in.',
            )
        if 'update' in name:
            changes = [k for k in args if not _IDENTIFIER.search(k)]
            if not changes:
                return self._block(
                    state,
                    f'{name} was called without any field to change. Include the fields '
                    'to update (for example title, description or due_date).',
                )

        for integration in REGISTRY:
            if integration.fix_args and name.startswith(integration.name + '_'):
                args.update(HOOKS[integration.fix_args](name, args, self.timezone))

        key = json.dumps(args, sort_keys=True, default=str)
        seen = state['seen'].get((name, key), 0)
        total = state['calls'].get(name, 0)
        if seen >= MAX_IDENTICAL_CALLS:
            return self._block(
                state,
                f'{name} was already called {seen} times with these exact arguments. '
                'Change the arguments, or stop and tell the user what failed.',
            )
        if total >= MAX_CALLS.get(name, DEFAULT_MAX_CALLS):
            return self._block(
                state,
                f'{name} reached its limit of {MAX_CALLS.get(name, DEFAULT_MAX_CALLS)} '
                'calls for this request. Answer with what you have.',
            )
        state['seen'][(name, key)] = seen + 1
        state['calls'][name] = total + 1
        return None
