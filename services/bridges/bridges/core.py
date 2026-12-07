"""Shared bridge code: the ADK client, config helpers, file rules, session counters and the Bridge facade.

ADAPTER CONTRACT -- to add a chat bridge (about 150 lines), create bridges/<name>.py with:

  * a frozen dataclass `Config` with `core: CoreConfig`, `allowed_users: frozenset[str]` and a
    `from_env(env)` classmethod. Build it with `CoreConfig.from_env`, `require` and `parse_allowlist`;
    raise ConfigError for anything missing (fail closed).
  * `async def run(config, bridge: Bridge) -> None` that receives platform messages and, per message:
      1. `bridge.is_allowed(user_id)` -- ignore everyone else (before downloading anything);
      2. `bridge.session_id(prefix, chat_id)` for the session, and a stable per-message request id;
      3. `file_problem(mime, size)` for any file, then `bridge.handle(user_id, session, request, text, media)`;
      4. send `reply_chunks(reply.text, limit)` back, then `deliver_attachments(reply.attachments, ...)`;
      5. `bridge.new_conversation(chat_id)` for the platform's "/new" command.
  * register the module in `bridges/__main__.py`.

Nothing here knows about any chat platform.
"""

import base64
import json
import logging
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 16000
MAX_FILE_BYTES = 10_000_000  # Same limit as ADK's /chat/media route.

REPLY_UNREACHABLE = "I couldn't reach the assistant."
REPLY_BUSY = 'The assistant is busy. Try again in a minute.'
REPLY_CONFIG = 'Bot configuration error.'
REPLY_INTERRUPTED = 'That request was interrupted. Send it again.'
REPLY_INVALID = "I couldn't read that message."
REPLY_TIMEOUT = 'That took too long. It may have partly run, so check before retrying.'
REPLY_FAILED = 'Something went wrong. It may have partly run, so check before retrying.'
REPLY_UNSUPPORTED = "I can't read that kind of file yet."
REPLY_TOO_LARGE = 'That file is over 10 MB. Send a smaller one.'
REPLY_DOWNLOAD_FAILED = "I couldn't download that file. Send it again."
REPLY_ONE_FILE = 'Please send one file at a time.'
REPLY_EMPTY = 'I have no reply for that.'
REPLY_NEW_SESSION = 'Started a new conversation.'

IMAGE_MIME_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp'})
PDF_MIME_TYPE = 'application/pdf'
# CSV and spreadsheets are analysed by the agent's code runner; ADK refuses them when it has none.
DATA_MIME_TYPES = frozenset(
    {
        'text/csv',
        'text/comma-separated-values',
        'application/csv',
        'application/vnd.ms-excel',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    }
)
FILE_MIME_TYPES = IMAGE_MIME_TYPES | {PDF_MIME_TYPE} | DATA_MIME_TYPES


# --- configuration ---------------------------------------------------------------------------


class ConfigError(RuntimeError):
    """Missing or invalid configuration; the bridge must not start."""


@dataclass(frozen=True)
class CoreConfig:
    """Settings every bridge shares."""

    adk_url: str = 'http://agent:8080'
    adk_api_token: str = ''  # optional: empty means no Authorization header is sent
    adk_request_timeout_seconds: float = 300.0
    state_path: str = '/data/state.json'

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> 'CoreConfig':
        try:
            timeout = float(env.get('ADK_REQUEST_TIMEOUT_SECONDS', '300'))
        except ValueError as error:
            raise ConfigError('ADK_REQUEST_TIMEOUT_SECONDS must be a number.') from error
        if timeout <= 0:
            raise ConfigError('ADK_REQUEST_TIMEOUT_SECONDS must be positive.')
        return cls(
            adk_url=(env.get('ADK_URL', '').strip() or 'http://agent:8080').rstrip('/'),
            adk_api_token=env.get('ADK_API_TOKEN', '').strip(),
            adk_request_timeout_seconds=timeout,
            state_path=env.get('BRIDGE_STATE_PATH', '').strip() or '/data/state.json',
        )


def require(env: Mapping[str, str], name: str) -> str:
    """A required, non-empty setting."""
    value = env.get(name, '').strip()
    if not value:
        raise ConfigError(f'{name} is required; refusing to start.')
    return value


def parse_allowlist(env: Mapping[str, str], name: str, check: Callable[[str], bool] = bool) -> frozenset[str]:
    """Comma-separated user ids. Empty is an error: an empty allowlist would otherwise mean nobody or everybody."""
    items = {item.strip() for item in env.get(name, '').split(',') if item.strip()}
    if not items:
        raise ConfigError(f'{name} is empty; refusing to start.')
    if not all(check(item) for item in items):
        raise ConfigError(f'{name} contains an invalid user id.')
    return frozenset(items)


class AdapterConfig(Protocol):
    """What a platform's `Config` must expose so __main__ can build the Bridge."""

    core: CoreConfig
    allowed_users: frozenset[str]


# --- ADK client ------------------------------------------------------------------------------


@dataclass
class Reply:
    """Result of one ADK call. `text` is always safe to show the user."""

    outcome: str  # short label for logs: ok, busy, timeout, ...
    text: str
    attachments: list = field(default_factory=list)


@dataclass(frozen=True)
class Media:
    """One file the user sent along with a message."""

    data: bytes
    mime_type: str


def _error_code(response: httpx.Response) -> str:
    try:
        code = response.json().get('error')
    except (ValueError, AttributeError):
        return ''
    return code if isinstance(code, str) else ''


class AdkClient:
    """POST /chat and /chat/media, mapping every result to a user-facing Reply. Never raises, never retries."""

    def __init__(
        self, url: str, token: str = '', timeout: float = 300.0, transport: httpx.AsyncBaseTransport | None = None
    ):
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        self._http = httpx.AsyncClient(base_url=url, headers=headers, timeout=timeout, transport=transport)

    @classmethod
    def from_config(cls, config: CoreConfig) -> 'AdkClient':
        return cls(config.adk_url, config.adk_api_token, config.adk_request_timeout_seconds)

    async def __aenter__(self) -> 'AdkClient':
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._http.aclose()

    async def ask(self, session_id: str, request_id: str, message: str) -> Reply:
        """A retry would need a new request_id and so repeat side effects; callers must not retry."""
        payload = {'session_id': session_id, 'request_id': request_id, 'message': message[:MAX_MESSAGE_CHARS]}
        return await self._post('/chat', json=payload)

    async def ask_media(self, session_id: str, request_id: str, message: str, media: Media) -> Reply:
        """Same contract as ask, with one image, PDF or data file. The bytes are sent once and never logged."""
        fields = {'session_id': session_id, 'request_id': request_id, 'message': message[:MAX_MESSAGE_CHARS]}
        return await self._post('/chat/media', data=fields, files={'file': ('file', media.data, media.mime_type)})

    async def _post(self, path: str, **kwargs) -> Reply:
        try:
            response = await self._http.post(path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            # The request never reached ADK, so nothing ran.
            logger.warning('adk request failed: %s', type(error).__name__)
            return Reply('unreachable', REPLY_UNREACHABLE)
        except httpx.HTTPError as error:
            # It may have reached ADK and still be running.
            logger.warning('adk request failed: %s', type(error).__name__)
            return Reply('timeout', REPLY_TIMEOUT)

        status = response.status_code
        if status == 200:
            try:
                body = response.json()
                answer = body['answer']
            except (ValueError, KeyError, TypeError):
                return Reply('bad_response', REPLY_UNREACHABLE)
            if not isinstance(answer, str):
                return Reply('bad_response', REPLY_UNREACHABLE)
            attachments = body.get('attachments')
            return Reply('ok', answer, attachments if isinstance(attachments, list) else [])
        if status in (401, 403):
            logger.error('adk rejected the bridge (%s); check ADK_API_TOKEN', status)
            return Reply('unauthorized', REPLY_CONFIG)
        if status == 409:
            return Reply('conflict', REPLY_INTERRUPTED)
        if status == 422:
            return Reply('invalid', REPLY_INVALID)
        if status == 415:
            return Reply('unsupported', REPLY_UNSUPPORTED)
        if status == 503 and 'effects_may_have_occurred' in _error_code(response):
            return Reply('failed_partial', REPLY_FAILED)
        if status in (429, 503):
            return Reply('busy', REPLY_BUSY)
        if status == 504:
            return Reply('timeout', REPLY_TIMEOUT)
        return Reply(f'http_{status}', REPLY_UNREACHABLE)


# --- message and file helpers ----------------------------------------------------------------


def split_message(text: str, limit: int, unit: Callable[[str], int] = lambda char: 1) -> list[str]:
    """Split on paragraph breaks, then line breaks, then at the hard limit. Joining the chunks restores text.

    `unit(char)` is the size of one character; the default counts characters, Telegram counts UTF-16 units.
    """
    chunks = []
    while True:
        used, size = 0, len(text)
        for index, char in enumerate(text):
            used += unit(char)
            if used > limit:
                size = index
                break
        if size == len(text):
            chunks.append(text)
            return chunks
        window = text[:size]
        cut = window.rfind('\n\n')
        if cut > 0:
            cut += 2
        else:
            cut = window.rfind('\n')
            cut = cut + 1 if cut > 0 else size
        chunks.append(text[:cut])
        text = text[cut:]


def reply_chunks(text: str, limit: int, unit: Callable[[str], int] = lambda char: 1) -> list[str]:
    """Non-blank chunks ready to send; an empty answer becomes REPLY_EMPTY."""
    if not text.strip():
        text = REPLY_EMPTY
    return [chunk for chunk in split_message(text, limit, unit) if chunk.strip()]


def file_problem(mime_type: str, size: int | None) -> Reply | None:
    """A ready-made refusal if the file type or declared size is not acceptable, else None."""
    if mime_type not in FILE_MIME_TYPES:
        return Reply('unsupported', REPLY_UNSUPPORTED)
    if size is not None and size > MAX_FILE_BYTES:
        return Reply('too_large', REPLY_TOO_LARGE)
    return None


def default_caption(mime_type: str) -> str:
    """Message text to use when the user sends a file without a caption."""
    if mime_type == PDF_MIME_TYPE:
        return '(pdf)'
    return '(data file)' if mime_type in DATA_MIME_TYPES else '(image)'


@dataclass(frozen=True)
class OutFile:
    """A file the agent produced, decoded and ready to upload."""

    name: str
    data: bytes
    mime_type: str


def decode_attachments(raw: list) -> tuple[list[OutFile], list[str]]:
    """(files, names that could not be decoded). Metadata-only entries from an idempotent replay are skipped."""
    files, failed = [], []
    for item in raw:
        name = item.get('name') if isinstance(item, dict) else None
        try:
            data = base64.b64decode(item.get('data_base64') or '', validate=True)
            if data:
                files.append(OutFile(item['name'], data, item.get('mime_type') or 'application/octet-stream'))
        except (AttributeError, KeyError, TypeError, ValueError):  # bad shape or base64 from the agent
            logger.warning('attachment not decoded: %s', name)
            failed.append(str(name or 'file'))
    return files, failed


async def deliver_attachments(
    raw: list,
    upload: Callable[[OutFile], Awaitable[None]],
    errors: type[Exception] | tuple[type[Exception], ...],
    notify: Callable[[str], Awaitable[None]],
) -> None:
    """Upload each decoded attachment; tell the user (via `notify`) about every file that could not be sent.

    `errors` is the adapter's own exception type(s) for a failed upload.
    """
    files, failed = decode_attachments(raw)
    for file in files:
        try:
            await upload(file)
        except errors as error:
            logger.warning('attachment not delivered: %s (%s)', file.name, error)
            failed.append(file.name)
    if failed:
        await notify('I could not send: ' + ', '.join(failed))


# --- session state ---------------------------------------------------------------------------


class SessionCounters:
    """Per-chat /new counters in a small JSON file, so a fresh conversation survives restarts."""

    def __init__(self, path: str | None = None):
        self._path = path
        self._counts: dict[str, int] = {}
        if path:
            self._load()

    def get(self, chat_id: str) -> int:
        return self._counts.get(chat_id, 0)

    def bump(self, chat_id: str) -> int:
        self._counts[chat_id] = self.get(chat_id) + 1
        self._save()
        return self._counts[chat_id]

    def _load(self) -> None:
        try:
            with open(self._path, encoding='utf-8') as handle:
                raw = json.load(handle)
            self._counts = {str(key): int(count) for key, count in raw.items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as error:
            # Never log the file contents; start from zero and overwrite it on the next /new.
            logger.warning('session state not loaded: %s', type(error).__name__)

    def _save(self) -> None:
        if not self._path:
            return
        try:
            descriptor, temp = tempfile.mkstemp(dir=os.path.dirname(self._path) or '.', prefix='.state-')
            with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
                json.dump(self._counts, handle)
            os.replace(temp, self._path)
        except OSError as error:
            logger.warning('session state not saved: %s', type(error).__name__)


# --- the facade adapters call ----------------------------------------------------------------


class Bridge:
    """Allowlist, session ids and the ADK call: everything an adapter needs besides talking to its platform."""

    def __init__(self, adk: AdkClient, allowed_users: frozenset[str], counters: SessionCounters | None = None):
        self._adk = adk
        self._allowed = allowed_users
        self._counters = counters if counters is not None else SessionCounters()

    def is_allowed(self, user_id: object) -> bool:
        return str(user_id) in self._allowed

    def session_id(self, prefix: str, chat_id: object) -> str:
        """`<prefix>-<chat>`, or `<prefix>-<chat>-<n>` after n uses of /new."""
        count = self._counters.get(str(chat_id))
        return f'{prefix}-{chat_id}' if count == 0 else f'{prefix}-{chat_id}-{count}'

    def new_conversation(self, chat_id: object) -> None:
        self._counters.bump(str(chat_id))

    async def handle(
        self, user_id: object, session_id: str, request_id: str, text: str, media: Media | None = None
    ) -> Reply:
        """Ask ADK on behalf of an allowlisted user. Anyone else gets outcome "ignored" and no text."""
        if not self.is_allowed(user_id):
            logger.info('ignored message from a user not in the allowlist')
            return Reply('ignored', '')
        if media is None:
            return await self._adk.ask(session_id, request_id, text)
        return await self._adk.ask_media(session_id, request_id, text, media)
