"""User-isolated Hindsight memory with a durable, retryable SQL outbox.

API contract checked against Hindsight v0.10.0 (hindsight-api-slim/hindsight_api/api/http.py and
https://hindsight.vectorize.io/0.10/developer/api/retain . Async operation_id
deduplicates submissions; document_id also scopes retries to the same document.
This is at-least-once delivery, not a distributed exactly-once transaction.
Do not prune upstream operation records while local deliveries are outstanding.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid

import httpx
from sqlalchemy import Column, Float, Integer, MetaData, String, Table, Text, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

_metadata = MetaData()
_MAX_RESPONSE_BYTES = 256 * 1024
_outbox = Table(
    'adk_memory_outbox',
    _metadata,
    Column('id', String(36), primary_key=True),
    Column('bank_id', String(128), nullable=False),
    Column('content', Text, nullable=True),
    Column('content_hash', String(64), nullable=False),
    Column('status', String(16), nullable=False),
    Column('submitted', Integer, nullable=False, default=0),
    Column('attempts', Integer, nullable=False, default=0),
    Column('next_attempt', Float, nullable=False, default=0),
    Column('locked_until', Float, nullable=False, default=0),
    Column('lease', String(36), nullable=True),
    Column('error', String(40), nullable=True),
)

# A backstop, not a promise of general secret detection. The runtime must select
# durable, non-sensitive facts instead of passing raw transcripts or tool output.
_SECRET = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-(?:or-v1-)?[A-Za-z0-9_-]{12,}|'
    r'gh[pousr]_[A-Za-z0-9]{15,}|glpat-[A-Za-z0-9_-]{10,}|AKIA[A-Z0-9]{16})\b|'
    r'\bBearer\s+\S+|(?:password|passwd|api[_ -]?key|access[_ -]?token|'
    r'client[_ -]?secret|secret)\s*(?:is\s+|[:=]\s*)\S+|'
    r'[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@',
    re.IGNORECASE,
)


class _RemoteError(Exception):
    def __init__(self, code: str, retryable: bool = True):
        self.code = code
        self.retryable = retryable


class MemoryService:
    """Bind user_id from server authentication, never from a model tool argument.

    initialize() creates only our outbox table in the agent's own session DB.
    Call flush_pending() periodically; it bounds each batch to 20 deliveries.
    Successfully stored payloads are erased locally, but dedupe receipts remain.
    """

    def __init__(
        self, database_url: str, hindsight_url: str, bank_prefix: str = 'adk-agent', api_key: str | None = None
    ):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}', bank_prefix):
            raise ValueError('invalid memory bank prefix')
        url = httpx.URL(hindsight_url)
        if url.scheme not in ('http', 'https') or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError('invalid memory service URL')
        if database_url.startswith('postgresql://'):
            database_url = database_url.replace('postgresql://', 'postgresql+asyncpg://', 1)
        if database_url.startswith('postgres://'):
            database_url = database_url.replace('postgres://', 'postgresql+asyncpg://', 1)
        pool_options = (
            {'pool_size': 2, 'max_overflow': 0, 'pool_timeout': 5} if database_url.startswith('postgresql+') else {}
        )
        self._engine = create_async_engine(database_url, hide_parameters=True, pool_pre_ping=True, **pool_options)
        if self._engine.dialect.name not in ('postgresql', 'sqlite'):
            raise ValueError('unsupported memory database')
        self._prefix = bank_prefix
        self._http = httpx.AsyncClient(
            base_url=hindsight_url.rstrip('/') + '/',
            timeout=httpx.Timeout(15, connect=3),
            headers={'Accept-Encoding': 'identity', **({'Authorization': f'Bearer {api_key}'} if api_key else {})},
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            follow_redirects=False,
            trust_env=False,
        )

    async def initialize(self) -> None:
        async with self._engine.begin() as connection:
            await connection.run_sync(_metadata.create_all)

    async def close(self) -> None:
        await self._http.aclose()
        await self._engine.dispose()

    def _bank(self, user_id: str) -> str:
        if not isinstance(user_id, str) or not user_id or len(user_id) > 512:
            raise ValueError('invalid authenticated user')
        return self._prefix + '-' + hashlib.sha256(user_id.encode()).hexdigest()

    @staticmethod
    def _valid_text(value: str, limit: int) -> bool:
        return isinstance(value, str) and bool(value.strip()) and len(value) <= limit

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            async with asyncio.timeout(20):
                async with self._http.stream(method, path, **kwargs) as response:
                    if response.status_code >= 400:
                        code = 'hindsight_unavailable' if response.status_code >= 500 else 'hindsight_rejected'
                        raise _RemoteError(code, response.status_code >= 500 or response.status_code in (408, 429))
                    if response.status_code != 200:
                        raise _RemoteError('hindsight_protocol_error')
                    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                        # We request identity encoding. Reject an unsolicited
                        # compressed body before httpx can inflate it in memory.
                        raise _RemoteError('hindsight_protocol_error')
                    size = response.headers.get('content-length')
                    if size is not None and (not size.isdecimal() or int(size) > _MAX_RESPONSE_BYTES):
                        raise _RemoteError('hindsight_response_too_large')
                    # Bound bytes before parsing JSON, including responses sent
                    # without Content-Length.
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise _RemoteError('hindsight_response_too_large')
                        body.extend(chunk)
            payload = httpx.Response(200, content=bytes(body)).json()
            if not isinstance(payload, dict):
                raise _RemoteError('hindsight_protocol_error')
            return payload
        except (httpx.TimeoutException, TimeoutError):
            raise _RemoteError('hindsight_timeout') from None
        except httpx.RequestError:
            raise _RemoteError('hindsight_unavailable') from None
        except (ValueError, UnicodeError, RecursionError):
            raise _RemoteError('hindsight_protocol_error') from None

    async def retain(self, user_id: str, content: str, request_id: str) -> dict:
        """Durably queue a selected fact. The same request_id must mean the same content."""
        bank = self._bank(user_id)
        if not self._valid_text(content, 16000) or not self._valid_text(request_id, 512):
            return {'status': 'rejected', 'error': 'invalid_memory_input'}
        if _SECRET.search(content):
            return {'status': 'rejected', 'error': 'sensitive_content'}
        operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, bank + ':' + request_id))
        digest = hashlib.sha256(content.encode()).hexdigest()
        insert = pg_insert if self._engine.dialect.name == 'postgresql' else sqlite_insert
        try:
            async with self._engine.begin() as connection:
                await connection.execute(
                    insert(_outbox)
                    .values(
                        id=operation_id,
                        bank_id=bank,
                        content=content,
                        content_hash=digest,
                        status='queued',
                        submitted=0,
                        attempts=0,
                        next_attempt=0,
                        locked_until=0,
                    )
                    .on_conflict_do_nothing(index_elements=['id'])
                )
                row = (await connection.execute(select(_outbox).where(_outbox.c.id == operation_id))).mappings().one()
            if row['content_hash'] != digest:
                return {'status': 'rejected', 'error': 'request_id_conflict'}
            if row['status'] == 'queued':
                await self._deliver(operation_id)
            return await self._receipt(operation_id)
        except SQLAlchemyError:
            # Never claim queued if the durable commit was not confirmed.
            return {'status': 'unavailable', 'error': 'memory_database_unavailable'}

    async def _receipt(self, operation_id: str) -> dict:
        async with self._engine.connect() as connection:
            row = (await connection.execute(select(_outbox).where(_outbox.c.id == operation_id))).mappings().one()
        result = {'status': row['status'], 'request_id': operation_id}
        if row['error']:
            result['error'] = row['error']
        return result

    async def status(self, user_id: str, operation_id: str) -> dict:
        """Read a receipt using the opaque request_id returned by retain().

        This does not bypass the retry schedule or trigger a remote call; the
        background flush worker advances pending operations.
        """
        bank = self._bank(user_id)
        try:
            operation_id = str(uuid.UUID(operation_id))
        except (ValueError, AttributeError, TypeError):
            return {'status': 'rejected', 'error': 'invalid_memory_request_id'}
        try:
            async with self._engine.connect() as connection:
                row = (
                    (
                        await connection.execute(
                            select(_outbox).where(
                                _outbox.c.id == operation_id,
                                _outbox.c.bank_id == bank,
                            )
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
            if row is None:
                return {'status': 'not_found'}
            result = {'status': row['status'], 'request_id': operation_id}
            if row['error']:
                result['error'] = row['error']
            return result
        except SQLAlchemyError:
            return {'status': 'unavailable', 'error': 'memory_database_unavailable'}

    async def _deliver(self, operation_id: str) -> None:
        now, lease = time.time(), str(uuid.uuid4())
        async with self._engine.begin() as connection:
            claim = await connection.execute(
                update(_outbox)
                .where(
                    _outbox.c.id == operation_id,
                    _outbox.c.status == 'queued',
                    _outbox.c.locked_until <= now,
                    _outbox.c.next_attempt <= now,
                )
                .values(lease=lease, locked_until=now + 90)
            )
            if not claim.rowcount:
                return
            row = (await connection.execute(select(_outbox).where(_outbox.c.id == operation_id))).mappings().one()
        status, submitted, error = 'queued', row['submitted'], None
        try:
            path = 'v1/default/banks/' + row['bank_id']
            if not submitted:
                result = await self._request(
                    'POST',
                    path + '/memories',
                    json={
                        'items': [{'content': row['content'], 'document_id': operation_id}],
                        'async': True,
                        'operation_id': operation_id,
                    },
                )
                if (
                    result.get('success') is not True
                    or result.get('async') is not True
                    or result.get('operation_id') != operation_id
                ):
                    raise _RemoteError('hindsight_protocol_error')
                submitted = 1
            result = await self._request('GET', path + '/operations/' + operation_id)
            if result.get('operation_id') != operation_id:
                raise _RemoteError('hindsight_protocol_error')
            remote_status = result.get('status')
            if remote_status == 'completed':
                status = 'stored'
            elif remote_status in ('failed', 'cancelled'):
                status, error = 'failed', 'hindsight_operation_failed'
            elif remote_status == 'not_found':
                # An acknowledged operation disappeared. Do not silently create
                # another extraction (e.g. after upstream operator deletion).
                status, error = 'failed', 'hindsight_operation_missing'
            elif remote_status not in ('pending', 'processing'):
                raise _RemoteError('hindsight_protocol_error')
        except _RemoteError as exc:
            error = exc.code
            if not exc.retryable:
                status = 'failed'
        finally:
            # Cancellation leaves the lease to expire, so another process can
            # recover safely using the same upstream operation and document IDs.
            if not asyncio.current_task().cancelling():
                attempts = row['attempts'] + 1
                delay = min(300, 2 ** min(attempts, 8)) if error else 15
                async with self._engine.begin() as connection:
                    await connection.execute(
                        update(_outbox)
                        .where(
                            _outbox.c.id == operation_id,
                            _outbox.c.lease == lease,
                        )
                        .values(
                            status=status,
                            submitted=submitted,
                            attempts=attempts,
                            error=error,
                            next_attempt=time.time() + delay,
                            locked_until=0,
                            lease=None,
                            content=None if status == 'stored' else row['content'],
                        )
                    )

    async def flush_pending(self) -> dict:
        """Retry a bounded batch; safe across processes and service restarts."""
        try:
            async with self._engine.connect() as connection:
                ids = (
                    (
                        await connection.execute(
                            select(_outbox.c.id)
                            .where(
                                _outbox.c.status == 'queued',
                                _outbox.c.next_attempt <= time.time(),
                                _outbox.c.locked_until <= time.time(),
                            )
                            .order_by(_outbox.c.next_attempt, _outbox.c.id)
                            .limit(20)
                        )
                    )
                    .scalars()
                    .all()
                )
            for operation_id in ids:
                await self._deliver(operation_id)
            return {'status': 'ok', 'processed': len(ids)}
        except SQLAlchemyError:
            return {'status': 'unavailable', 'error': 'memory_database_unavailable'}

    async def recall(self, user_id: str, query: str) -> dict:
        """A successful empty result is explicitly different from retrieval failure."""
        bank = self._bank(user_id)
        if not self._valid_text(query, 4000):
            return {'status': 'rejected', 'error': 'invalid_memory_query'}
        try:
            result = await self._request(
                'POST',
                'v1/default/banks/' + bank + '/memories/recall',
                json={'query': query, 'budget': 'low', 'max_tokens': 2048},
            )
            items = result.get('results')
            if not isinstance(items, list) or any(
                not isinstance(item, dict) or not isinstance(item.get('text'), str) for item in items
            ):
                raise _RemoteError('hindsight_protocol_error')
            return {'status': 'ok', 'results': [{'text': item['text'][:12000]} for item in items[:30]]}
        except _RemoteError as exc:
            return {'status': 'unavailable', 'error': exc.code}

    async def reflect(self, user_id: str, query: str) -> dict:
        bank = self._bank(user_id)
        if not self._valid_text(query, 4000):
            return {'status': 'rejected', 'error': 'invalid_memory_query'}
        try:
            result = await self._request(
                'POST',
                'v1/default/banks/' + bank + '/reflect',
                json={'query': query, 'budget': 'low', 'max_tokens': 1024},
            )
            if not isinstance(result.get('text'), str) or not result['text'].strip():
                raise _RemoteError('hindsight_protocol_error')
            return {'status': 'ok', 'text': result['text'][:16000]}
        except _RemoteError as exc:
            return {'status': 'unavailable', 'error': exc.code}
