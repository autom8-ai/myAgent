"""Slack adapter: Socket Mode; DMs, @mentions and follow-up replies in threads the bot joined."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from bridges.core import (
    REPLY_DOWNLOAD_FAILED,
    REPLY_NEW_SESSION,
    REPLY_ONE_FILE,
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

LIMIT_CHARS = 11000  # chat.postMessage markdown_text allows 12000
ENGAGED_LIMIT = 2000
REPLY_DENIED = 'You are not allowed to use this bot.'


@dataclass(frozen=True)
class Config:
    core: CoreConfig
    app_token: str  # xapp-... for Socket Mode
    bot_token: str  # xoxb-...
    allowed_users: frozenset[str]

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> 'Config':
        return cls(
            CoreConfig.from_env(env),
            require(env, 'SLACK_APP_TOKEN'),
            require(env, 'SLACK_BOT_TOKEN'),
            parse_allowlist(env, 'SLACK_ALLOWED_USERS'),
        )


def _safe_ts(ts: str) -> str:
    # ADK accepts only [A-Za-z0-9_-] in ids, and Slack timestamps contain a dot.
    return ts.replace('.', '-')


def is_slack_file_url(url: str) -> bool:
    """True only for https URLs on slack.com or a subdomain: the only places the bot token may be sent."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
    except ValueError:
        return False
    return parts.scheme == 'https' and (host == 'slack.com' or host.endswith('.slack.com'))


class SlackError(RuntimeError):
    pass


class SlackClient:
    """The Slack Web API calls the bridge needs."""

    def __init__(self, client: AsyncWebClient, http: httpx.AsyncClient, bot_token: str) -> None:
        self._client = client  # provided by Bolt
        self._http = http
        self._bot_token = bot_token

    async def post_message(self, channel: str, text: str, thread_ts: str | None = None, markdown: bool = False) -> None:
        kwargs: dict = {'channel': channel}
        if thread_ts:
            kwargs['thread_ts'] = thread_ts
        try:
            # markdown_text makes Slack render standard Markdown (bold, headings, tables, links).
            await self._client.chat_postMessage(**{'markdown_text' if markdown else 'text': text}, **kwargs)
        except SlackApiError as error:
            raise SlackError(f'chat.postMessage failed: {error.response["error"]}') from None

    async def bot_in_thread(self, channel: str, thread_ts: str, bot_user_id: str) -> bool:
        try:
            response = await self._client.conversations_replies(channel=channel, ts=thread_ts, limit=200)
        except SlackApiError as error:
            raise SlackError(f'conversations.replies failed: {error.response["error"]}') from None
        return any(message.get('user') == bot_user_id for message in response.get('messages', []))

    async def upload_file(self, channel: str, filename: str, data: bytes, thread_ts: str | None = None) -> None:
        """Upload with the files v2 API: get an upload URL, send the bytes, then share into the channel."""
        try:
            started = await self._client.files_getUploadURLExternal(filename=filename, length=len(data))
        except SlackApiError as error:
            raise SlackError(f'files.getUploadURLExternal failed: {error.response["error"]}') from None
        try:
            put = await self._http.post(
                started['upload_url'], content=data, headers={'Content-Type': 'application/octet-stream'}
            )
        except httpx.HTTPError as error:
            raise SlackError(f'file upload transport error: {type(error).__name__}') from None
        if put.status_code not in (200, 201):
            raise SlackError(f'file upload failed with {put.status_code}')
        complete: dict = {'files': [{'id': started['file_id'], 'title': filename}], 'channel_id': channel}
        if thread_ts:
            complete['thread_ts'] = thread_ts
        try:
            await self._client.files_completeUploadExternal(**complete)
        except SlackApiError as error:
            raise SlackError(f'files.completeUploadExternal failed: {error.response["error"]}') from None

    async def download_file(self, url: str) -> bytes:
        """Fetch a private file. The bot token is sent only to slack.com hosts; redirects are not followed."""
        if not is_slack_file_url(url):
            raise SlackError('refusing to download a file from a non-Slack host')
        try:
            response = await self._http.get(url, headers={'Authorization': f'Bearer {self._bot_token}'})
        except httpx.HTTPError as error:
            raise SlackError(f'file download transport error: {type(error).__name__}') from None
        if response.status_code != 200:
            raise SlackError(f'file download failed with {response.status_code}')
        return response.content


class SlackBot:
    def __init__(self, bridge: Bridge, bot_user_id: str):
        self._bridge = bridge
        self._bot_user_id = bot_user_id
        self._engaged: set[tuple[str, str]] = set()  # (channel, thread root ts) the bot already answers in

    def _clean(self, event: dict) -> str:
        return (event.get('text') or '').replace(f'<@{self._bot_user_id}>', '').strip()

    async def handle_message(self, event: dict, slack: SlackClient) -> str:
        """Route a message event: DMs, and un-tagged replies in threads the bot already joined."""
        # File uploads arrive as subtype file_share; edits, deletions and joins carry other subtypes.
        if event.get('subtype') not in (None, 'file_share') or event.get('bot_id'):
            return 'ignored'
        if event.get('channel_type') == 'im':
            return await self.handle_dm(event, slack)
        if event.get('channel_type') in ('channel', 'group'):
            return await self.handle_thread_reply(event, slack)
        return 'ignored'

    async def handle_dm(self, event: dict, slack: SlackClient) -> str:
        if not self._bridge.is_allowed(event.get('user')):
            logger.info('ignored DM from user not in allowlist')
            return 'ignored'
        channel, thread = event['channel'], event.get('thread_ts')
        session = f'slack-{channel}-{_safe_ts(thread)}' if thread else self._bridge.session_id('slack', channel)
        text = self._clean(event)
        if not text and not event.get('files'):
            return 'empty'
        return await self._answer(event, slack, session, thread, text)

    async def handle_thread_reply(self, event: dict, slack: SlackClient) -> str:
        if not self._bridge.is_allowed(event.get('user')):
            return 'ignored'
        channel, thread = event['channel'], event.get('thread_ts')
        if not thread or thread == event['ts']:
            return 'not_thread'
        if f'<@{self._bot_user_id}>' in (event.get('text') or ''):
            return 'deferred'  # the app_mention event answers this one
        if (channel, thread) not in self._engaged:
            try:
                joined = await slack.bot_in_thread(channel, thread, self._bot_user_id)
            except SlackError as error:
                logger.warning('thread membership check failed: %s', error)
                return 'thread_check_failed'
            if not joined:
                return 'not_engaged'
        return await self.handle_mention(event, slack)

    async def handle_mention(self, event: dict, slack: SlackClient) -> str:
        if not self._bridge.is_allowed(event.get('user')):
            return 'ignored'
        channel = event['channel']
        thread = event.get('thread_ts') or event['ts']  # a mention outside a thread starts one
        if len(self._engaged) >= ENGAGED_LIMIT:
            self._engaged.clear()  # falls back to the Slack membership check
        self._engaged.add((channel, thread))
        return await self._answer(
            event,
            slack,
            f'slack-{channel}-{_safe_ts(thread)}',
            thread,
            self._clean(event) or ('' if event.get('files') else '(empty)'),
        )

    async def handle_new_command(self, channel: str, user_id: str, slack: SlackClient) -> str:
        if not self._bridge.is_allowed(user_id):
            await slack.post_message(channel, REPLY_DENIED)
            return 'denied'
        self._bridge.new_conversation(channel)
        await slack.post_message(channel, REPLY_NEW_SESSION)
        return 'new_session'

    async def _answer(self, event: dict, slack: SlackClient, session: str, thread: str | None, text: str) -> str:
        channel = event['channel']
        media = None
        files = event.get('files')
        if files:
            media_or_reply = await self._download(files, slack)
            if isinstance(media_or_reply, Reply):
                await self._send(slack, channel, media_or_reply.text, thread)
                return media_or_reply.outcome
            media = media_or_reply
            text = text or default_caption(media.mime_type)
        reply = await self._bridge.handle(event.get('user'), session, f'slack-{_safe_ts(event["ts"])}', text, media)
        await self._send(slack, channel, reply.text, thread)
        await deliver_attachments(
            reply.attachments,
            lambda file: slack.upload_file(channel, file.name, file.data, thread),
            SlackError,
            lambda text: self._send(slack, channel, text, thread),
        )
        return reply.outcome

    async def _download(self, files: list, slack: SlackClient) -> Media | Reply:
        """The one attached file, or a Reply explaining why it cannot be used."""
        if len(files) > 1:
            return Reply('multi_file', REPLY_ONE_FILE)
        file = files[0]
        if not isinstance(file, dict) or not file.get('url_private'):
            return Reply('download_failed', REPLY_DOWNLOAD_FAILED)
        mime_type = file.get('mimetype', '')
        problem = file_problem(mime_type, file.get('size') or 0)
        if problem:
            return problem
        try:
            data = await slack.download_file(file['url_private'])
        except SlackError as error:
            logger.warning('file download failed: %s', error)
            return Reply('download_failed', REPLY_DOWNLOAD_FAILED)
        return file_problem(mime_type, len(data)) or Media(data, mime_type)  # the declared size can be wrong

    async def _send(self, slack: SlackClient, channel: str, text: str, thread: str | None) -> None:
        for chunk in reply_chunks(text, LIMIT_CHARS):
            await slack.post_message(channel, chunk, thread, markdown=True)


async def run(config: Config, bridge: Bridge) -> None:
    app = AsyncApp(token=config.bot_token)
    # Resolve the bot's own user id so @mentions can be stripped from message text.
    bot_user_id = (await AsyncWebClient(token=config.bot_token).auth_test())['user_id']
    bot = SlackBot(bridge, bot_user_id)

    async with httpx.AsyncClient(timeout=60) as http:

        def slack_for(client: AsyncWebClient) -> SlackClient:
            return SlackClient(client, http, config.bot_token)

        @app.event('message')
        async def on_message(event, client):
            outcome = await bot.handle_message(event, slack_for(client))
            logger.info(
                'slack message channel_type=%s subtype=%s thread=%s outcome=%s',
                event.get('channel_type'),
                event.get('subtype'),
                bool(event.get('thread_ts')),
                outcome,
            )

        @app.event('app_mention')
        async def on_mention(event, client):
            logger.info('slack app_mention thread=%s', bool(event.get('thread_ts')))
            await bot.handle_mention(event, slack_for(client))

        @app.command('/new')
        async def on_new(ack, command, client):
            await ack()
            await bot.handle_new_command(command['channel_id'], command['user_id'], slack_for(client))

        await AsyncSocketModeHandler(app, config.app_token).start_async()
