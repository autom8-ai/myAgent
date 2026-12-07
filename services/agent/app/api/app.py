"""Application factory: logging, lifespan (store, runtime, notifier), health routes and error handlers."""

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..config import Settings
from ..integrations import REGISTRY
from ..notify import Notifier
from ..runtime import Runtime
from ..store import TurnStore
from . import chat, media, triggers
from .auth import require_token
from .limits import BodyLimitMiddleware

MAX_CONCURRENT_TURNS = 3
# SDK and transport loggers can echo upstream URLs and credentials in their errors, so keep them quiet.
QUIET_LOGGERS = ('google_adk', 'LiteLLM', 'mcp', 'httpx', 'httpcore')

system = APIRouter()


def configure_logging() -> None:
    """Everything logs to stdout. LOG_LEVEL (default INFO) sets the level. Never log message content."""
    logging.basicConfig(
        stream=sys.stdout,
        level=os.environ.get('LOG_LEVEL', 'INFO').upper(),
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


@system.get('/health/live')
async def live() -> dict:
    return {'status': 'ok'}


@system.get('/health/ready')
async def ready(request: Request):
    try:
        async with asyncio.timeout(5):
            await request.app.state.store.ready()
    except Exception:  # noqa: BLE001 - any store failure reports unavailable; details stay out of the response
        return JSONResponse(status_code=503, content={'status': 'unavailable'})
    return {'status': 'ok'}


@system.get('/memory/{operation_id}', dependencies=[Depends(require_token)])
async def memory_status(operation_id: str, request: Request):
    state = request.app.state
    try:
        async with asyncio.timeout(5):
            return await state.runtime.memory.status(state.settings.adk_user_id, operation_id)
    except Exception:  # noqa: BLE001 - any memory lookup failure reports unavailable
        return JSONResponse(status_code=503, content={'status': 'unavailable'})


def create_app(
    settings: Settings | None = None,
    runtime: Runtime | None = None,
    store: TurnStore | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    """Build the API. Arguments replace the real settings, runtime, store and notifier (used by tests)."""
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = app.state
        state.settings = cfg = settings or Settings()
        state.turn_slots = asyncio.Semaphore(MAX_CONCURRENT_TURNS)
        state.store = store or TurnStore(cfg.adk_database_url.get_secret_value())
        state.runtime = runtime or Runtime(cfg)
        state.trigger_tasks = set()
        state.notify_http = None
        state.notifier = notifier
        pushover = next((i for i in REGISTRY if i.name == 'pushover'), None)
        if notifier is None and pushover and pushover.url:
            state.notify_http = httpx.AsyncClient(
                timeout=httpx.Timeout(cfg.adk_tool_timeout_seconds, connect=3), follow_redirects=False, trust_env=False
            )
            state.notifier = Notifier(pushover.url, pushover.token, state.notify_http)
        try:
            await state.store.initialize()
            await state.runtime.initialize()
            yield
        finally:
            for task in list(state.trigger_tasks):
                task.cancel()
            await asyncio.gather(*state.trigger_tasks, return_exceptions=True)
            closers = [state.runtime.close(), state.store.close()]
            if state.notify_http is not None:
                closers.append(state.notify_http.aclose())
            await asyncio.gather(*closers, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyLimitMiddleware)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # FastAPI's default response echoes rejected field values.
        return JSONResponse(status_code=422, content={'error': 'invalid_request'})

    for router in (system, chat.router, media.router, triggers.router):
        app.include_router(router)
    return app
