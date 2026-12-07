"""TurnStore receipts and session locks against a real PostgreSQL.

Needs ADK_TEST_DATABASE_URL (postgresql+asyncpg://...) pointing at a disposable
test database; skipped otherwise. Tests use unique user ids and delete only their
own rows, so they never touch other data.
"""

import os
import uuid

import pytest
import pytest_asyncio
from app.store import TurnError, TurnStore, receipts
from sqlalchemy import delete

URL = os.environ.get('ADK_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='ADK_TEST_DATABASE_URL not set')


@pytest_asyncio.fixture
async def store():
    s = TurnStore(URL)
    await s.initialize()
    users: list[str] = []
    s.users = users
    try:
        yield s
    finally:
        async with s.engine.begin() as conn:
            for user in users:
                await conn.execute(delete(receipts).where(receipts.c.user_id == user))
        await s.close()


def new_user(store) -> str:
    user = 'u-' + uuid.uuid4().hex
    store.users.append(user)
    return user


async def test_ready(store):
    await store.ready()


async def test_begin_new_request_creates_running_receipt(store):
    user, req = new_user(store), 'r-' + uuid.uuid4().hex
    assert await store.begin(user, req, 's1', 'd1') is None  # None means "execute this turn"
    # A second begin must not replay or re-execute a running receipt.
    with pytest.raises(TurnError) as exc:
        await store.begin(user, req, 's1', 'd1')
    assert exc.value.code == 'request_in_progress_or_interrupted'


async def test_complete_then_begin_replays_stored_answer(store):
    user, req = new_user(store), 'r-' + uuid.uuid4().hex
    assert await store.begin(user, req, 's1', 'd1') is None
    await store.finish(user, req, 'hello', 200)
    row = await store.begin(user, req, 's1', 'd1')
    assert row is not None
    assert row['status'] == 'complete'
    assert row['response'] == 'hello'
    assert row['http_status'] == 200


async def test_same_request_id_different_digest_or_session_is_rejected(store):
    user, req = new_user(store), 'r-' + uuid.uuid4().hex
    assert await store.begin(user, req, 's1', 'd1') is None
    for session, digest in (('s1', 'other'), ('s2', 'd1')):
        with pytest.raises(TurnError) as exc:
            await store.begin(user, req, session, digest)
        assert exc.value.code == 'request_id_conflict'
    await store.finish(user, req, 'ok', 200)
    with pytest.raises(TurnError) as exc:  # still rejected after completion
        await store.begin(user, req, 's1', 'other')
    assert exc.value.code == 'request_id_conflict'


async def test_request_ids_are_scoped_per_user(store):
    alice, bob, req = new_user(store), new_user(store), 'r-' + uuid.uuid4().hex
    assert await store.begin(alice, req, 's1', 'd1') is None
    assert await store.begin(bob, req, 's1', 'd2') is None


async def test_non_200_finish_marks_failed_and_is_replayed(store):
    user, req = new_user(store), 'r-' + uuid.uuid4().hex
    assert await store.begin(user, req, 's1', 'd1') is None
    await store.finish(user, req, 'boom', 502)
    row = await store.begin(user, req, 's1', 'd1')
    assert row['status'] == 'failed'
    assert row['response'] == 'boom'
    assert row['http_status'] == 502


async def test_session_lock_excludes_same_session_only(store):
    user = new_user(store)
    sid = 's-' + uuid.uuid4().hex
    async with store.session_lock(user, sid):
        with pytest.raises(TurnError) as exc:
            async with store.session_lock(user, sid):
                pytest.fail('second holder must not acquire')
        assert exc.value.code == 'session_busy'
        async with store.session_lock(user, 'other-' + sid):  # different session is free
            pass
        async with store.session_lock('other-' + user, sid):  # different user is free
            pass
    async with store.session_lock(user, sid):  # released: acquirable again
        pass


async def test_session_lock_released_when_body_raises(store):
    user, sid = new_user(store), 's-' + uuid.uuid4().hex
    with pytest.raises(RuntimeError):
        async with store.session_lock(user, sid):
            raise RuntimeError('turn failed')
    async with store.session_lock(user, sid):
        pass
