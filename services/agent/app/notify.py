"""Server-side Pushover delivery through the Pushover MCP's stateless JSON-RPC endpoint."""

import httpx

MAX_MESSAGE = 1024  # Pushover message limit
MAX_TITLE = 250


class Notifier:
    """Sends one notification through the Pushover MCP."""

    def __init__(self, url: str, token: str | None, client: httpx.AsyncClient):
        self.url, self.token, self.client = url, token, client

    async def send(self, message: str, title: str | None = None) -> bool:
        """Return True only when the MCP confirms delivery; never raises."""
        message = message.strip()
        if len(message) > MAX_MESSAGE:
            message = message[: MAX_MESSAGE - 1] + '…'
        arguments = {'message': message or '(empty answer)'}
        if title:
            arguments['title'] = title[:MAX_TITLE]
        headers = {'Accept': 'application/json, text/event-stream'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        try:
            response = await self.client.post(
                self.url,
                headers=headers,
                json={
                    'jsonrpc': '2.0',
                    'id': 1,
                    'method': 'tools/call',
                    'params': {'name': 'send_notification', 'arguments': arguments},
                },
            )
            response.raise_for_status()
            result = response.json().get('result')
            return isinstance(result, dict) and not result.get('isError')
        except (httpx.HTTPError, ValueError, AttributeError):
            return False
