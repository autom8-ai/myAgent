import httpx
from bridges import slack, telegram
from bridges.core import AdkClient, Bridge, SessionCounters


def make_bridge(allowed: set[str], answer: str = 'pong', tmp_path=None):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={'answer': answer})

    adk = AdkClient('http://agent:8080', transport=httpx.MockTransport(handler))
    return Bridge(adk, frozenset(allowed), SessionCounters()), requests


class FakeTelegramApi:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))

    async def send_typing(self, chat_id):
        pass


def tg_update(sender: int, text: str, update_id: int = 5, chat_type: str = 'private') -> dict:
    return {
        'update_id': update_id,
        'message': {'text': text, 'from': {'id': sender}, 'chat': {'id': sender, 'type': chat_type}},
    }


async def test_telegram_text_happy_path():
    bridge, requests = make_bridge({'7'})
    api = FakeTelegramApi()
    await telegram.TelegramBot(bridge, api).handle_update(tg_update(7, 'ping'))
    assert api.sent == [(7, 'pong')]
    assert b'"session_id":"tg-7"' in requests[0].content.replace(b' ', b'')
    assert b'tg-5' in requests[0].content


async def test_telegram_rejects_users_outside_the_allowlist():
    bridge, requests = make_bridge({'7'})
    api = FakeTelegramApi()
    await telegram.TelegramBot(bridge, api).handle_update(tg_update(99, 'ping'))
    assert api.sent == [] and requests == []


class FakeSlack:
    def __init__(self):
        self.posted: list[tuple[str, str, str | None]] = []

    async def post_message(self, channel, text, thread_ts=None, markdown=False):
        self.posted.append((channel, text, thread_ts))


async def test_slack_dm_happy_path_and_allowlist():
    bridge, requests = make_bridge({'U1'})
    bot, fake = slack.SlackBot(bridge, 'UBOT'), FakeSlack()
    event = {'channel_type': 'im', 'channel': 'D1', 'user': 'U1', 'ts': '1.5', 'text': 'ping'}
    assert await bot.handle_message(event, fake) == 'ok'
    assert fake.posted == [('D1', 'pong', None)]
    assert b'slack-D1' in requests[0].content and b'slack-1-5' in requests[0].content

    assert await bot.handle_message({**event, 'user': 'U2'}, fake) == 'ignored'
    assert len(requests) == 1


async def test_slack_refuses_to_send_token_to_non_slack_hosts():
    seen = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
    client = slack.SlackClient(object(), http, 'xoxb-secret')
    for url in (
        'https://evil.example/f',
        'http://files.slack.com/f',
        'https://slack.com.evil.example/f',
        'https://notslack.com/f',
    ):
        try:
            await client.download_file(url)
        except slack.SlackError:
            continue
        raise AssertionError(f'downloaded {url}')
    assert seen == []
    await client.download_file('https://files.slack.com/f')
    assert seen[0].headers['authorization'] == 'Bearer xoxb-secret'
    await client.download_file('https://slack.com/f')
    assert len(seen) == 2
