"""PostgreSQL turn receipts and cross-process session exclusion.

A receipt is written before model/tool execution. An interrupted running receipt
is deliberately never replayed: the caller must inspect effects before a new ID.
"""

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import Column, Integer, MetaData, String, Table, Text, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import create_async_engine

metadata = MetaData()
receipts = Table(
    'adk_turn_receipts',
    metadata,
    Column('user_id', String(100), primary_key=True),
    Column('request_id', String(100), primary_key=True),
    Column('session_id', String(100), nullable=False),
    Column('digest', String(64), nullable=False),
    Column('status', String(16), nullable=False),
    Column('response', Text),
    Column('http_status', Integer),
)


class TurnError(Exception):
    """A turn that cannot run or replay: `code` is the public error code, `status` the HTTP status."""

    def __init__(self, code: str, status: int = 409):
        self.code, self.status = code, status


class TurnStore:
    def __init__(self, url: str):
        self.engine = create_async_engine(
            url, hide_parameters=True, pool_pre_ping=True, pool_size=5, max_overflow=0, pool_timeout=5
        )

    async def initialize(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(metadata.create_all)

    async def close(self) -> None:
        await self.engine.dispose()

    async def ready(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(text('SELECT 1'))

    @asynccontextmanager
    async def session_lock(self, user_id: str, session_id: str) -> AsyncIterator[None]:
        key = int.from_bytes(hashlib.sha256((user_id + ':' + session_id).encode()).digest()[:8], 'big', signed=True)
        async with self.engine.connect() as conn:
            locked = await conn.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': key})
            if not locked:
                raise TurnError('session_busy')
            try:
                yield
            finally:
                try:
                    await conn.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': key})
                    await conn.commit()
                except BaseException:
                    # Never put a connection retaining a session lock back in pool.
                    await conn.invalidate()
                    raise

    async def begin(self, user_id: str, request_id: str, session_id: str, digest: str | None):
        async with self.engine.begin() as conn:
            result = await conn.execute(
                pg_insert(receipts)
                .values(user_id=user_id, request_id=request_id, session_id=session_id, digest=digest, status='running')
                .on_conflict_do_nothing()
            )
            row = (
                (
                    await conn.execute(
                        select(receipts).where(receipts.c.user_id == user_id, receipts.c.request_id == request_id)
                    )
                )
                .mappings()
                .one()
            )
        if row['digest'] != digest or row['session_id'] != session_id:
            raise TurnError('request_id_conflict')
        if result.rowcount:
            return None
        if row['status'] == 'running':
            raise TurnError('request_in_progress_or_interrupted')
        return row

    async def finish(self, user_id: str, request_id: str, response: str, http_status: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                update(receipts)
                .where(receipts.c.user_id == user_id, receipts.c.request_id == request_id)
                .values(
                    response=response, http_status=http_status, status='complete' if http_status == 200 else 'failed'
                )
            )
