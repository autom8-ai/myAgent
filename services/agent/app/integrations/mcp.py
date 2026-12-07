"""MCP client wrappers: timeouts, size caps, scrubbed errors and a graceful "unavailable" tool."""

import asyncio
import contextlib
import json
import logging
import re
import time

from google.adk.tools.base_tool import BaseTool
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

log = logging.getLogger('adk.mcp')


def _scrub(text, limit=300):
    """Keep the cause of a failure but drop URLs, credentials and long tokens before the model sees it."""
    text = re.sub(r'(?i)\b(?:bearer|basic)\s+\S+', '<redacted>', str(text))
    text = re.sub(r'https?://\S+', '<url>', text)
    text = re.sub(r'(?i)\b(token|key|secret|password|authorization)\b(\s*[=:]\s*)\S+', r'\1\2<redacted>', text)
    text = re.sub(r'\b[A-Za-z0-9_\-]{20,}\b', '<redacted>', text)
    return ' '.join(text.split())[:limit]


def _error_detail(result):
    """Text of an MCP error result, e.g. the HTTP status and message from Vikunja."""
    content = result.get('content')
    if isinstance(content, list):
        content = ' '.join(c.get('text', '') for c in content if isinstance(c, dict))
    return _scrub(content) if content else None


def _tool_error(detail):
    result = {'status': 'error', 'error': 'mcp_tool_failed'}
    if detail:
        result['detail'] = detail
    return result


class BoundedTool(BaseTool):
    def __init__(self, inner, timeout):
        super().__init__(name=inner.name, description=inner.description)
        self.inner, self.timeout = inner, timeout

    def _get_declaration(self):
        return self.inner._get_declaration()

    async def run_async(self, *, args, tool_context):
        try:
            async with asyncio.timeout(self.timeout):
                result = await self.inner.run_async(args=args, tool_context=tool_context)
            if hasattr(result, 'model_dump'):
                result = result.model_dump(mode='json')
            raw = json.dumps(result, ensure_ascii=False)
            if len(raw.encode()) > 100_000:
                return {'status': 'error', 'error': 'tool_response_too_large'}
            # Keep the stable code and add a scrubbed cause so the model can correct its call.
            if isinstance(result, dict) and result.get('isError'):
                return _tool_error(_error_detail(result))
            return result
        except TimeoutError:
            return _tool_error('timed out')
        except Exception as error:  # noqa: BLE001 - tool errors are scrubbed and returned to the model
            return _tool_error(f'{type(error).__name__}: {_scrub(error)}')


def _failure_status(error: BaseException) -> int | None:
    """The HTTP status in a failure's cause chain (including exception groups), if there is one."""
    seen, queue = set(), [error]
    while queue:
        current = queue.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        status = getattr(getattr(current, 'response', None), 'status_code', None)
        if status:
            return status
        queue += [e for e in (*getattr(current, 'exceptions', ()), current.__cause__, current.__context__) if e]
    return None


# ADK's get_tools without its retry-on-error decorator: one attempt. Fall back to the retrying version if absent.
_LIST_ONCE = getattr(McpToolset.get_tools, '__wrapped__', None)
if _LIST_ONCE is None:
    log.warning('ADK McpToolset.get_tools has no __wrapped__; MCP listings keep ADK retry')
    _LIST_ONCE = McpToolset.get_tools

TRANSIENT_BACKOFF_SECONDS = 60


class BoundedMcpToolset(McpToolset):
    """An MCP server exposing only the allowed tools, as <prefix>_<tool>, each call bounded by timeout.

    The tool list is cached for cache_seconds, so it is not fetched before every model call. A failed listing
    is attempted once and logged. The previous list keeps being served if there is one; otherwise an
    "unavailable" placeholder is. The server is not contacted again for a backoff window: backoff_seconds after
    an HTTP 4xx (blocked, unauthorised), a short 60 s after a timeout, connection error or 5xx.
    One listing per server is in flight at a time; turns arriving meanwhile wait for it, bounded by timeout.
    """

    def __init__(
        self,
        *,
        url: str,
        token: str | None,
        allowed: list[str],
        prefix: str,
        timeout: float,
        cache_seconds: float = 300,
        backoff_seconds: float = 300,
    ):
        super().__init__(
            connection_params=StreamableHTTPConnectionParams(
                url=url,
                headers={'Authorization': f'Bearer {token}'} if token else {},
                timeout=timeout,
                sse_read_timeout=timeout,
            ),
            tool_filter=allowed,
            tool_name_prefix=prefix,
        )
        self.bound_timeout = timeout
        self.capability_prefix = prefix
        self.cache_seconds, self.backoff_seconds = cache_seconds, backoff_seconds
        self._cached: tuple[float, list] | None = None  # (expiry, tools); kept after expiry as the stale fallback
        self._skip_until = 0.0
        self._placeholder: list = []
        self._listing = asyncio.Lock()

    def _backoff_window(self, status: int | None) -> float:
        return (
            self.backoff_seconds
            if status is not None and 400 <= status < 500
            else min(TRANSIENT_BACKOFF_SECONDS, self.backoff_seconds)
        )

    def _fresh(self) -> list | None:
        """Tools to return without contacting the server, or None when it should be listed."""
        now = time.monotonic()
        if self._cached and now < self._cached[0]:
            return self._cached[1]
        if now < self._skip_until:
            return self._cached[1] if self._cached else self._placeholder
        return None

    async def get_tools(self, readonly_context=None):
        if (tools := self._fresh()) is not None:
            return tools
        async with self._listing:
            if (tools := self._fresh()) is not None:  # another turn listed while this one waited
                return tools
            try:
                async with asyncio.timeout(self.bound_timeout):
                    listed = await _LIST_ONCE(self, readonly_context)
            except Exception as error:  # noqa: BLE001 - any discovery failure skips this server for a while
                status = _failure_status(error)
                label = f'HTTP {status}' if status else type(error).__name__
                window = self._backoff_window(status)
                log.warning(
                    'MCP integration %s unavailable (%s); not retrying for %ss',
                    self.capability_prefix,
                    label,
                    window,
                )
                self._skip_until = time.monotonic() + window
                self._placeholder = [self._unavailable_tool(f'temporarily unavailable ({label})')]
                # A restarted server rejects the session id ADK still holds: drop the pooled sessions.
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(2):
                        await self.close()
                return self._cached[1] if self._cached else self._placeholder
            tools = [BoundedTool(tool, self.bound_timeout) for tool in listed] or [
                self._unavailable_tool('has no supported tools')
            ]
            self._cached = (time.monotonic() + self.cache_seconds, tools)
            self._skip_until = 0.0
            return tools

    def _unavailable_tool(self, reason: str):
        async def capability_unavailable() -> dict:
            """This integration is unavailable or has no supported allowed tools. \
Report unavailability to the user; do not infer empty data or success."""
            return {'status': 'unavailable', 'error': 'mcp_discovery_failed_or_unsupported', 'detail': reason}

        capability_unavailable.__name__ = self.capability_prefix + '_unavailable'
        return FunctionTool(capability_unavailable)
