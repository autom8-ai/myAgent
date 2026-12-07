import base64

import httpx
import pytest
from app.code_execution import SidecarCodeExecutor
from app.config import Settings
from app.context import _turn
from google.adk.code_executors.code_execution_utils import CodeExecutionInput
from pydantic import ValidationError

URL = 'http://adk-code-runner:8080'


@pytest.fixture
def turn():
    context = {'attachments': [], 'code_files': {}}
    token = _turn.set(context)
    yield context
    _turn.reset(token)


def reply(**changes):
    body = {'exit_code': 0, 'timed_out': False, 'stdout': 'done', 'stderr': '', 'files': [], 'skipped_files': []}
    return httpx.Response(200, json={**body, **changes})


def execute(monkeypatch, result, code='print(1)'):
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx, 'post', post)
    return SidecarCodeExecutor(url=URL).execute_code(None, CodeExecutionInput(code=code)), sent


def output(name, data=b'x'):
    return {'name': name, 'data_base64': base64.b64encode(data).decode()}


def test_sends_turn_files_and_ignores_proxy_settings(monkeypatch, turn):
    turn['code_files']['upload.csv'] = b'a,b'
    _, sent = execute(monkeypatch, reply())
    assert sent[0]['trust_env'] is False and sent[0]['follow_redirects'] is False
    assert sent[0]['json']['files'] == [output('upload.csv', b'a,b')]


def test_output_files_become_attachments_and_reruns_replace_them(monkeypatch, turn):
    execute(monkeypatch, reply(files=[output('chart.png', b'one')]))
    result, _ = execute(monkeypatch, reply(files=[output('chart.png', b'two'), output('evil.sh')]))
    assert turn['attachments'] == [{'name': 'chart.png', 'mime_type': 'image/png', 'data': b'two'}]
    assert 'Files attached to your reply: chart.png' in result.stdout and not result.stderr


@pytest.mark.parametrize(
    'failure',
    [
        httpx.ConnectError('no'),
        httpx.ReadTimeout('slow'),
        httpx.Response(500),
        httpx.Response(429),
        httpx.Response(200, content=b'not json'),
        httpx.Response(200, json={}),
    ],
)
def test_runner_failure_never_runs_locally(monkeypatch, turn, tmp_path, failure):
    marker = tmp_path / 'ran'
    result, _ = execute(monkeypatch, failure, code=f'open({str(marker)!r}, "w")')
    assert 'did not complete' in result.stderr and not marker.exists()


def test_enabling_requires_a_runner_url(settings):
    values = settings.model_dump()
    with pytest.raises(ValidationError, match='ADK_CODE_RUNNER_URL'):
        Settings(**{**values, 'adk_code_execution_enabled': True, 'adk_code_runner_url': None})
    assert settings.adk_code_execution_enabled is False


def test_enabling_requires_an_api_token(settings):
    values = {**settings.model_dump(), 'adk_code_execution_enabled': True, 'adk_code_runner_url': URL}
    Settings(**values)
    with pytest.raises(ValidationError, match='ADK_API_TOKEN'):
        Settings(**{**values, 'adk_api_token': None})
