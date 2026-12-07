"""/chat and /webhook, plus run_turn: the one place that applies receipts, locks, slots and timeouts."""

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.datastructures import State

from ..context import ToolProfile, TurnOptions
from ..integrations import REGISTRY
from ..media import Media
from ..store import TurnError
from .auth import require_token, require_webhook_token

log = logging.getLogger('adk.api')
router = APIRouter()

ID_PATTERN = r'^[A-Za-z0-9_-]+$'
# 'trigger-' and 'webhook-' are 8 characters: a prefixed id must still fit the 100-character receipt column.
PREFIXED_ID_MAX = 92


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    session_id: str = Field(min_length=1, max_length=100, pattern=ID_PATTERN)
    request_id: str = Field(min_length=1, max_length=100, pattern=ID_PATTERN)
    message: str = Field(min_length=1, max_length=16000)


class WebhookRequest(BaseModel):
    """Synchronous generic webhook: same turn pipeline as /chat, with optional ids."""

    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    message: str = Field(min_length=1, max_length=16000)
    session_id: str | None = Field(default=None, min_length=1, max_length=PREFIXED_ID_MAX, pattern=ID_PATTERN)
    request_id: str | None = Field(default=None, min_length=1, max_length=PREFIXED_ID_MAX, pattern=ID_PATTERN)
    instructions: str | None = Field(default=None, min_length=1, max_length=32000)
    tools: ToolProfile = 'all'
    ephemeral: bool = False
    instructions_mode: Literal['append', 'replace'] = 'append'
    integrations: list[str] | None = None

    @model_validator(mode='after')
    def _ephemeral_has_no_named_session(self):
        # An ephemeral turn has no session to keep, so naming one is a mistake rather than something to ignore.
        if self.ephemeral and self.session_id is not None:
            raise ValueError('session_id and ephemeral cannot be combined')
        return self

    @model_validator(mode='after')
    def _scope_is_valid(self):
        if self.instructions_mode == 'replace' and (self.instructions is None or self.tools == 'all'):
            raise ValueError("instructions_mode 'replace' needs instructions and tools 'read_only' or 'none'")
        unknown = set(self.integrations or []) - {i.name for i in REGISTRY}
        if unknown:
            raise ValueError(f'unknown integrations: {sorted(unknown)}')
        return self

    @property
    def options(self) -> TurnOptions:
        names = None if self.integrations is None else tuple(sorted(set(self.integrations)))
        return TurnOptions(self.instructions, self.tools, self.ephemeral, self.instructions_mode, names)


def ephemeral_session_id(request_id: str) -> str:
    """A throwaway session per request. Hashed, because a 92-character request id plus the prefix would
    overflow the 100-character receipt column; the same request_id always maps to the same id."""
    return 'ephemeral-' + hashlib.sha256(request_id.encode()).hexdigest()[:32]


@dataclass
class Outcome:
    """What a turn produced, as an HTTP status and JSON body."""

    status: int
    body: dict
    replayed: bool = False  # True when the stored result of an earlier identical request was returned

    def response(self) -> JSONResponse:
        headers = {'Idempotent-Replayed': 'true'} if self.replayed else None
        return JSONResponse(status_code=self.status, content=self.body, headers=headers)


def text_digest(message: str) -> str:
    return hashlib.sha256(message.encode()).hexdigest()


def webhook_digest(message: str, options: TurnOptions) -> str:
    """Covers everything that changes what the turn does, so a replay with other options is a conflict."""
    if options == TurnOptions():
        return text_digest(message)  # unchanged, so receipts written before these options existed still replay
    fields = [message, options.instructions, options.tools, options.ephemeral]
    if options.instructions_mode != 'append' or options.integrations is not None:
        fields += [options.instructions_mode, options.integrations]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _without_file_bytes(result: dict) -> dict:
    """Receipts keep attachment metadata only: replays never return file bytes."""
    if not result.get('attachments'):
        return result
    return {
        **result,
        'attachments': [{k: v for k, v in a.items() if k != 'data_base64'} for a in result['attachments']],
    }


async def run_turn(
    state: State,
    session_id: str,
    request_id: str,
    message: str,
    digest: str | None,
    media: Media | None = None,
    *,
    deliver_files: bool = True,
    receipt_open: bool = False,
    options: TurnOptions = TurnOptions(),  # noqa: B008 - frozen, safe to share
) -> Outcome:
    """Run one turn under a turn slot and the session lock, recording a receipt for idempotent replay.

    receipt_open means the caller already wrote the 'running' receipt (/trigger does, to answer
    synchronously); otherwise it is written here. Failures after the receipt exists are recorded on
    it, so an interrupted request is never replayed blindly. Never raises.
    """
    cfg, store = state.settings, state.store
    started = False
    try:
        async with asyncio.timeout(cfg.adk_turn_timeout_seconds):
            async with state.turn_slots, store.session_lock(cfg.adk_user_id, session_id):
                if not receipt_open:
                    previous = await store.begin(cfg.adk_user_id, request_id, session_id, digest)
                    if previous is not None:
                        return Outcome(previous['http_status'], json.loads(previous['response']), replayed=True)
                    receipt_open = True
                started = True
                result = await state.runtime.turn(
                    session_id, request_id, message, media, deliver_files=deliver_files, options=options
                )
                await store.finish(cfg.adk_user_id, request_id, json.dumps(_without_file_bytes(result)), 200)
                return Outcome(200, result)
    except TurnError as error:
        status, body = error.status, {'error': error.code}
    except TimeoutError:
        status = 504
        code = 'turn_timeout_effects_may_have_occurred' if started else 'turn_timeout_not_started'
        body = {'error': code, 'request_id': request_id}
    except Exception:
        log.exception('turn failed request_id=%s', request_id)
        status = 503
        code = 'turn_failed_effects_may_have_occurred' if started else 'service_unavailable'
        body = {'error': code, 'request_id': request_id}
    if receipt_open:
        try:
            async with asyncio.timeout(5):
                await store.finish(cfg.adk_user_id, request_id, json.dumps(body), status)
        except Exception as error:  # noqa: BLE001 - best effort; the running receipt still blocks replay
            # The durable running receipt still prevents an unsafe replay.
            log.warning('receipt not finalized request_id=%s error=%s', request_id, type(error).__name__)
    return Outcome(status, body)


@router.post('/chat', dependencies=[Depends(require_token)])
async def chat(body: ChatRequest, request: Request) -> JSONResponse:
    outcome = await run_turn(
        request.app.state, body.session_id, body.request_id, body.message, text_digest(body.message)
    )
    return outcome.response()


@router.post('/webhook', dependencies=[Depends(require_webhook_token)])
async def webhook(body: WebhookRequest, request: Request) -> JSONResponse:
    request_id = body.request_id or uuid.uuid4().hex
    # The prefix keeps a webhook caller from ever addressing a /chat session.
    session_id = ephemeral_session_id(request_id) if body.ephemeral else 'webhook-' + (body.session_id or request_id)
    outcome = await run_turn(
        request.app.state,
        session_id,
        request_id,
        body.message,
        webhook_digest(body.message, body.options),
        options=body.options,
    )
    return outcome.response()
