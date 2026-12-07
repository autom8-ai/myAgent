import httpx
from app.notify import MAX_MESSAGE, Notifier


def notifier(handler, token='mcp-token'):
    return Notifier('http://pushover.invalid/mcp', token, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_send_calls_send_notification_tool_with_bearer():
    seen = {}

    def handler(request):
        seen['auth'], seen['body'] = request.headers['authorization'], request.read()
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'isError': False, 'content': []}})

    assert await notifier(handler).send('hello', 'ADK') is True
    assert seen['auth'] == 'Bearer mcp-token'
    assert b'"send_notification"' in seen['body'] and b'"hello"' in seen['body']


async def test_send_truncates_long_messages():
    seen = {}

    def handler(request):
        seen['body'] = request.read()
        return httpx.Response(200, json={'result': {}})

    assert await notifier(handler).send('x' * 5000) is True
    import json

    assert len(json.loads(seen['body'])['params']['arguments']['message']) == MAX_MESSAGE


async def test_send_reports_failure_without_raising():
    assert await notifier(lambda r: httpx.Response(500)).send('x') is False
    assert await notifier(lambda r: httpx.Response(200, json={'result': {'isError': True}})).send('x') is False
    assert await notifier(lambda r: httpx.Response(200, text='not json')).send('x') is False

    def refuse(request):
        raise httpx.ConnectError('down')

    assert await notifier(refuse).send('x') is False
