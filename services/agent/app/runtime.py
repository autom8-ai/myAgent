"""The agent runtime: ADK sessions and runners, the turn loop and the model fallback."""

import asyncio
import base64
import contextlib
import json
import logging
import re
import sys
import time
import uuid
from pathlib import Path

import httpx
from google.adk.agents import Agent
from google.adk.agents.run_config import RunConfig
from google.adk.artifacts import InMemoryArtifactService
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, DatabaseSessionService
from google.adk.skills import load_skill_from_dir
from google.adk.tools.skill_toolset import SkillToolset
from google.genai import types

from .code_execution import SidecarCodeExecutor, capture_tool_result
from .config import Settings, parse_modalities
from .context import ToolProfile, TurnOptions, _turn
from .documents import DocumentToolset
from .guard import ToolGuard
from .integrations import build_toolsets, enabled, enabled_skill_names
from .media import Media
from .memory import MemoryService
from .memory_tools import memory_tools
from .models import build_model
from .prompts import compose_instruction, compose_replacement, with_memory
from .web import WebTools

APP_NAME = 'adk_agent'
MAX_NARROWED_RUNNERS = 16
SKILLS_DIR = Path(__file__).resolve().parent.parent / 'skills'
TRUNCATED_NOTICE = '\n\n(The reply was cut off because the model reached its output limit.)'
# Never content or bytes: one INFO line per turn with its route, one JSON line per finished turn.
turn_log = logging.getLogger('adk.turn')
chat_log = logging.getLogger('adk.chat')
log = logging.getLogger('adk.runtime')


def _code(event) -> str:
    return getattr(event.error_code, 'name', event.error_code)  # FinishReason enums print as FinishReason.X


def _model_error(event, request_id: str) -> RuntimeError:
    """Log the error code (never content) so a failed turn has a cause, and return the error to raise."""
    turn_log.warning('model error request_id=%s error_code=%s', request_id, _code(event))
    return RuntimeError('model_error')


def _attach_media(callback_context, llm_request) -> None:
    """Add this turn's media to each model request. The persisted user event stays text only."""
    attached = _turn.get({}).get('media')
    if attached is None:
        return
    text, parts = attached
    for index in range(len(llm_request.contents) - 1, -1, -1):
        content = llm_request.contents[index]
        if content.role == 'user' and any(p.text == text for p in content.parts or []):
            llm_request.contents[index] = types.Content(role=content.role, parts=[*content.parts, *parts])
            return
    raise RuntimeError('media_not_attached')


class Runtime:
    """One agent (and an optional fallback agent) over a shared session store and memory."""

    def __init__(
        self,
        settings: Settings,
        *,
        model: LiteLlm | None = None,
        fallback_model: LiteLlm | None = None,
        memory: MemoryService | None = None,
        session_service: BaseSessionService | None = None,
        tools: list | None = None,
    ):
        self.settings = settings
        self.user_id = settings.adk_user_id
        self.memory = memory or MemoryService(
            settings.adk_database_url.get_secret_value(),
            settings.hindsight_api_url,
            settings.hindsight_bank_prefix,
            settings.hindsight_api_key.get_secret_value() if settings.hindsight_api_key else None,
        )
        self.sessions = session_service or DatabaseSessionService(
            db_url=settings.adk_database_url.get_secret_value(),
            hide_parameters=True,
            pool_size=5,
            max_overflow=0,
            pool_timeout=5,
            pool_pre_ping=True,
        )
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.adk_tool_timeout_seconds, connect=3), follow_redirects=False, trust_env=False
        )
        self.web = WebTools(self.http, settings.searxng_url, settings.firecrawl_api_url)
        self.mcp = build_toolsets(settings) if tools is None else tools
        main_timeout = settings.adk_main_model_timeout_seconds or settings.adk_turn_timeout_seconds
        self.model = model or build_model(
            settings.adk_model,
            settings.adk_model_api_base,
            settings.adk_model_api_key.get_secret_value() if settings.adk_model_api_key else None,
            main_timeout,
        )

        self.guard = ToolGuard(settings.adk_timezone)
        # Only the main model escalates a persistent tool loop: the fallback gets a fresh retry of the turn.
        self.guard.escalate = settings.adk_fallback_on_failure and settings.adk_media_fallback_model is not None
        self.fallback_guard = ToolGuard(settings.adk_timezone)

        # One runner per (model route, tool profile), built the first time it is needed and then reused.
        self._runners: dict[tuple, Runner] = {}
        self._shared_toolsets: dict[tuple, object] = {}
        self.agent = self._build_agent(self.model, self.guard, 'all', 'append', None)
        self.runner = self._runner_for('main', 'all', 'append', None, self.agent)
        self.main_modalities = parse_modalities(settings.adk_model_input_modalities, 'ADK_MODEL_INPUT_MODALITIES')
        # The fallback shares the session service, so the next text turn returns to the main model
        # and still sees the fallback's answer in history. It exists only when configured.
        self.fallback_modalities = parse_modalities(
            settings.adk_media_fallback_input_modalities, 'ADK_MEDIA_FALLBACK_INPUT_MODALITIES'
        )
        self.fallback_runner = None
        if settings.adk_media_fallback_model is not None:
            self.fallback_model = fallback_model or build_model(
                settings.adk_media_fallback_model,
                settings.adk_fallback_model_api_base,
                settings.adk_fallback_model_api_key.get_secret_value() if settings.adk_fallback_model_api_key else None,
                settings.adk_turn_timeout_seconds,
            )
            self.fallback_runner = self._runner_for('fallback', 'all', 'append', None)
        self._flush_task: asyncio.Task | None = None

    def _read_only_toolsets(self, only: tuple[str, ...] | None) -> list:
        """Read-only MCP toolsets, one per integration for the life of the process, shared by every runner."""
        toolsets = []
        for integration in enabled(only):
            if (integration.name, True) not in self._shared_toolsets:
                built = build_toolsets(self.settings, read_only=True, only=[integration.name])
                self._shared_toolsets[(integration.name, True)] = built[0] if built else None
            if self._shared_toolsets[(integration.name, True)] is not None:
                toolsets.append(self._shared_toolsets[(integration.name, True)])
        return toolsets

    def _tools_for(self, profile: ToolProfile, mode: str = 'append', only: tuple[str, ...] | None = None) -> list:
        """The tools of one profile. 'all' is today's full set; 'read_only' is an explicit allowlist."""
        if profile == 'none':
            return []
        read_only = profile == 'read_only'
        # Only skills of enabled integrations are loaded. SkillToolset is limited to reviewed SKILL.md
        # instructions: no script or arbitrary resource tools.
        # A replace-mode turn has only the caller's prompt: no skills and no web tools.
        common = [] if mode == 'replace' else [self.web.web_search, self.web.web_extract]
        if mode != 'replace':
            available = sorted(path.parent.name for path in SKILLS_DIR.glob('*/SKILL.md'))
            names = enabled_skill_names(self.settings, available, read_only=read_only, only=only)
            skills = [load_skill_from_dir(SKILLS_DIR / name) for name in names]
            common.insert(
                0,
                SkillToolset(skills=skills, tool_filter=['list_skills', 'load_skill', 'search_skills', 'unload_skill']),
            )
        if read_only:
            return [
                *common,
                *memory_tools(self.memory, self.user_id, read_only=True),
                *self._read_only_toolsets(only),
            ]
        mcp = self.mcp if only is None else [t for t in self.mcp if getattr(t, 'capability_prefix', None) in only]
        return [*common, *memory_tools(self.memory, self.user_id), DocumentToolset(self.http), *mcp]

    def _build_agent(
        self,
        agent_model: LiteLlm,
        guard: ToolGuard,
        profile: ToolProfile,
        mode: str = 'append',
        only: tuple[str, ...] | None = None,
    ) -> Agent:
        settings = self.settings
        replace = mode == 'replace'
        base_instruction = '' if replace else compose_instruction(settings, profile, only)

        async def instruction(context) -> str:
            turn = _turn.get({})
            if replace:
                text = compose_replacement(turn.get('instructions') or '', profile)
                # An ephemeral turn skipped the recall prefetch, so there is no memory block to add.
                return (
                    text
                    if turn.get('recall', {}).get('status') == 'skipped_ephemeral'
                    else with_memory(text, turn.get('recall', {'status': 'unavailable'}))
                )
            text = base_instruction + ('\n' + turn['instructions'] + '\n' if turn.get('instructions') else '')
            return with_memory(text, turn.get('recall', {'status': 'unavailable'}))

        code = settings.adk_code_execution_enabled and profile == 'all'
        return Agent(
            name=APP_NAME,
            model=agent_model,
            instruction=instruction,
            code_executor=(
                SidecarCodeExecutor(url=settings.adk_code_runner_url, timeout_seconds=settings.adk_code_timeout_seconds)
                if code
                else None
            ),
            generate_content_config=types.GenerateContentConfig(max_output_tokens=settings.adk_max_output_tokens),
            tools=self._tools_for(profile, mode, only),
            before_model_callback=_attach_media,
            before_tool_callback=guard.before_tool,
            after_tool_callback=capture_tool_result,
        )

    def _runner_for(
        self,
        route: str,
        profile: ToolProfile,
        mode: str = 'append',
        only: tuple[str, ...] | None = None,
        agent: Agent | None = None,
    ) -> Runner:
        """The cached runner for a route, tool profile, instructions mode and integrations; built on first use."""
        key = (route, profile, mode, only)
        if key in self._runners:
            self._runners[key] = self._runners.pop(key)  # most recently used last
        else:
            if agent is None:
                model, guard = (
                    (self.fallback_model, self.fallback_guard) if route == 'fallback' else (self.model, self.guard)
                )
                agent = self._build_agent(model, guard, profile, mode, only)
            self._runners[key] = Runner(
                agent=agent,
                app_name=APP_NAME,
                session_service=self.sessions,
                artifact_service=InMemoryArtifactService(),
            )
            # Narrowed runners (a mode or integrations filter) are bounded; the default ones are never evicted.
            narrowed = [k for k in self._runners if k[2] != 'append' or k[3] is not None]
            for old in narrowed[: max(0, len(narrowed) - MAX_NARROWED_RUNNERS)]:
                del self._runners[old]
        return self._runners[key]

    async def initialize(self) -> None:
        await self.memory.initialize()
        self._flush_task = asyncio.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while True:
            try:
                await self.memory.flush_pending()
            except Exception as error:  # noqa: BLE001 - a background loop must not die
                # Retried on the next tick. Only the type is logged: the cause may carry content.
                log.warning('memory flush failed: %s', type(error).__name__)
            await asyncio.sleep(self.settings.adk_memory_flush_seconds)

    async def close(self) -> None:
        if self._flush_task:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
        # Each resource gets a close attempt even if another cleanup fails.
        closers = [runner.close() for runner in self._runners.values()]
        closers += [self.sessions.close(), self.memory.close(), self.http.aclose()]
        await asyncio.gather(*closers, return_exceptions=True)

    def route_for(self, needed: set[str]) -> str | None:
        """'main' if the main model accepts every needed input type, else 'fallback' if configured, else None."""
        if needed <= self.main_modalities:
            return 'main'
        if self.fallback_runner is not None and needed <= self.fallback_modalities:
            return 'fallback'
        return None

    async def turn(
        self,
        session_id: str,
        request_id: str,
        message: str,
        media: Media | None = None,
        deliver_files: bool = True,
        options: TurnOptions = TurnOptions(),  # noqa: B008 - frozen, safe to share
    ) -> dict:
        """Run one user turn and return the answer, memory status and any attachments."""
        needed = {'text'} | ({media.modality} if media else set())
        route = self.route_for(needed)
        if route is None:
            raise RuntimeError('unsupported_media')
        try:
            return await self._turn(route, session_id, request_id, message, media, deliver_files, options)
        except Exception as error:
            # The main model was chosen but the attempt failed (it errored, timed out or was unreachable).
            # The same turn is retried once on the fallback. Tools that ran in the failed attempt may run again.
            if not (
                route == 'main'
                and self.settings.adk_fallback_on_failure
                and self.fallback_runner is not None
                and needed <= self.fallback_modalities
            ):
                raise
            turn_log.warning(
                'main model failed, retrying on fallback request_id=%s error=%s', request_id, type(error).__name__
            )
            return await self._turn('fallback', session_id, request_id, message, media, deliver_files, options)

    async def _turn(
        self,
        route: str,
        session_id: str,
        request_id: str,
        message: str,
        media: Media | None,
        deliver_files: bool = True,
        options: TurnOptions = TurnOptions(),  # noqa: B008 - frozen, safe to share
    ) -> dict:
        runner = self._runner_for(route, options.tools, options.instructions_mode, options.integrations)
        turn_log.info('turn route=%s request_id=%s media=%s', route, request_id, media.modality if media else 'none')
        text = message
        # None: this caller has nowhere to send files (a /trigger run), so the executor does not produce any.
        context = {
            'request_id': request_id,
            'retention': [],
            'attachments': [] if deliver_files else None,
            'instructions': options.instructions,
        }
        if self.settings.adk_code_execution_enabled:
            context['code_files'] = {} if media is None else {media.input_name: media.data}
        if media is not None:
            file_note = (
                [f'The file is available to code as input/{media.input_name}.']
                if self.settings.adk_code_execution_enabled
                else []
            )
            text = '\n'.join([message, *([media.note] if media.note else []), media.placeholder, *file_note])
            if media.images:
                context['media'] = (
                    text,
                    [types.Part.from_bytes(data=data, mime_type=mime) for mime, data in media.images],
                )
        token = _turn.set(context)
        started = time.monotonic()
        invocation_id = 'turn-' + str(uuid.uuid4())
        telemetry = {'tools': [], 'tool_errors': []}
        outcome = 'failed'
        guard = self.fallback_guard if route == 'fallback' else self.guard
        try:
            # Do not send recognized credentials to the remote recall index. Media is never sent to recall.
            sensitive = re.search(
                r'(?i)\b(?:password|passwd|secret|token|api[ _-]?key)\b|\bBearer\s|\b(?:sk-|glpat-|ghp_)|PRIVATE KEY',
                message,
            )
            if options.ephemeral:
                # The message is a caller payload, not a question: the model recalls what it needs itself.
                context['recall'] = {'status': 'skipped_ephemeral'}
            elif sensitive:
                context['recall'] = {'status': 'skipped_sensitive_input'}
            else:
                context['recall'] = await self.memory.recall(self.user_id, message[:4000])
            session = await self.sessions.get_session(app_name=APP_NAME, user_id=self.user_id, session_id=session_id)
            if session is None:
                await self.sessions.create_session(app_name=APP_NAME, user_id=self.user_id, session_id=session_id)
            answer, truncated = [], False
            async for event in runner.run_async(
                user_id=self.user_id,
                session_id=session_id,
                invocation_id=invocation_id,
                new_message=types.Content(role='user', parts=[types.Part(text=text)]),
                run_config=RunConfig(max_llm_calls=self.settings.adk_max_llm_calls),
            ):
                parts = event.content.parts or [] if event.content else []
                _record_tools(telemetry, parts)
                if event.error_code:
                    # A reply cut off by the output limit still carries what the model wrote. Earlier tool calls
                    # may have run, so keep that text rather than failing the whole turn.
                    if (
                        event.error_code != 'MAX_TOKENS'
                        or any(p.function_call for p in parts)
                        or not any(p.text and not p.thought for p in parts)
                    ):
                        raise _model_error(event, request_id)
                    turn_log.warning('reply truncated request_id=%s error_code=%s', request_id, _code(event))
                    truncated = True
                    answer.extend(p.text for p in parts if p.text and not p.thought)
                elif event.is_final_response() and event.content:
                    answer.extend(part.text for part in parts if part.text and not part.thought)
            if not answer:
                raise RuntimeError('empty_model_response')
            outcome = 'truncated' if truncated else 'ok'
            result = {
                'session_id': session_id,
                'request_id': request_id,
                'answer': ('\n'.join(answer) + (TRUNCATED_NOTICE if truncated else ''))[:64000],
                'memory_recall_status': context['recall'].get('status', 'unavailable'),
                'memory_retention': context['retention'],
            }
            if context['attachments']:
                result['attachments'] = [
                    {
                        'name': a['name'],
                        'mime_type': a['mime_type'],
                        'data_base64': base64.b64encode(a['data']).decode(),
                    }
                    for a in context['attachments']
                ]
            return result
        finally:
            _turn.reset(token)
            _log_chat_turn(
                request_id, route, media, outcome, telemetry, guard.blocks(invocation_id), started, sys.exc_info()[1]
            )
            guard.forget(invocation_id)
            if options.ephemeral:
                await self._discard_session(session_id)

    async def _discard_session(self, session_id: str) -> None:
        """Delete an ephemeral turn's session, also after a failed turn. Never raises."""
        try:
            await self.sessions.delete_session(app_name=APP_NAME, user_id=self.user_id, session_id=session_id)
        except Exception as error:  # noqa: BLE001 - the turn result must not depend on cleanup
            log.warning('ephemeral session not deleted: %s', type(error).__name__)


def _record_tools(telemetry: dict, parts: list) -> None:
    """Collect tool names and which calls failed. Never arguments or results."""
    for part in parts:
        if part.function_call and part.function_call.name:
            telemetry['tools'].append(part.function_call.name)
        response = part.function_response
        if (
            response
            and isinstance(response.response, dict)
            and (response.response.get('status') == 'error' or response.response.get('error'))
        ):
            telemetry['tool_errors'].append(response.name)


def _log_chat_turn(
    request_id: str,
    route: str,
    media: Media | None,
    outcome: str,
    telemetry: dict,
    blocked: int,
    started: float,
    error: BaseException | None = None,
) -> None:
    """Emit one structured line per chat turn. Logging must never change the response."""
    with contextlib.suppress(Exception):
        chat_log.info(
            json.dumps(
                {
                    'event': 'chat_turn',
                    'request_id': request_id,
                    'route': route,
                    'outcome': outcome,
                    'duration_ms': round((time.monotonic() - started) * 1000),
                    'media': media.modality if media else None,
                    'tools': telemetry['tools'],
                    'tool_errors': telemetry['tool_errors'],
                    'guard_blocks': blocked,
                    'error': type(error).__name__ if error else None,
                },
                sort_keys=True,
            )
        )
