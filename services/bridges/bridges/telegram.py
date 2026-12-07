"""Telegram adapter: long-polling, private chats only, allowlisted users only."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from bridges.core import (
    REPLY_DOWNLOAD_FAILED,
    REPLY_NEW_SESSION,
    REPLY_ONE_FILE,
    REPLY_UNSUPPORTED,
    Bridge,
    CoreConfig,
    Media,
    Reply,
    default_caption,
    deliver_attachments,
    file_problem,
    parse_allowlist,
    reply_chunks,
    require,
)

logger = logging.getLogger(__name__)

API_BASE = 'https://api.telegram.org'
POLL_TIMEOUT_SECONDS = 30
LIMIT_UNITS = 4096  # Telegram counts UTF-16 code units
TYPING_INTERVAL_SECONDS = 4
RETRY_DELAY_SECONDS = 5
ALBUM_REMEMBERED = 200  # Album ids kept so each album gets one notice.
GREETING = "Hi. Send me a message and I'll reply. Use /new to start a fresh conversation."
COMMANDS = [
    {'command': 'new', 'description': 'Start a new conversation'},
    {'command': 'start', 'description': 'Show the greeting'},
]


@dataclass(frozen=True)
class Config:
    core: CoreConfig
    bot_token: str
    allowed_users: frozenset[str]

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> 'Config':
        users = parse_allowlist(env, 'TELEGRAM_ALLOWED_USERS', check=lambda item: item.lstrip('-').isdigit())
        users = frozenset(str(int(user)) for user in users)  # "007" must match sender id 7
        return cls(CoreConfig.from_env(env), require(env, 'TELEGRAM_BOT_TOKEN'), users)


def _utf16_units(char: str) -> int:
    return 2 if ord(char) > 0xFFFF else 1


class TelegramError(RuntimeError):
    pass


class TelegramApi:
    """Minimal Bot API client. Errors never include the request URL, which contains the bot token."""

    def __init__(self, client: httpx.AsyncClient, token: str, base_url: str = API_BASE):
        self._client = client
        self._base = f'{base_url}/bot{token}'
        self._file_base = f'{base_url}/file/bot{token}'

    async def _call(self, method: str, payload: dict, timeout: float | None = None) -> object:
        try:
            response = await self._client.post(f'{self._base}/{method}', json=payload, timeout=timeout)
        except httpx.HTTPError as error:
            raise TelegramError(f'{method} transport error: {type(error).__name__}') from None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code != 200 or not isinstance(body, dict) or not body.get('ok'):
            code = body.get('error_code', response.status_code) if isinstance(body, dict) else response.status_code
            raise TelegramError(f'{method} failed with {code}')
        return body.get('result')

    async def get_updates(self, offset: int | None) -> list[dict]:
        payload: dict = {'timeout': POLL_TIMEOUT_SECONDS, 'allowed_updates': ['message']}
        if offset is not None:
            payload['offset'] = offset
        # The HTTP timeout must exceed Telegram's long-poll timeout.
        result = await self._call('getUpdates', payload, timeout=POLL_TIMEOUT_SECONDS + 10)
        return result if isinstance(result, list) else []

    async def send_message(self, chat_id: int, text: str) -> None:
        # No parse_mode: model output is sent as plain text.
        await self._call('sendMessage', {'chat_id': chat_id, 'text': text})

    async def send_document(self, chat_id: int, filename: str, data: bytes, mime_type: str) -> None:
        try:
            response = await self._client.post(
                f'{self._base}/sendDocument',
                data={'chat_id': str(chat_id)},
                files={'document': (filename, data, mime_type)},
                timeout=60,
            )
        except httpx.HTTPError as error:
            raise TelegramError(f'sendDocument transport error: {type(error).__name__}') from None
        if response.status_code != 200:
            raise TelegramError(f'sendDocument failed with {response.status_code}')

    async def set_my_commands(self, commands: list[dict]) -> None:
        await self._call('setMyCommands', {'commands': commands})

    async def send_typing(self, chat_id: int) -> None:
        await self._call('sendChatAction', {'chat_id': chat_id, 'action': 'typing'})

    async def get_file_path(self, file_id: str) -> str:
        result = await self._call('getFile', {'file_id': file_id})
        file_path = result.get('file_path') if isinstance(result, dict) else None
        if not isinstance(file_path, str) or not file_path:
            raise TelegramError('getFile returned no file_path')
        return file_path

    async def download_file(self, file_path: str) -> bytes:
        try:
            response = await self._client.get(f'{self._file_base}/{file_path}')
        except httpx.HTTPError as error:
            raise TelegramError(f'download transport error: {type(error).__name__}') from None
        if response.status_code != 200:
            raise TelegramError(f'download failed with {response.status_code}')
        return response.content


def _file_ref(message: dict) -> tuple[str, int | None, str] | None:
    """(file_id, file_size, mime_type) for a photo or a document, else None."""
    photos = message.get('photo')
    if isinstance(photos, list) and photos:
        # The largest size is the one with the most pixels.
        largest = max(
            (p for p in photos if isinstance(p, dict)),
            key=lambda p: (p.get('width') or 0) * (p.get('height') or 0),
            default={},
        )
        if isinstance(largest.get('file_id'), str):
            return largest['file_id'], largest.get('file_size'), 'image/jpeg'
        return None
    document = message.get('document')
    if (
        isinstance(document, dict)
        and isinstance(document.get('file_id'), str)
        and isinstance(document.get('mime_type'), str)
    ):
        return document['file_id'], document.get('file_size'), document['mime_type']
    return None


class TelegramBot:
    def __init__(self, bridge: Bridge, api: TelegramApi):
        self._bridge = bridge
        self._api = api
        self._albums: deque[str] = deque(maxlen=ALBUM_REMEMBERED)  # media_group_ids already answered
        self._offset: int | None = None  # next update id to request; advanced only after delivery

    async def run(self) -> None:
        try:
            await self._api.set_my_commands(COMMANDS)
        except TelegramError as error:
            logger.warning('command menu not registered: %s', error)
        logger.info('telegram polling started')
        while True:
            try:
                await self.poll_once()
            except TelegramError as error:
                logger.error('telegram error: %s; retrying', error)
                await asyncio.sleep(RETRY_DELAY_SECONDS)
            except Exception:
                logger.exception('unexpected polling error; retrying')
                await asyncio.sleep(RETRY_DELAY_SECONDS)

    async def poll_once(self) -> None:
        for update in await self._api.get_updates(self._offset):
            await self.handle_update(update)
            self._offset = update['update_id'] + 1

    async def handle_update(self, update: dict) -> None:
        message = update.get('message')
        if not isinstance(message, dict):
            return
        chat = message.get('chat') or {}
        sender = (message.get('from') or {}).get('id')
        if not self._bridge.is_allowed(sender):
            logger.info('ignored message from sender %s', sender)
            return
        if chat.get('type') != 'private':
            logger.info('ignored non-private chat for sender %s', sender)
            return

        chat_id, update_id = chat['id'], update['update_id']
        started = time.monotonic()
        text = message.get('text')
        command = (text.split() or [''])[0] if text is not None else ''
        if command == '/start':
            await self._send(chat_id, GREETING)
            outcome = 'start'
        elif command == '/new':
            self._bridge.new_conversation(chat_id)
            await self._send(chat_id, REPLY_NEW_SESSION)
            outcome = 'new_session'
        elif text is not None:
            outcome = await self._answer(sender, chat_id, update_id, text)
        else:
            outcome = await self._answer_file(sender, chat_id, update_id, message)
        logger.info(
            'update=%s chat=%s outcome=%s duration_ms=%d',
            update_id,
            chat_id,
            outcome,
            int((time.monotonic() - started) * 1000),
        )

    async def _answer_file(self, sender: int, chat_id: int, update_id: int, message: dict) -> str:
        group = message.get('media_group_id')
        if group is not None:
            # One album arrives as several updates; answer its first item only.
            if group in self._albums:
                return 'album_repeated'
            await self._send(chat_id, REPLY_ONE_FILE)
            self._albums.append(group)
            return 'album'
        ref = _file_ref(message)
        problem = Reply('unsupported', REPLY_UNSUPPORTED) if ref is None else file_problem(ref[2], ref[1])
        if ref is None or problem:
            await self._send(chat_id, problem.text)
            return problem.outcome
        file_id, _size, mime_type = ref
        try:
            data = await self._api.download_file(await self._api.get_file_path(file_id))
        except TelegramError as error:
            logger.warning('file download failed: %s', error)
            await self._send(chat_id, REPLY_DOWNLOAD_FAILED)
            return 'download_failed'
        if problem := file_problem(mime_type, len(data)):  # the declared size can be absent or wrong
            await self._send(chat_id, problem.text)
            return problem.outcome
        caption = (message.get('caption') or '').strip() or default_caption(mime_type)
        return await self._answer(sender, chat_id, update_id, caption, Media(data, mime_type))

    async def _answer(self, sender: int, chat_id: int, update_id: int, text: str, media: Media | None = None) -> str:
        typing = asyncio.create_task(self._typing(chat_id))
        await asyncio.sleep(0)  # let the first typing action go out before the model call
        try:
            reply = await self._bridge.handle(
                sender, self._bridge.session_id('tg', chat_id), f'tg-{update_id}', text, media
            )
        finally:
            typing.cancel()
            await asyncio.gather(typing, return_exceptions=True)
        await self._send(chat_id, reply.text)
        await deliver_attachments(
            reply.attachments,
            lambda file: self._api.send_document(chat_id, file.name, file.data, file.mime_type),
            TelegramError,
            lambda text: self._send(chat_id, text),
        )
        return reply.outcome

    async def _typing(self, chat_id: int) -> None:
        while True:
            try:
                await self._api.send_typing(chat_id)
            except TelegramError as error:
                logger.info('typing indicator not sent: %s', error)
            await asyncio.sleep(TYPING_INTERVAL_SECONDS)

    async def _send(self, chat_id: int, text: str) -> None:
        for chunk in reply_chunks(text, LIMIT_UNITS, _utf16_units):
            await self._api.send_message(chat_id, chunk)


async def run(config: Config, bridge: Bridge) -> None:
    async with httpx.AsyncClient(timeout=30) as http:
        await TelegramBot(bridge, TelegramApi(http, config.bot_token)).run()
