"""HTTP API contract tests with a fake store and runtime. No network, no PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from app.api.app import create_app
from app.store import TurnError
from pydantic import SecretStr


class FakeStore:
    """In-memory stand-in for TurnStore with the same receipt semantics."""

    def __init__(self):
        self.rows = {}
        self.held = set()
        self.begin_calls = []
        self.ready_behavior = None  # None=healthy, 'hang', or an exception instance
        self.begin_error = None
        self.finish_error = None

    async def initialize(self):
        pass

    async def close(self):
        pass

    async def ready(self):
        if self.ready_behavior == 'hang':
            await asyncio.Event().wait()
        if self.ready_behavior is not None:
            raise self.ready_behavior

    @asynccontextmanager
    async def session_lock(self, user_id, session_id):
        key = (user_id, session_id)
        if key in self.held:
            raise TurnError('session_busy')
        self.held.add(key)
        try:
            yield
        finally:
            self.held.discard(key)

    async def begin(self, user_id, request_id, session_id, digest):
        self.begin_calls.append((user_id, request_id, session_id, digest))
        if self.begin_error is not None:
            raise self.begin_error
        row = self.rows.get((user_id, request_id))
        if row is None:
            self.rows[(user_id, request_id)] = {
                'session_id': session_id,
                'digest': digest,
                'status': 'running',
                'response': None,
                'http_status': None,
            }
            return None
        if row['digest'] != digest or row['session_id'] != session_id:
            raise TurnError('request_id_conflict')
        if row['status'] == 'running':
            raise TurnError('request_in_progress_or_interrupted')
        return row

    async def finish(self, user_id, request_id, response, http_status):
        if self.finish_error is not None:
            raise self.finish_error
        self.rows[(user_id, request_id)].update(
            response=response, http_status=http_status, status='complete' if http_status == 200 else 'failed'
        )


class FakeMemory:
    def __init__(self):
        self.status_calls = []
        self.status_error = None

    async def initialize(self):
        pass

    async def close(self):
        pass

    async def flush_pending(self):
        return {'status': 'ok'}

    async def status(self, user_id, operation_id):
        self.status_calls.append((user_id, operation_id))
        if self.status_error is not None:
            raise self.status_error
        return {'status': 'queued', 'request_id': operation_id}


class FakeRuntime:
    def __init__(self):
        self.memory = FakeMemory()
        self.turns = []
        self.media_turns = []
        self.error = None

    async def initialize(self):
        pass

    async def close(self):
        pass

    def route_for(self, needed):
        return 'main'

    async def turn(self, session_id, request_id, message, media=None, deliver_files=True, options=None):
        self.turns.append((session_id, request_id, message))
        self.options = options
        if self.error is not None:
            raise self.error
        if media is not None:
            self.media_turns.append(media)
        return {
            'session_id': session_id,
            'request_id': request_id,
            'answer': 'echo:' + message,
            'memory_recall_status': 'ok',
            'memory_retention': [],
        }


class FakeNotifier:
    def __init__(self):
        self.sent = []
        self.event = asyncio.Event()

    async def send(self, message, title=None):
        self.sent.append((message, title))
        self.event.set()
        return True


TRIGGER_TOKEN = 'trigger-token-' + 't' * 32
JSON = {'Content-Type': 'application/json'}
JPEG_BYTES = b'\xff\xd8\xff\xe0' + b'j' * 2000
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'p' * 2000


@asynccontextmanager
async def open_client(app):
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client,
    ):
        yield client


async def make_env(settings, **extra):
    store, runtime, notifier = FakeStore(), FakeRuntime(), FakeNotifier()
    app = create_app(settings=settings.model_copy(update=extra), runtime=runtime, store=store, notifier=notifier)
    return app, store, runtime, notifier


@pytest_asyncio.fixture
async def env(settings):
    """Chat token set, trigger/webhook token unset."""
    app, store, runtime, notifier = await make_env(settings)
    async with open_client(app) as client:
        yield SimpleNamespace(
            client=client,
            store=store,
            runtime=runtime,
            notifier=notifier,
            app=app,
            auth={'Authorization': 'Bearer ' + settings.adk_api_token.get_secret_value()},
        )


@pytest_asyncio.fixture
async def open_env(settings):
    """ADK_API_TOKEN unset: no auth on /chat."""
    app, store, runtime, notifier = await make_env(settings, adk_api_token=None)
    async with open_client(app) as client:
        yield SimpleNamespace(client=client, runtime=runtime)


@pytest_asyncio.fixture
async def tenv(settings):
    app, store, runtime, notifier = await make_env(settings, adk_trigger_api_token=SecretStr(TRIGGER_TOKEN))
    async with open_client(app) as client:
        yield SimpleNamespace(
            client=client,
            store=store,
            runtime=runtime,
            notifier=notifier,
            app=app,
            auth={'X-Gitlab-Token': TRIGGER_TOKEN},
            bearer={'Authorization': 'Bearer ' + TRIGGER_TOKEN},
        )


def body(session='sess-1', request='req-1', message='hello'):
    return {'session_id': session, 'request_id': request, 'message': message}


async def post_media(env, content=JPEG_BYTES, mime='image/jpeg'):
    return await env.client.post(
        '/chat/media',
        data={'session_id': 's', 'request_id': 'r'},
        files={'file': ('f', content, mime)},
        headers=env.auth,
    )


# ------------------------------------------------------------------ /chat auth


async def test_chat_without_token_configured_needs_no_auth(open_env):
    r = await open_env.client.post('/chat', json=body())
    assert r.status_code == 200 and r.json()['answer'] == 'echo:hello'
    assert (await open_env.client.get('/memory/op-1')).status_code == 200


@pytest.mark.parametrize('header', [None, 'Bearer wrong-token', 'Bearer'])
async def test_chat_with_token_configured_rejects_missing_or_wrong_bearer(env, header):
    r = await env.client.post('/chat', json=body(), headers={} if header is None else {'Authorization': header})
    assert r.status_code == 401 and r.json() == {'detail': 'unauthorized'}
    assert env.runtime.turns == []


async def test_chat_happy_path_and_idempotent_replay(env):
    first = await env.client.post('/chat', json=body(), headers=env.auth)
    second = await env.client.post('/chat', json=body(), headers=env.auth)
    assert first.status_code == second.status_code == 200
    assert first.json()['answer'] == 'echo:hello'
    assert second.headers['idempotent-replayed'] == 'true' and second.json() == first.json()
    assert len(env.runtime.turns) == 1


async def test_failed_turn_logs_the_request_id_and_finalizes_the_receipt(env, caplog):
    env.runtime.error = RuntimeError('boom')
    r = await env.client.post('/chat', json=body(message='secret words'), headers=env.auth)
    assert r.status_code == 503 and r.json()['error'] == 'turn_failed_effects_may_have_occurred'
    assert env.store.rows[('owner', 'req-1')]['status'] == 'failed'
    assert 'turn failed request_id=req-1' in caplog.text and 'secret words' not in caplog.text


async def test_body_identity_override_is_rejected(env):
    r = await env.client.post('/chat', json={**body(), 'user_id': 'other'}, headers=env.auth)
    assert r.status_code == 422 and env.runtime.turns == []


# ---------------------------------------------------------------- body limits


@pytest.mark.parametrize('path', ['/chat', '/trigger', '/webhook'])
async def test_json_routes_reject_bodies_over_100_kb(env, path):
    raw = b'{"message":"' + b'a' * 100_001 + b'"}'
    r = await env.client.post(path, content=raw, headers=JSON)
    assert r.status_code == 413 and r.json() == {'error': 'request_too_large'}


async def test_chunked_body_over_limit_is_413(env):
    async def parts():
        yield b'a' * 60_000
        yield b'a' * 60_000

    r = await env.client.post('/chat', content=parts(), headers={**env.auth, **JSON})
    assert r.status_code == 413 and env.runtime.turns == []


async def test_media_route_accepts_bodies_above_json_limit(env):
    r = await post_media(env, JPEG_BYTES + b'j' * 200_000)
    assert r.status_code == 200


# ------------------------------------------------------------------ /chat/media


async def test_media_magic_bytes_accepted_when_matching(env):
    r = await post_media(env, PNG_BYTES, 'image/png')
    assert r.status_code == 200
    assert env.runtime.media_turns[0].mime_type == 'image/png' and env.runtime.turns[0][2] == '(image)'


async def test_media_declared_type_must_match_magic_bytes(env):
    r = await post_media(env, PNG_BYTES, 'image/jpeg')
    assert r.status_code == 415 and r.json() == {'error': 'unsupported_media'}
    assert env.runtime.turns == []


# ---------------------------------------------------------------------- /trigger


async def delivered(env):
    await asyncio.wait_for(env.notifier.event.wait(), 2)
    await asyncio.gather(*env.app.state.trigger_tasks)


async def test_trigger_is_404_without_token_configured(env):
    assert (await env.client.post('/trigger', json={'text': 'hi'}, headers=env.auth)).status_code == 404


async def test_trigger_accepts_x_gitlab_token_and_notifies(tenv):
    r = await tenv.client.post('/trigger', json={'text': 'hello', 'source': 'watch'}, headers=tenv.auth)
    assert r.status_code == 202 and r.json()['status'] == 'accepted'
    await delivered(tenv)
    session_id, request_id, message = tenv.runtime.turns[0]
    assert session_id == 'trigger-' + request_id and message.startswith('hello') and 'source=watch' in message
    assert tenv.notifier.sent[0][0].startswith('echo:hello')


async def test_trigger_session_is_always_prefixed(tenv):
    r = await tenv.client.post('/trigger', json={'text': 'hi', 'session_id': 'mine'}, headers=tenv.bearer)
    assert r.status_code == 202
    await delivered(tenv)
    assert tenv.runtime.turns[0][0] == 'trigger-mine'
    long_id = 'a' * 93
    assert (
        await tenv.client.post('/trigger', json={'text': 'hi', 'session_id': long_id}, headers=tenv.bearer)
    ).status_code == 422


async def test_trigger_accepts_bearer_token(tenv):
    r = await tenv.client.post('/trigger', json={'text': 'hello'}, headers=tenv.bearer)
    assert r.status_code == 202
    await delivered(tenv)


async def test_trigger_rejects_wrong_token(tenv):
    r = await tenv.client.post('/trigger', json={'text': 'hello'}, headers={'X-Gitlab-Token': 'wrong'})
    assert r.status_code == 401 and tenv.runtime.turns == []


# ---------------------------------------------------------------------- /webhook


async def test_webhook_is_404_without_token_configured(env):
    assert (await env.client.post('/webhook', json={'message': 'hi'}, headers=env.auth)).status_code == 404


async def test_webhook_answers_synchronously_with_default_session_and_generated_request_id(tenv):
    r = await tenv.client.post('/webhook', json={'message': 'hi'}, headers=tenv.bearer)
    assert r.status_code == 200
    data = r.json()
    assert data['answer'] == 'echo:hi' and data['session_id'] == 'webhook-' + data['request_id']
    assert len(data['request_id']) == 32 and tenv.runtime.turns[0][:2] == (data['session_id'], data['request_id'])
    assert tenv.notifier.sent == []


async def test_webhook_accepts_x_gitlab_token_and_custom_ids_replay(tenv):
    payload = {'message': 'hi', 'session_id': 'abc', 'request_id': 'req-9'}
    first = await tenv.client.post('/webhook', json=payload, headers=tenv.auth)
    second = await tenv.client.post('/webhook', json=payload, headers=tenv.auth)
    assert first.json()['session_id'] == 'webhook-abc'
    assert second.headers['idempotent-replayed'] == 'true' and len(tenv.runtime.turns) == 1


async def test_webhook_options_reach_the_runtime_and_default_to_a_normal_turn(tenv):
    await tenv.client.post('/webhook', json={'message': 'hi'}, headers=tenv.auth)
    assert (tenv.runtime.options.instructions, tenv.runtime.options.tools, tenv.runtime.options.ephemeral) == (
        None,
        'all',
        False,
    )
    payload = {'message': 'hi', 'instructions': 'Be brief.', 'tools': 'read_only', 'ephemeral': True}
    r = await tenv.client.post('/webhook', json={**payload, 'request_id': 'e1'}, headers=tenv.auth)
    assert r.json()['session_id'].startswith('ephemeral-') and len(r.json()['session_id']) <= 100
    assert tenv.runtime.options.instructions == 'Be brief.' and tenv.runtime.options.ephemeral


async def test_webhook_digest_covers_the_options(tenv):
    first = {'message': 'hi', 'request_id': 'o1', 'instructions': 'A', 'tools': 'read_only', 'ephemeral': True}
    assert (await tenv.client.post('/webhook', json=first, headers=tenv.auth)).status_code == 200
    replay = await tenv.client.post('/webhook', json=first, headers=tenv.auth)
    assert replay.headers['idempotent-replayed'] == 'true' and len(tenv.runtime.turns) == 1
    for change in (
        {'instructions': 'B'},
        {'tools': 'none'},
        {'ephemeral': False},
        {'instructions_mode': 'replace'},
        {'integrations': []},
    ):
        r = await tenv.client.post('/webhook', json={**first, **change}, headers=tenv.auth)
        assert r.status_code == 409 and r.json() == {'error': 'request_id_conflict'}, change


async def test_webhook_scope_options_reach_the_runtime(tenv):
    body = {'message': 'hi', 'instructions': 'A', 'tools': 'read_only', 'instructions_mode': 'replace'}
    r = await tenv.client.post('/webhook', json={**body, 'integrations': ['vikunja', 'vikunja']}, headers=tenv.auth)
    assert r.status_code == 200
    assert (tenv.runtime.options.instructions_mode, tenv.runtime.options.integrations) == ('replace', ('vikunja',))


async def test_webhook_rejects_ephemeral_with_session_id_and_bad_options(tenv):
    for body in (
        {'message': 'x', 'ephemeral': True, 'session_id': 'a'},
        {'message': 'x', 'tools': 'write'},
        {'message': 'x', 'instructions': 'a' * 32001},
        {'message': 'x', 'instructions_mode': 'replace'},
        {'message': 'x', 'instructions': 'A', 'instructions_mode': 'replace'},
        {'message': 'x', 'integrations': ['nope']},
    ):
        assert (await tenv.client.post('/webhook', json=body, headers=tenv.auth)).status_code == 422


async def test_webhook_accepts_x_webhook_token(tenv):
    r = await tenv.client.post('/webhook', json={'message': 'hi'}, headers={'X-Webhook-Token': TRIGGER_TOKEN})
    assert r.status_code == 200


async def test_webhook_rejects_wrong_token_and_chat_token_does_not_work(tenv):
    assert (
        await tenv.client.post('/webhook', json={'message': 'hi'}, headers={'X-Gitlab-Token': 'x'})
    ).status_code == 401
    assert (
        await tenv.client.post('/webhook', json={'message': 'hi'}, headers={'Authorization': 'Bearer nope'})
    ).status_code == 401
    assert tenv.runtime.turns == []


async def test_webhook_validates_body(tenv):
    assert (await tenv.client.post('/webhook', json={'session_id': 'a'}, headers=tenv.auth)).status_code == 422
    assert (
        await tenv.client.post('/webhook', json={'message': 'x', 'session_id': 'a b'}, headers=tenv.auth)
    ).status_code == 422
