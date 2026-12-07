"""Integrations: optional MCP servers the agent can use, declared in integrations.yaml.

Each entry names an environment variable holding the server URL; the integration is enabled when that
variable is set (empty counts as unset). Adding one is a YAML-only change, see docs/extending.md. The file
is validated once at import, so a malformed entry or an unknown hook stops the agent at start-up.
"""

import os
import string
from collections.abc import Iterable
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, TypeAdapter, model_validator

from ..config import Settings, check_service_url
from .hooks import HOOKS
from .mcp import BoundedMcpToolset

INTEGRATIONS_FILE = Path(__file__).resolve().parent.parent.parent / 'integrations.yaml'


class Integration(BaseModel, frozen=True, extra='forbid'):
    name: str = Field(pattern=r'^[a-z][a-z0-9_]*$')  # MCP tool prefix, e.g. "vikunja" exposes vikunja_tasks_list
    url_env: str = Field(pattern=r'^[A-Z][A-Z0-9_]*$')  # environment variable holding the MCP URL; set means enabled
    token_env: str | None = Field(None, pattern=r'^[A-Z][A-Z0-9_]*$')  # holds the bearer token, if any
    allowed_tools: list[str] = Field(min_length=1)
    # Subset of allowed_tools that only read or search. Explicit, never guessed from names: a turn with
    # tools="read_only" gets exactly these. Leave empty when nothing is safe to expose.
    read_only_tools: list[str] = []
    skill: str = ''  # skill directory covering this integration; defaults to name
    instruction: str = ''  # system-prompt text, used only when enabled; see prompt()
    fix_args: str | None = None  # name of a hook in hooks.py

    @model_validator(mode='after')
    def consistent(self):
        if not set(self.read_only_tools) <= set(self.allowed_tools):
            raise ValueError('read_only_tools must be a subset of allowed_tools')
        if self.fix_args is not None and self.fix_args not in HOOKS:
            raise ValueError(f'unknown fix_args hook {self.fix_args!r}; known hooks: {sorted(HOOKS)}')
        return self

    @property
    def url(self) -> str | None:
        """The validated MCP URL, or None when the variable is unset or empty. Raises ValueError if invalid."""
        value = os.environ.get(self.url_env)
        if not value:
            return None
        try:
            return check_service_url(value)
        except ValueError as error:
            raise ValueError(f'{self.url_env}: {error}') from None

    @property
    def token(self) -> str | None:
        return (os.environ.get(self.token_env) or None) if self.token_env else None

    def enabled(self) -> bool:
        return self.url is not None

    def prompt(self, settings: Settings) -> str:
        """The instruction's lines joined by a space. A line whose {setting} placeholder is unset is left out."""
        lines = []
        for line in self.instruction.splitlines():
            values = {field: getattr(settings, field) for _, field, _, _ in string.Formatter().parse(line) if field}
            if all(values.values()):
                lines.append(line.format(**values))
        return ' '.join(lines)

    @property
    def skill_name(self) -> str:
        return self.skill or self.name


Integrations = TypeAdapter(list[Integration])
REGISTRY: list[Integration] = Integrations.validate_python(
    yaml.safe_load(INTEGRATIONS_FILE.read_text(encoding='utf-8'))
)
if len({i.name for i in REGISTRY}) != len(REGISTRY):
    raise ValueError('integrations.yaml: integration names must be unique')


def enabled(only: Iterable[str] | None = None) -> list[Integration]:
    """Enabled integrations; `only` (names) narrows them, None keeps all."""
    return [i for i in REGISTRY if i.enabled() and (only is None or i.name in only)]


def build_toolsets(
    settings: Settings, *, read_only: bool = False, only: Iterable[str] | None = None
) -> list[BoundedMcpToolset]:
    """One bounded MCP toolset per enabled integration; read_only keeps each one's read_only_tools."""
    toolsets = []
    for integration in enabled(only):
        allowed = integration.read_only_tools if read_only else integration.allowed_tools
        if not allowed:
            continue
        toolsets.append(
            BoundedMcpToolset(
                url=integration.url,
                token=integration.token,
                allowed=list(allowed),
                prefix=integration.name,
                timeout=settings.adk_tool_timeout_seconds,
                cache_seconds=settings.adk_mcp_tools_cache_seconds,
                backoff_seconds=settings.adk_mcp_failure_backoff_seconds,
            )
        )
    return toolsets


def enabled_skill_names(
    settings: Settings, available: Iterable[str], *, read_only: bool = False, only: Iterable[str] | None = None
) -> list[str]:
    """The skills to load: those not tied to an integration, plus those whose integration is enabled.

    `code` needs code execution. `memory` and `research` belong to no integration and always load.
    read_only keeps only skills of integrations that expose read-only tools, and never `code`.
    """
    tied = {integration.skill_name for integration in REGISTRY}
    active = {integration.skill_name for integration in enabled(only) if not read_only or integration.read_only_tools}
    if settings.adk_code_execution_enabled and not read_only:
        active.add('code')
    else:
        tied.add('code')
    return [name for name in available if name not in tied or name in active]
