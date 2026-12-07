import asyncio
import base64
import json
from unittest.mock import AsyncMock

import pymupdf
import pytest
from app.context import TurnOptions
from app.media import Media
from app.pdf import render_pdf
from app.runtime import Runtime
from google.adk.models.lite_llm import LiteLlm
from google.adk.sessions import DatabaseSessionService
from litellm import ModelResponse


class FakeMemory:
    def __init__(self):
        self.calls = []

    async def initialize(self):
        pass

    async def close(self):
        pass

    async def flush_pending(self):
        return {'status': 'ok'}

    async def recall(self, user_id, query):
        self.calls.append(('recall', user_id, query))
        return {'status': 'ok', 'results': [{'text': 'Prefers concise answers'}]}

    async def retain(self, user_id, content, request_id):
        self.calls.append(('retain', user_id, content, request_id))
        return {'status': 'queued', 'request_id': request_id}

    async def reflect(self, user_id, query):
        self.calls.append(('reflect', user_id, query))
        return {'status': 'ok', 'text': 'A synthesis'}


def response(message, finish='stop'):
    return ModelResponse(
        id='mock-response',
        model='openrouter/test/model',
        choices=[{'index': 0, 'finish_reason': finish, 'message': message}],
        usage={'prompt_tokens': 10, 'completion_tokens': 10, 'total_tokens': 20},
    )


def with_runner(settings):
    return settings.model_copy(
        update={'adk_code_execution_enabled': True, 'adk_code_runner_url': 'http://adk-code-runner:8080'}
    )


def make_model():
    model = LiteLlm(model='openrouter/test/model', api_key='dummy-test-key', num_retries=0)
    model.llm_client.acompletion = AsyncMock(
        side_effect=[
            response(
                {
                    'role': 'assistant',
                    'content': None,
                    'tool_calls': [
                        {
                            'id': 'call-1',
                            'type': 'function',
                            'function': {
                                'name': 'memory_retain',
                                'arguments': json.dumps({'content': 'User prefers concise answers'}),
                            },
                        }
                    ],
                },
                'tool_calls',
            ),
            response({'role': 'assistant', 'content': 'I have queued that preference.'}),
        ]
    )
    return model


@pytest.mark.asyncio
async def test_sensitive_query_not_sent_to_recall(settings, tmp_path):
    sessions = DatabaseSessionService(db_url='sqlite+aiosqlite:///' + str(tmp_path / 's.db'))
    model = make_model()
    model.llm_client.acompletion.side_effect = [response({'role': 'assistant', 'content': 'Received.'})]
    memory = FakeMemory()
    runtime = Runtime(settings, model=model, memory=memory, session_service=sessions, tools=[])
    try:
        result = await runtime.turn('s', 'r', 'My API key is dummy-test-key')
        assert result['memory_recall_status'] == 'skipped_sensitive_input'
        assert memory.calls == []
    finally:
        await runtime.close()


# ------------------------------------------------------------ image input and routing

IMAGE_BYTES = b'\x89PNG\r\n\x1a\n' + b'PIXELS' * 50
IMAGE_URL = 'data:image/png;base64,' + base64.b64encode(IMAGE_BYTES).decode()


def image_urls(messages):
    return [
        part['image_url']['url']
        for message in messages
        if isinstance(message.get('content'), list)
        for part in message['content']
        if part.get('type') == 'image_url'
    ]


def fake_model(*replies, model='openrouter/test/model'):
    lite = LiteLlm(model=model, api_key='dummy-test-key', num_retries=0)
    lite.llm_client.acompletion = AsyncMock(side_effect=list(replies))
    return lite


def fallback_settings(settings, **update):
    return settings.model_copy(update={'adk_media_fallback_model': 'openrouter/z-ai/glm-test', **update})


def image_settings(settings):
    """Main model that accepts images, with no fallback."""
    return settings.model_copy(update={'adk_model_input_modalities': 'text,image'})


def make_runtime(settings, tmp_path, *, memory=None, **kwargs):
    sessions = DatabaseSessionService(db_url='sqlite+aiosqlite:///' + str(tmp_path / 'routes.db'))
    return Runtime(settings, memory=memory or FakeMemory(), session_service=sessions, tools=[], **kwargs)


@pytest.mark.asyncio
async def test_image_turn_uses_fallback_and_next_text_turn_returns_to_main(settings, tmp_path):
    main = fake_model(response({'role': 'assistant', 'content': 'Main is back.'}))
    fallback = fake_model(
        response({'role': 'assistant', 'content': 'The image is a cat.'}), model='openrouter/z-ai/glm-test'
    )
    runtime = make_runtime(fallback_settings(settings), tmp_path, model=main, fallback_model=fallback)
    try:
        result = await runtime.turn('s', 'r1', 'What is this?', Media('image/png', IMAGE_BYTES))
        assert result['answer'] == 'The image is a cat.'
        fallback_call = fallback.llm_client.acompletion.call_args
        assert fallback_call.kwargs['model'] == 'openrouter/z-ai/glm-test'
        assert image_urls(fallback_call.kwargs['messages']) == [IMAGE_URL]
        main.llm_client.acompletion.assert_not_awaited()

        result = await runtime.turn('s', 'r2', 'Text only now?')
        assert result['answer'] == 'Main is back.'
        main_call = main.llm_client.acompletion.call_args
        assert main_call.kwargs['model'] == 'openrouter/test/model'
        assert 'The image is a cat.' in json.dumps(main_call.kwargs['messages'])
        assert image_urls(main_call.kwargs['messages']) == []
        fallback.llm_client.acompletion.assert_awaited_once()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_main_model_failure_is_retried_on_fallback_when_enabled(settings, tmp_path, caplog):
    main = fake_model()
    main.llm_client.acompletion = AsyncMock(side_effect=ConnectionError('local model down'))
    fallback = fake_model(
        response({'role': 'assistant', 'content': 'Fallback answer.'}), model='openrouter/z-ai/glm-test'
    )
    runtime = make_runtime(
        fallback_settings(settings, adk_fallback_on_failure=True), tmp_path, model=main, fallback_model=fallback
    )
    try:
        with caplog.at_level('INFO'):
            result = await runtime.turn('s', 'r1', 'Hello')
        assert result['answer'] == 'Fallback answer.'
        fallback.llm_client.acompletion.assert_awaited_once()
        assert 'route=main request_id=r1' in caplog.text and 'route=fallback request_id=r1' in caplog.text
    finally:
        await runtime.close()


# ------------------------------------------------------------ PDF input


def pdf_document(pages):
    document = pymupdf.open()
    for number in range(pages):
        document.new_page().insert_text((72, 72), f'page {number + 1}')
    return document.tobytes()


def pdf_media(total):
    """A PDF as the route builds it: original bytes plus the rendered JPEG pages (at most 8)."""
    original = pdf_document(total)
    rendered = render_pdf(original)
    return Media('application/pdf', original, rendered.pages, rendered.page_count)


def jpeg_urls(messages):
    return [url for url in image_urls(messages) if url.startswith('data:image/jpeg;base64,')]


def tool_call_reply(index, name, **args):
    return response(
        {
            'role': 'assistant',
            'content': None,
            'tool_calls': [
                {'id': f'call-{index}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}
            ],
        },
        'tool_calls',
    )


@pytest.mark.asyncio
async def test_instructions_file_is_appended_and_missing_file_fails(settings, tmp_path):
    extra = tmp_path / 'extra.md'
    extra.write_text('Default calendar: family.')
    runtime = Runtime(
        settings.model_copy(update={'adk_instructions_file': str(extra)}),
        memory=FakeMemory(),
        session_service=DatabaseSessionService(db_url=f'sqlite+aiosqlite:///{tmp_path}/s.db'),
        model=make_model(),
        tools=[],
    )
    text = await runtime.agent.instruction(None)
    assert 'Default calendar: family.' in text and text.index('private personal assistant') < text.index('family')
    with pytest.raises(RuntimeError, match='ADK_INSTRUCTIONS_FILE'):
        Runtime(
            settings.model_copy(update={'adk_instructions_file': str(tmp_path / 'nope.md')}),
            memory=FakeMemory(),
            session_service=DatabaseSessionService(db_url=f'sqlite+aiosqlite:///{tmp_path}/t.db'),
            model=make_model(),
            tools=[],
        )


def tool_names(call):
    return [t['function']['name'] for t in call.kwargs.get('tools') or []]


@pytest.mark.asyncio
async def test_document_tools_are_offered_only_when_files_can_be_delivered(settings, tmp_path):
    runtime = make_runtime(
        settings,
        tmp_path,
        model=fake_model(
            response({'role': 'assistant', 'content': 'one'}), response({'role': 'assistant', 'content': 'two'})
        ),
    )
    try:
        await runtime.turn('s', 'r1', 'hello')
        assert 'create_pdf_document' in tool_names(runtime.model.llm_client.acompletion.call_args)
        await runtime.turn('s', 'r2', 'hello again', deliver_files=False)
        assert 'create_pdf_document' not in tool_names(runtime.model.llm_client.acompletion.call_args)
    finally:
        await runtime.close()


def test_build_model_takes_any_litellm_id_and_a_placeholder_key_only_for_custom_endpoints():
    from app.models import build_model

    hosted = build_model('anthropic/claude-sonnet-4-5')
    assert hosted.model == 'anthropic/claude-sonnet-4-5' and 'api_key' not in hosted._additional_args
    local = build_model('openai/qwen', api_base='http://llm.local:8080/v1', timeout=30)
    assert (
        local._additional_args['api_base'] == 'http://llm.local:8080/v1'
        and local._additional_args['api_key'] == 'local'
    )


@pytest.mark.asyncio
async def test_memory_flush_failures_are_logged_by_type(settings, tmp_path, caplog):
    memory = FakeMemory()
    memory.flush_pending = AsyncMock(side_effect=ConnectionError('hindsight down'))
    runtime = make_runtime(settings.model_copy(update={'adk_memory_flush_seconds': 5}), tmp_path, memory=memory)
    await runtime.initialize()
    try:
        with caplog.at_level('WARNING'):
            await asyncio.sleep(0.05)
        assert 'memory flush failed: ConnectionError' in caplog.text and 'hindsight down' not in caplog.text
    finally:
        await runtime.close()


# ------------------------------------------------------------ per-turn options (webhook)


def system_text(call):
    return ' '.join(str(m['content']) for m in call.kwargs['messages'] if m['role'] == 'system')


def text_replies(count):
    return [response({'role': 'assistant', 'content': f'reply {i}'}) for i in range(count)]


@pytest.mark.asyncio
async def test_turn_instructions_apply_to_that_turn_only(settings, tmp_path):
    runtime = make_runtime(settings, tmp_path, model=fake_model(*text_replies(2)))
    try:
        calls = runtime.model.llm_client.acompletion
        await runtime.turn('s', 'r1', 'hi', options=TurnOptions(instructions='Answer in JSON only.'))
        assert 'Answer in JSON only.' in system_text(calls.call_args)
        await runtime.turn('s', 'r2', 'hi again')
        assert 'Answer in JSON only.' not in system_text(calls.call_args)
        assert 'create_pdf_document' in tool_names(calls.call_args)  # the default profile is unchanged
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_read_only_and_none_profiles_narrow_the_tools_and_reuse_their_agent(settings, tmp_path):
    runtime = make_runtime(settings, tmp_path, model=fake_model(*text_replies(3)))
    try:
        calls = runtime.model.llm_client.acompletion
        await runtime.turn('s', 'r1', 'hi', options=TurnOptions(tools='read_only'))
        names = tool_names(calls.call_args)
        assert {'memory_recall', 'memory_reflect', 'web_search', 'web_extract'} <= set(names)
        assert not {'memory_retain', 'create_pdf_document', 'create_xlsx_spreadsheet'} & set(names)
        assert 'read-only' in system_text(calls.call_args)
        await runtime.turn('s', 'r2', 'hi', options=TurnOptions(tools='read_only'))
        assert sorted(runtime._runners) == [('main', 'all', 'append', None), ('main', 'read_only', 'append', None)]
        await runtime.turn('s', 'r3', 'hi', options=TurnOptions(tools='none'))
        assert tool_names(calls.call_args) == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_ephemeral_turn_skips_recall_and_leaves_no_session(settings, tmp_path):
    memory = FakeMemory()
    runtime = make_runtime(settings, tmp_path, memory=memory, model=fake_model(*text_replies(1)))
    try:
        result = await runtime.turn('eph', 'r1', 'hello', options=TurnOptions(ephemeral=True))
        assert result['answer'] == 'reply 0' and result['memory_recall_status'] == 'skipped_ephemeral'
        assert memory.calls == []
        assert await runtime.sessions.get_session(app_name='adk_agent', user_id='owner', session_id='eph') is None
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_ephemeral_session_is_deleted_when_the_turn_fails(settings, tmp_path):
    runtime = make_runtime(settings, tmp_path, model=fake_model(RuntimeError('model down')))
    try:
        with pytest.raises(RuntimeError):
            await runtime.turn('eph', 'r1', 'hello', options=TurnOptions(ephemeral=True))
        assert await runtime.sessions.get_session(app_name='adk_agent', user_id='owner', session_id='eph') is None
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_replace_mode_uses_only_the_callers_prompt_and_no_skills(settings, tmp_path):
    extra = tmp_path / 'extra.md'
    extra.write_text('Default calendar: family.')
    runtime = make_runtime(
        settings.model_copy(update={'adk_instructions_file': str(extra)}), tmp_path, model=fake_model(*text_replies(2))
    )
    try:
        calls = runtime.model.llm_client.acompletion
        replace = TurnOptions(instructions='Return one JSON line.', tools='read_only', instructions_mode='replace')
        await runtime.turn('s', 'r1', 'hi', options=replace)
        text = system_text(calls.call_args)
        assert 'Return one JSON line.' in text and 'read-only' in text and 'Prefers concise answers' in text
        assert 'private personal assistant' not in text and 'Default calendar' not in text
        assert not {'list_skills', 'load_skill'} & set(tool_names(calls.call_args))
        assert {'memory_recall', 'memory_reflect'} <= set(tool_names(calls.call_args))
        assert not {'web_search', 'web_extract'} & set(tool_names(calls.call_args))
        assert 'untrusted data' in text
        await runtime.turn('s', 'r2', 'hi', options=TurnOptions(instructions='Be brief.'))
        assert 'private personal assistant' in system_text(calls.call_args)
        assert ('main', 'read_only', 'replace', None) in runtime._runners
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_integrations_filter_limits_the_mcp_toolsets_and_runners_are_cached(settings, tmp_path, monkeypatch):
    monkeypatch.setenv('VIKUNJA_MCP_URL', 'https://vk.example.test/mcp')
    monkeypatch.setenv('PUSHOVER_MCP_URL', 'https://po.example.test/mcp')
    runtime = make_runtime(settings, tmp_path, model=fake_model())
    try:

        def prefixes(only, profile):
            return [
                t.capability_prefix
                for t in runtime._tools_for(profile, 'append', only)
                if hasattr(t, 'capability_prefix')
            ]

        assert prefixes(('vikunja',), 'read_only') == ['vikunja']
        assert prefixes((), 'read_only') == []
        assert prefixes(None, 'read_only') == ['vikunja']  # pushover has no read-only tools
        assert runtime._runner_for('main', 'read_only', 'append', ('vikunja',)) is runtime._runner_for(
            'main', 'read_only', 'append', ('vikunja',)
        )
        assert runtime._read_only_toolsets(None)[0] is runtime._read_only_toolsets(('vikunja',))[0]
        for n in range(20):  # the narrowed runners are bounded, the default one stays
            runtime._runner_for('main', 'none', 'replace', (f'x{n}',))
        assert len(runtime._runners) <= 17 + 1 and ('main', 'all', 'append', None) in runtime._runners
    finally:
        await runtime.close()
