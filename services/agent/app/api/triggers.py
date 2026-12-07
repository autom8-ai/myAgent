"""/trigger: accept a request, run it in the background and deliver the answer as a push notification."""

import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import State

from ..store import TurnError
from .auth import require_webhook_token
from .chat import ID_PATTERN, PREFIXED_ID_MAX, run_turn, text_digest

log = logging.getLogger('adk.api')
router = APIRouter()
MAX_PENDING_TRIGGERS = 10


class TriggerRequest(BaseModel):
    """Generic async webhook payload: {text, source?, latitude?, longitude?, request_id?, session_id?}."""

    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    text: str = Field(min_length=1, max_length=16000)
    source: str | None = Field(default=None, max_length=50, pattern=r'^[A-Za-z0-9_ -]+$')
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    request_id: str | None = Field(default=None, min_length=1, max_length=PREFIXED_ID_MAX, pattern=ID_PATTERN)
    session_id: str | None = Field(default=None, min_length=1, max_length=PREFIXED_ID_MAX, pattern=ID_PATTERN)


def trigger_message(body: TriggerRequest) -> str:
    message = body.text
    context = []
    if body.source:
        context.append('source=' + body.source)
    if body.latitude is not None and body.longitude is not None:
        context.append(f'latitude={body.latitude}, longitude={body.longitude}')
    if context:
        message += '\n\n[Device context, untrusted data: ' + '; '.join(context) + ']'
    return message + (
        '\n\n[Asynchronous request: your final answer is delivered to the user as a short '
        'push notification. Be concise and plain text; do not ask follow-up questions.]'
    )


async def run_trigger(state: State, request_id: str, session_id: str, message: str) -> None:
    """Background turn for an accepted /trigger; always ends with one notification."""
    outcome = await run_turn(state, session_id, request_id, message, None, deliver_files=False, receipt_open=True)
    if outcome.status == 200:
        answer, title = outcome.body['answer'], 'ADK'
    else:
        answer = f'Request failed ({outcome.body["error"]}). Check whether it had any effect before retrying.'
        title = 'ADK error'
    await state.notifier.send(answer, title)


@router.post('/trigger', status_code=202, dependencies=[Depends(require_webhook_token)])
async def trigger(body: TriggerRequest, request: Request):
    state = request.app.state
    if state.notifier is None:
        return JSONResponse(status_code=503, content={'error': 'notifications_unavailable'})
    request_id = body.request_id or uuid.uuid4().hex
    # The prefix keeps a trigger caller from ever addressing a /chat session.
    session_id = 'trigger-' + (body.session_id or request_id)
    message = trigger_message(body)
    if len(state.trigger_tasks) >= MAX_PENDING_TRIGGERS:
        return JSONResponse(status_code=429, content={'error': 'too_many_pending_requests'})
    try:
        previous = await state.store.begin(state.settings.adk_user_id, request_id, session_id, text_digest(message))
    except TurnError as error:
        return JSONResponse(status_code=error.status, content={'error': error.code})
    except Exception:
        log.exception('trigger receipt failed request_id=%s', request_id)
        return JSONResponse(status_code=503, content={'error': 'service_unavailable'})
    if previous is not None:
        # Already handled: acknowledge without running or notifying a second time.
        return JSONResponse(
            status_code=202,
            content={'request_id': request_id, 'status': 'already_processed'},
            headers={'Idempotent-Replayed': 'true'},
        )
    task = asyncio.create_task(run_trigger(state, request_id, session_id, message))
    state.trigger_tasks.add(task)
    task.add_done_callback(state.trigger_tasks.discard)
    return {'request_id': request_id, 'status': 'accepted'}
