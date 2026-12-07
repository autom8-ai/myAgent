"""Environment-only settings. Everything the agent reads from the environment is declared here.

Empty variables count as unset (env_ignore_empty), so `FOO=` in a compose file means "not configured".
Provider keys such as OPENROUTER_API_KEY, ANTHROPIC_API_KEY or GEMINI_API_KEY are not settings:
LiteLLM reads them from the environment itself.
"""

from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

MODALITY_TOKENS = frozenset({'text', 'image', 'audio'})
MIN_TOKEN_LENGTH = 32


def parse_modalities(value: str, name: str) -> frozenset[str]:
    tokens = [token.strip() for token in value.split(',')]
    if any(token not in MODALITY_TOKENS for token in tokens):
        raise ValueError(f'{name} must contain only text, image or audio')
    modalities = frozenset(tokens)
    if 'text' not in modalities:
        raise ValueError(f'{name} must include text')
    return modalities


def _check_token(value: SecretStr | None, name: str) -> SecretStr | None:
    if value is not None and len(value.get_secret_value()) < MIN_TOKEN_LENGTH:
        raise ValueError(f'{name} must contain at least {MIN_TOKEN_LENGTH} characters')
    return value


def check_service_url(value: str | None) -> str | None:
    if value is None:
        return None
    message = 'Service URL must be HTTP(S) with a valid port, without credentials, query or fragment'
    url = urlsplit(value)
    try:
        _ = url.port  # raises ValueError for a non-numeric or out-of-range port
    except ValueError:
        raise ValueError(message) from None
    if (
        url.scheme not in ('http', 'https')
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError(message)
    return value.rstrip('/')


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True, extra='ignore', hide_input_in_errors=True)

    # --- API access -------------------------------------------------------------------------------
    # Optional. Unset means /chat, /chat/media and /memory need no authentication (trusted LAN only).
    adk_api_token: SecretStr | None = None
    # Optional credential for /trigger and /webhook (Bearer, X-Webhook-Token or X-Gitlab-Token). Unset disables both.
    adk_trigger_api_token: SecretStr | None = None
    adk_user_id: str = Field(default='owner', min_length=1, max_length=100)

    # --- Models: any LiteLLM model id, e.g. openrouter/<provider>/<model>, anthropic/<model>, ollama/<model> ---
    adk_model: str
    adk_model_api_base: str | None = None  # OpenAI-compatible or other custom endpoint for ADK_MODEL
    adk_model_api_key: SecretStr | None = None  # only when the provider key is not in the environment
    # Seconds the main model may take per model call before the fallback is tried. Unset uses the turn timeout.
    adk_main_model_timeout_seconds: float | None = Field(default=None, ge=5, le=300)
    # Retry a turn on the fallback model when the main model errors or times out.
    adk_fallback_on_failure: bool = False
    # Input types the main model accepts: a comma-separated list of text, image, audio.
    adk_model_input_modalities: str = 'text'
    # Optional second model for turns the main model cannot read (or fails on). Unset disables it.
    adk_media_fallback_model: str | None = None
    adk_fallback_model_api_base: str | None = None
    adk_fallback_model_api_key: SecretStr | None = None
    adk_media_fallback_input_modalities: str = 'text,image'

    # --- Storage and memory -----------------------------------------------------------------------
    adk_database_url: SecretStr
    hindsight_api_url: str
    hindsight_api_key: SecretStr | None = None
    hindsight_bank_prefix: str = 'adk-agent'
    adk_memory_flush_seconds: float = Field(default=15, ge=5, le=300)

    # --- Integrations. MCP URLs and tokens are read from the environment by integrations.yaml, see
    # app/integrations/__init__.py; only values other code needs are settings. ------------------------
    vikunja_default_project: str | None = Field(default=None, max_length=100)
    searxng_url: str | None = None
    firecrawl_api_url: str | None = None

    # --- Limits and behaviour ----------------------------------------------------------------------
    adk_turn_timeout_seconds: float = Field(default=240, ge=10, le=300)
    adk_tool_timeout_seconds: float = Field(default=30, ge=1, le=60)
    adk_mcp_tools_cache_seconds: float = Field(default=300, ge=0, le=86400)  # how long a server's tool list is reused
    adk_mcp_failure_backoff_seconds: float = Field(default=300, ge=0, le=86400)  # skip a server that failed listing
    adk_max_llm_calls: int = Field(default=50, ge=1, le=50)
    adk_max_output_tokens: int = Field(default=8192, ge=128, le=16384)
    adk_timezone: str = 'UTC'  # zone assumed for dates the model sends without a UTC offset
    # Optional file whose text is appended to the agent instruction (personal defaults, conventions).
    adk_instructions_file: str | None = None

    # --- Code execution (runs only in the separate adk-code-runner container) -------------------------
    adk_code_execution_enabled: bool = False
    adk_code_runner_url: str | None = None
    adk_code_timeout_seconds: int = Field(default=30, ge=1, le=60)

    @field_validator('adk_api_token', 'adk_trigger_api_token')
    @classmethod
    def strong_token(cls, value: SecretStr | None, info) -> SecretStr | None:
        return _check_token(value, info.field_name.upper())

    @field_validator(
        'adk_model_api_base',
        'adk_fallback_model_api_base',
        'hindsight_api_url',
        'searxng_url',
        'firecrawl_api_url',
        'adk_code_runner_url',
    )
    @classmethod
    def service_url(cls, value: str | None) -> str | None:
        return check_service_url(value)

    @field_validator('adk_model_input_modalities', 'adk_media_fallback_input_modalities')
    @classmethod
    def valid_modalities(cls, value: str, info) -> str:
        parse_modalities(value, info.field_name.upper())
        return value

    @field_validator('adk_timezone')
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('ADK_TIMEZONE must be an IANA zone name such as UTC or Europe/Paris') from None
        return value

    @field_validator('adk_database_url')
    @classmethod
    def postgres_async(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
            valid = url.drivername == 'postgresql+asyncpg' and bool(url.database)
        except (ArgumentError, ValueError):
            valid = False
        if not valid:
            raise ValueError('ADK_DATABASE_URL must use postgresql+asyncpg and name a database')
        return value

    @model_validator(mode='after')
    def consistent_options(self):
        if self.adk_fallback_on_failure and self.adk_media_fallback_model is None:
            raise ValueError('ADK_FALLBACK_ON_FAILURE requires ADK_MEDIA_FALLBACK_MODEL')
        if self.adk_code_execution_enabled and not self.adk_code_runner_url:
            raise ValueError('ADK_CODE_EXECUTION_ENABLED requires ADK_CODE_RUNNER_URL')
        if self.adk_code_execution_enabled and self.adk_api_token is None:
            raise ValueError(
                'ADK_CODE_EXECUTION_ENABLED requires ADK_API_TOKEN: the code sandbox shares a network with the agent'
            )
        return self
