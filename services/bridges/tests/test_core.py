import httpx
import pytest
from bridges import slack, telegram
from bridges.core import (
    REPLY_BUSY,
    REPLY_CONFIG,
    REPLY_FAILED,
    REPLY_INTERRUPTED,
    REPLY_TIMEOUT,
    REPLY_UNREACHABLE,
    AdkClient,
    Bridge,
    ConfigError,
    CoreConfig,
    SessionCounters,
    parse_allowlist,
    split_message,
)


def adk_with(handler) -> AdkClient:
    return AdkClient('http://agent:8080', token='secret', transport=httpx.MockTransport(handler))


def test_core_config_defaults_and_token_optional():
    config = CoreConfig.from_env({})
    assert (config.adk_url, config.adk_api_token) == ('http://agent:8080', '')
    assert (config.adk_request_timeout_seconds, config.state_path) == (300.0, '/data/state.json')
    assert CoreConfig.from_env({'BRIDGE_STATE_PATH': '/x/s.json', 'ADK_API_TOKEN': ' t '}).adk_api_token == 't'


def test_platform_tokens_are_required():
    with pytest.raises(ConfigError, match='TELEGRAM_BOT_TOKEN'):
        telegram.Config.from_env({'TELEGRAM_ALLOWED_USERS': '1'})
    base = {'SLACK_ALLOWED_USERS': 'U1', 'SLACK_BOT_TOKEN': 'xoxb-1'}
    with pytest.raises(ConfigError, match='SLACK_APP_TOKEN'):
        slack.Config.from_env(base)
    with pytest.raises(ConfigError, match='SLACK_BOT_TOKEN'):
        slack.Config.from_env({'SLACK_ALLOWED_USERS': 'U1', 'SLACK_APP_TOKEN': 'xapp-1'})


def test_allowlist_must_be_non_empty_and_telegram_numeric():
    with pytest.raises(ConfigError, match='empty'):
        parse_allowlist({'X': ' , '}, 'X')
    with pytest.raises(ConfigError, match='invalid'):
        telegram.Config.from_env({'TELEGRAM_BOT_TOKEN': '1:a', 'TELEGRAM_ALLOWED_USERS': 'abc'})
    config = telegram.Config.from_env({'TELEGRAM_BOT_TOKEN': '1:a', 'TELEGRAM_ALLOWED_USERS': '7, 008'})
    assert config.allowed_users == {'7', '8'}


async def test_adk_ok_sends_bearer_and_payload():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={'answer': 'hi', 'attachments': [{'name': 'a'}]})

    reply = await adk_with(handler).ask('s', 'r', 'hello')
    assert (reply.outcome, reply.text, reply.attachments) == ('ok', 'hi', [{'name': 'a'}])
    assert seen[0].headers['authorization'] == 'Bearer secret'
    assert seen[0].url.path == '/chat'


@pytest.mark.parametrize(
    'status, body, outcome, text',
    [
        (401, {}, 'unauthorized', REPLY_CONFIG),
        (403, {}, 'unauthorized', REPLY_CONFIG),
        (409, {}, 'conflict', REPLY_INTERRUPTED),
        (429, {}, 'busy', REPLY_BUSY),
        (503, {}, 'busy', REPLY_BUSY),
        (503, {'error': 'effects_may_have_occurred'}, 'failed_partial', REPLY_FAILED),
        (504, {}, 'timeout', REPLY_TIMEOUT),
        (500, {}, 'http_500', REPLY_UNREACHABLE),
    ],
)
async def test_adk_status_mapping(status, body, outcome, text):
    reply = await adk_with(lambda request: httpx.Response(status, json=body)).ask('s', 'r', 'm')
    assert (reply.outcome, reply.text) == (outcome, text)


async def test_adk_timeout_and_connect_errors_are_never_retried():
    calls = []

    def timeout(request):
        calls.append(1)
        raise httpx.ReadTimeout('slow')

    assert (await adk_with(timeout).ask('s', 'r', 'm')).outcome == 'timeout'
    assert len(calls) == 1

    def refused(request):
        raise httpx.ConnectError('no')

    assert (await adk_with(refused).ask('s', 'r', 'm')).outcome == 'unreachable'


def test_session_counters_round_trip_and_new_increments(tmp_path):
    path = str(tmp_path / 'state.json')
    counters = SessionCounters(path)
    assert counters.bump('42') == 1 and counters.bump('42') == 2
    assert SessionCounters(path).get('42') == 2
    bridge = Bridge(adk_with(lambda r: httpx.Response(200)), frozenset({'42'}), SessionCounters(path))
    assert bridge.session_id('tg', 42) == 'tg-42-2'
    bridge.new_conversation(42)
    assert bridge.session_id('tg', 42) == 'tg-42-3'
    assert bridge.session_id('tg', 7) == 'tg-7'


def test_split_message_restores_text():
    text = ('para one\n\n' + 'x' * 30 + '\n') * 5
    chunks = split_message(text, 40)
    assert ''.join(chunks) == text and all(len(chunk) <= 40 for chunk in chunks)
