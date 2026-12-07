import pytest
from app.config import Settings
from app.integrations import REGISTRY


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start every test with no agent configuration from the environment.

    CI exposes the real deployment variables (e.g. ADK_TRIGGER_API_TOKEN) to jobs on protected branches,
    so a test must never depend on what the job happens to have set.
    """
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    for integration in REGISTRY:
        monkeypatch.delenv(integration.url_env, raising=False)
        if integration.token_env:
            monkeypatch.delenv(integration.token_env, raising=False)


@pytest.fixture
def settings():
    return Settings(
        adk_api_token='test-token-' + 'x' * 32,
        adk_user_id='owner',
        adk_model='openrouter/test/model',
        adk_database_url='postgresql+asyncpg://adk_agent:dummy@localhost/adk_test',
        hindsight_api_url='http://memory.invalid:8888',
    )
