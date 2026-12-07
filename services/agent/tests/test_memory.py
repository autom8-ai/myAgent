"""Protocol/outbox behavior with mocked Hindsight and SQLite, not PostgreSQL proof."""

import json
import uuid

import httpx
import pytest
import pytest_asyncio
from app.memory import MemoryService, _outbox
from sqlalchemy import select, update


@pytest_asyncio.fixture
async def memory(tmp_path):
    service = MemoryService(f'sqlite+aiosqlite:///{tmp_path / "memory.db"}', 'http://memory.invalid')
    await service.initialize()
    yield service
    await service.close()


async def mock_remote(service, handler):
    await service._http.aclose()
    service._http = httpx.AsyncClient(base_url='http://memory.invalid/', transport=httpx.MockTransport(handler))


async def make_due(service):
    async with service._engine.begin() as connection:
        await connection.execute(update(_outbox).values(next_attempt=0, locked_until=0))


def accepted(request):
    body = json.loads(request.content)
    assert body['async'] is True
    assert str(uuid.UUID(body['operation_id'])) == body['operation_id']
    assert body['items'][0]['document_id'] == body['operation_id']
    return httpx.Response(200, json={'success': True, 'async': True, 'operation_id': body['operation_id']})


def operation(request, status):
    return httpx.Response(200, json={'operation_id': request.url.path.rsplit('/', 1)[-1], 'status': status})


@pytest.mark.asyncio
async def test_retain_contract_poll_and_erase_content(memory):
    requests = []
    remote_status = 'pending'

    def handler(request):
        requests.append(request)
        return accepted(request) if request.method == 'POST' else operation(request, remote_status)

    await mock_remote(memory, handler)
    queued = await memory.retain('alice', 'Prefers short answers.', 'request-1')
    assert queued['status'] == 'queued'
    assert await memory.status('alice', queued['request_id']) == queued
    assert len(requests) == 2
    remote_status = 'completed'
    await make_due(memory)
    assert await memory.flush_pending() == {'status': 'ok', 'processed': 1}
    assert [request.method for request in requests] == ['POST', 'GET', 'GET']
    assert (await memory.status('alice', queued['request_id']))['status'] == 'stored'
    async with memory._engine.connect() as connection:
        assert (await connection.execute(select(_outbox.c.content))).scalar_one() is None
    # Durable receipt survives payload erasure and duplicate retries.
    assert (await memory.retain('alice', 'Prefers short answers.', 'request-1'))['status'] == 'stored'
    assert len(requests) == 3
    assert await memory.retain('alice', 'Prefers long answers.', 'request-1') == {
        'status': 'rejected',
        'error': 'request_id_conflict',
    }


@pytest.mark.asyncio
async def test_bank_user_isolation_and_receipt_authorization(memory):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith('/memories/recall'):
            return httpx.Response(200, json={'results': []})
        if request.url.path.endswith('/reflect'):
            return httpx.Response(200, json={'text': 'No remembered details.'})
        return accepted(request) if request.method == 'POST' else operation(request, 'completed')

    await mock_remote(memory, handler)
    alice = await memory.retain('alice/../../bob', 'Uses metric units.', 'same-id')
    bob = await memory.retain('bob', 'Uses metric units.', 'same-id')
    assert alice['request_id'] != bob['request_id']
    assert memory._bank('alice/../../bob') != memory._bank('bob')
    assert '/..' not in paths[0]
    assert await memory.status('bob', alice['request_id']) == {'status': 'not_found'}
    assert await memory.status('alice/../../bob', bob['request_id']) == {'status': 'not_found'}
    assert (await memory.recall('bob', 'preferences'))['status'] == 'ok'
    assert (await memory.reflect('bob', 'preferences'))['status'] == 'ok'
    assert all(memory._bank('bob') in path for path in paths[2:])
    assert await memory.status('bob', '../bad') == {'status': 'rejected', 'error': 'invalid_memory_request_id'}


@pytest.mark.parametrize(
    'secret',
    [
        'Bearer dummy_token',
        'password: dummy',
        'api_key=dummy',
        'access token is dummy',
        'sk-or-v1-abcdefghijklmnop',
        'glpat-abcdefghijklmnop',
        'https://dummy:dummy@example.test',
        '-----BEGIN PRIVATE KEY-----',
    ],
)
@pytest.mark.asyncio
async def test_secret_guard_does_not_queue_or_send(memory, secret):
    def unexpected(request):
        pytest.fail('sensitive content must not leave the process')

    await mock_remote(memory, unexpected)
    assert await memory.retain('alice', secret, 'secret-request') == {
        'status': 'rejected',
        'error': 'sensitive_content',
    }
    async with memory._engine.connect() as connection:
        assert (await connection.execute(select(_outbox))).all() == []


class ChunkedBody(httpx.AsyncByteStream):
    def __init__(self):
        self.sent = 0
        self.closed = False

    async def __aiter__(self):
        for _ in range(1000):
            self.sent += 1
            yield b'x' * 8192

    async def aclose(self):
        self.closed = True
