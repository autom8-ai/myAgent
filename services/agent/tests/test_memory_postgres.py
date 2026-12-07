"""Memory outbox on a real PostgreSQL with Hindsight mocked.

Needs ADK_TEST_DATABASE_URL (postgresql+asyncpg://...); skipped otherwise. Each
test uses a unique bank prefix and removes only its own outbox rows.
"""

import asyncio
import json
import os
import uuid

import httpx
import pytest
import pytest_asyncio
from app.memory import MemoryService, _outbox
from sqlalchemy import delete, select, update

URL = os.environ.get('ADK_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='ADK_TEST_DATABASE_URL not set')


@pytest_asyncio.fixture
async def services():
    prefix = 'adk-test-' + uuid.uuid4().hex[:20]
    pair = [MemoryService(URL, 'http://memory.invalid', prefix) for _ in range(2)]
    try:
        for s in pair:
            await s.initialize()
        yield pair
    finally:
        async with pair[0]._engine.begin() as conn:
            await conn.execute(delete(_outbox).where(_outbox.c.bank_id.like(prefix + '-%')))
        for s in pair:
            await s.close()


async def mock_remote(service, handler):
    await service._http.aclose()
    service._http = httpx.AsyncClient(base_url='http://memory.invalid/', transport=httpx.MockTransport(handler))


def accepted(request):
    body = json.loads(request.content)
    return httpx.Response(200, json={'success': True, 'async': True, 'operation_id': body['operation_id']})


def completed(request):
    return httpx.Response(200, json={'operation_id': request.url.path.rsplit('/', 1)[-1], 'status': 'completed'})


async def make_due(service):
    async with service._engine.begin() as conn:
        await conn.execute(
            update(_outbox).where(_outbox.c.bank_id.like(service._prefix + '-%')).values(next_attempt=0, locked_until=0)
        )


async def test_enqueue_deliver_and_mark_stored(services):
    svc, _ = services
    await mock_remote(svc, lambda r: accepted(r) if r.method == 'POST' else completed(r))
    receipt = await svc.retain('alice', 'Uses metric units.', 'pg-happy')
    assert receipt['status'] == 'stored'
    assert (await svc.status('alice', receipt['request_id']))['status'] == 'stored'
    assert await svc.status('bob', receipt['request_id']) == {'status': 'not_found'}
    async with svc._engine.connect() as conn:
        row = (await conn.execute(select(_outbox).where(_outbox.c.id == receipt['request_id']))).mappings().one()
    assert row['content'] is None  # payload erased once stored
    assert row['attempts'] == 1


async def test_lost_ack_is_retried_by_another_process_with_same_payload(services):
    first, second = services
    submissions = []

    def timeout_after_accept(request):
        submissions.append(json.loads(request.content))
        raise httpx.ReadTimeout('ack lost', request=request)

    await mock_remote(first, timeout_after_accept)
    receipt = await first.retain('alice', 'Uses metric units.', 'pg-restart')
    assert receipt['status'] == 'queued'
    await first.close()

    def retry(request):
        if request.method == 'POST':
            submissions.append(json.loads(request.content))
            return accepted(request)
        return completed(request)

    await mock_remote(second, retry)
    await make_due(second)
    assert await second.flush_pending() == {'status': 'ok', 'processed': 1}
    assert submissions[0] == submissions[1]
    assert (await second.status('alice', receipt['request_id']))['status'] == 'stored'


async def test_claimed_row_is_not_claimed_twice_concurrently(services):
    first, second = services
    entered, release = asyncio.Event(), asyncio.Event()
    posts = []

    async def handler(request):
        if request.method == 'POST':
            posts.append(request)
            entered.set()
            await release.wait()
            return accepted(request)
        return completed(request)

    await mock_remote(first, handler)
    await mock_remote(second, handler)
    task = asyncio.create_task(first.retain('alice', 'Uses metric units.', 'pg-concurrent'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # Same request_id from another process: deduped, and the held lease blocks a second claim.
        assert (await second.retain('alice', 'Uses metric units.', 'pg-concurrent'))['status'] == 'queued'
        assert await second.flush_pending() == {'status': 'ok', 'processed': 0}
        assert await second.retain('alice', 'Uses imperial units.', 'pg-concurrent') == {
            'status': 'rejected',
            'error': 'request_id_conflict',
        }
        assert len(posts) == 1
        release.set()
        assert (await task)['status'] == 'stored'
    finally:
        release.set()
        await task
