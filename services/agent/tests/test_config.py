import pytest
from app.config import Settings
from pydantic import ValidationError

BASE = dict(
    adk_model='openrouter/a/b',
    adk_api_token='test-token-' + 'x' * 32,
    adk_database_url='postgresql+asyncpg://adk_agent:dummy@localhost/adk_test',
    hindsight_api_url='http://memory.invalid:8888',
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ('ADK_API_TOKEN', 'ADK_TRIGGER_API_TOKEN', 'ADK_MODEL_API_BASE', 'ADK_MAIN_MODEL_TIMEOUT_SECONDS'):
        monkeypatch.delenv(name, raising=False)


def test_any_litellm_model_id_is_accepted_with_optional_endpoint_and_key():
    cfg = Settings(**{**BASE, 'adk_model': 'anthropic/claude-sonnet-4-5'})
    assert cfg.adk_model_api_base is None and cfg.adk_model_api_key is None
    cfg = Settings(**BASE, adk_model_api_base='http://llm.local:8080/v1/', adk_model_api_key='k')
    assert cfg.adk_model_api_base == 'http://llm.local:8080/v1'
    with pytest.raises(ValidationError):
        Settings(**BASE, adk_model_api_base='ftp://llm.local')
    with pytest.raises(ValidationError):
        Settings(**BASE, adk_model_api_base='http://llm.local:notaport')


def test_empty_environment_variables_mean_unset(monkeypatch):
    monkeypatch.setenv('ADK_MODEL_API_BASE', '')
    monkeypatch.setenv('ADK_MAIN_MODEL_TIMEOUT_SECONDS', '')
    monkeypatch.setenv('ADK_TRIGGER_API_TOKEN', '')
    cfg = Settings(**BASE)
    assert cfg.adk_model_api_base is None and cfg.adk_main_model_timeout_seconds is None
    assert cfg.adk_trigger_api_token is None


def test_failure_fallback_requires_a_fallback_model():
    with pytest.raises(ValidationError):
        Settings(**BASE, adk_fallback_on_failure=True)
    Settings(**BASE, adk_fallback_on_failure=True, adk_media_fallback_model='anthropic/claude-haiku')


def test_tokens_must_be_strong_when_set():
    with pytest.raises(ValidationError):
        Settings(**{**BASE, 'adk_api_token': 'short'})
    with pytest.raises(ValidationError):
        Settings(**BASE, adk_trigger_api_token='short')
    assert Settings(**{k: v for k, v in BASE.items() if k != 'adk_api_token'}).adk_api_token is None
    assert Settings(**BASE).adk_timezone == 'UTC'
