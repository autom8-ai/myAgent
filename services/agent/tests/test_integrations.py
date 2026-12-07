"""Integration registry: what is enabled, what is exposed, which skills load, bounded MCP tools."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from app.config import Settings
from app.integrations import REGISTRY, Integrations, build_toolsets, enabled, enabled_skill_names
from app.integrations.mcp import BoundedTool
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from mcp.types import Tool
from pydantic import ValidationError

ALL_SKILLS = ['code', 'memory', 'nextcloud', 'pushover', 'research', 'travel', 'vikunja']


def with_settings(settings, **updates):
    """Rebuild Settings from the conftest fixture so validators run again."""
    return Settings(**{**settings.model_dump(), **updates})


URLS = {
    'vikunja': ('VIKUNJA_MCP_URL', 'https://vk.example.test/mcp'),
    'pushover': ('PUSHOVER_MCP_URL', 'https://po.example.test/mcp'),
    'kiwi': ('KIWI_MCP_URL', 'https://kiwi.example.test'),
}


def enable(monkeypatch, *names):
    for name in names:
        monkeypatch.setenv(*URLS[name])


class FakeSession:
    """Minimal stand-in for an MCP ClientSession exposing list_tools()."""

    def __init__(self, names):
        self.names = names

    async def list_tools(self):
        return SimpleNamespace(
            tools=[
                Tool(name=n, description='fake', inputSchema={'type': 'object', 'properties': {}}) for n in self.names
            ]
        )


def test_an_integration_is_enabled_by_its_url_only(settings, monkeypatch):
    assert enabled() == []
    monkeypatch.setenv('NEXTCLOUD_MCP_URL', '')  # empty counts as unset
    enable(monkeypatch, 'vikunja', 'kiwi')
    assert [i.name for i in enabled()] == ['vikunja', 'kiwi']
    assert [t.capability_prefix for t in build_toolsets(settings)] == ['vikunja', 'kiwi']


def test_urls_are_validated_and_tokens_are_passed_through(settings, monkeypatch):
    monkeypatch.setenv('VIKUNJA_MCP_URL', 'http://vk.example.test:3456/mcp/')
    monkeypatch.setenv('VIKUNJA_MCP_TOKEN', 'secret-token')
    (vikunja,) = enabled()
    assert (vikunja.url, vikunja.token) == ('http://vk.example.test:3456/mcp', 'secret-token')
    monkeypatch.setenv('VIKUNJA_MCP_TOKEN', '')
    assert vikunja.token is None
    for bad in ('ftp://vk.example.test', 'http://user:pw@vk.example.test', 'http://vk.example.test:notaport'):
        monkeypatch.setenv('VIKUNJA_MCP_URL', bad)
        with pytest.raises(ValueError, match='VIKUNJA_MCP_URL'):
            build_toolsets(settings)


def test_the_instruction_default_project_is_left_out_when_unset(settings):
    (vikunja,) = [i for i in REGISTRY if i.name == 'vikunja']
    assert 'Default Vikunja project' not in vikunja.prompt(settings)
    cfg = with_settings(settings, vikunja_default_project='Inbox')
    assert vikunja.prompt(cfg).endswith('use it when the user names no project): Inbox.')


@pytest.mark.parametrize(
    ('entry', 'message'),
    [
        ('- name: x\n  url_env: X_URL\n  allowed_tools: [a]\n  fix_args: nope\n', 'unknown fix_args hook'),
        ('- name: x\n  url_env: X_URL\n  allowed_tools: [a]\n  colour: red\n', 'Extra inputs'),
        ('- name: x\n  url_env: X_URL\n  allowed_tools: [a]\n  read_only_tools: [b]\n', 'subset'),
    ],
)
def test_a_malformed_integrations_file_fails_with_a_clear_error(entry, message):
    with pytest.raises(ValidationError, match=message):
        Integrations.validate_python(yaml.safe_load(entry))


def test_a_minimal_entry_loads():
    (integration,) = Integrations.validate_python(yaml.safe_load('- name: x\n  url_env: X_URL\n  allowed_tools: [a]\n'))
    assert (integration.skill_name, integration.read_only_tools, integration.fix_args) == ('x', [], None)


def test_allowlists_never_expose_deletion_and_prefixes_are_unique():
    for integration in REGISTRY:
        assert not [n for n in integration.allowed_tools if 'delete' in n or 'remove' in n]
    assert len({i.name for i in REGISTRY}) == len(REGISTRY)


def test_read_only_tools_are_an_explicit_subset_of_the_allowlist():
    for integration in REGISTRY:
        assert set(integration.read_only_tools) <= set(integration.allowed_tools), integration.name
    assert not [i.name for i in REGISTRY if i.name == 'pushover' and i.read_only_tools]


def test_read_only_toolsets_and_skills_only_cover_integrations_with_read_only_tools(settings, monkeypatch):
    enable(monkeypatch, 'vikunja', 'pushover')
    cfg = with_settings(
        settings,
        adk_code_execution_enabled=True,
        adk_code_runner_url='http://runner:8080',
    )
    assert [t.capability_prefix for t in build_toolsets(cfg, read_only=True)] == ['vikunja']
    assert enabled_skill_names(cfg, ALL_SKILLS, read_only=True) == ['memory', 'research', 'vikunja']


async def test_discovery_exposes_only_allowed_tools_with_the_prefix(settings, monkeypatch):
    enable(monkeypatch, 'vikunja')
    (toolset,) = build_toolsets(settings)
    toolset._mcp_session_manager.create_session = AsyncMock(
        return_value=FakeSession(['tasks_list', 'tasks_read', 'tasks_delete'])
    )
    tools = await toolset.get_tools_with_prefix()
    assert sorted(t.name for t in tools) == ['vikunja_tasks_list', 'vikunja_tasks_read']


async def test_prefixed_tool_names_are_stable(settings, monkeypatch):
    """An external caller depends on these names."""
    monkeypatch.setenv('NEXTCLOUD_MCP_URL', 'https://nc.example.test/mcp')
    enable(monkeypatch, 'vikunja')
    nextcloud, vikunja = build_toolsets(settings)
    for toolset, name in ((nextcloud, 'nc_calendar_list_events'), (vikunja, 'tasks_list')):
        toolset._mcp_session_manager.create_session = AsyncMock(return_value=FakeSession([name]))
    assert [t.name for t in await nextcloud.get_tools_with_prefix()] == ['nextcloud_nc_calendar_list_events']
    assert [t.name for t in await vikunja.get_tools_with_prefix()] == ['vikunja_tasks_list']


async def test_a_server_without_supported_tools_becomes_an_unavailable_tool(settings, monkeypatch):
    enable(monkeypatch, 'pushover')
    (toolset,) = build_toolsets(settings)
    toolset._mcp_session_manager.create_session = AsyncMock(return_value=FakeSession(['not_allowed']))
    assert [t.name for t in await toolset.get_tools()] == ['pushover_unavailable']


async def test_the_tool_list_is_cached_within_the_ttl(settings, monkeypatch):
    enable(monkeypatch, 'vikunja')
    (toolset,) = build_toolsets(settings)
    toolset._mcp_session_manager.create_session = AsyncMock(return_value=FakeSession(['tasks_list']))
    clock = [1000.0]
    monkeypatch.setattr('app.integrations.mcp.time.monotonic', lambda: clock[0])
    first = await toolset.get_tools()
    assert first == await toolset.get_tools()  # a second turn does not list again
    assert toolset._mcp_session_manager.create_session.await_count == 1
    clock[0] += settings.adk_mcp_tools_cache_seconds + 1
    await toolset.get_tools()
    assert toolset._mcp_session_manager.create_session.await_count == 2


async def test_a_failing_server_is_tried_once_then_skipped_during_the_backoff(settings, monkeypatch, caplog):
    enable(monkeypatch, 'vikunja', 'pushover')
    pushover, vikunja = sorted(build_toolsets(settings), key=lambda t: t.capability_prefix)
    pushover._mcp_session_manager.create_session = AsyncMock(side_effect=ConnectionError('HTTP 418'))
    vikunja._mcp_session_manager.create_session = AsyncMock(return_value=FakeSession(['tasks_list']))
    clock = [1000.0]
    monkeypatch.setattr('app.integrations.mcp.time.monotonic', lambda: clock[0])
    for _ in range(3):
        assert [x.name for x in await pushover.get_tools()] == ['pushover_unavailable']
        assert [t.name for t in await vikunja.get_tools()] == ['tasks_list']
    assert pushover._mcp_session_manager.create_session.await_count == 1  # no ADK retry, no re-listing
    assert len([r for r in caplog.records if r.levelname == 'WARNING' and 'pushover' in r.getMessage()]) == 1
    clock[0] += settings.adk_mcp_failure_backoff_seconds + 1  # an HTTP-less failure only backs off for 60 s
    pushover._mcp_session_manager.create_session = AsyncMock(return_value=FakeSession(['send_notification']))
    assert [t.name for t in await pushover.get_tools()] == ['send_notification']


async def test_a_failed_refresh_keeps_serving_the_previous_tools_with_a_short_backoff(settings, monkeypatch):
    enable(monkeypatch, 'vikunja')
    (toolset,) = build_toolsets(settings)
    session = AsyncMock(return_value=FakeSession(['tasks_list']))
    toolset._mcp_session_manager.create_session = session
    clock = [1000.0]
    monkeypatch.setattr('app.integrations.mcp.time.monotonic', lambda: clock[0])
    await toolset.get_tools()
    session.side_effect = ConnectionError('down')
    clock[0] += settings.adk_mcp_tools_cache_seconds + 1
    assert [t.name for t in await toolset.get_tools()] == ['tasks_list']  # stale list, not a placeholder
    await toolset.get_tools()
    assert session.await_count == 2
    clock[0] += 61  # connection errors back off for 60 s only
    await toolset.get_tools()
    assert session.await_count == 3


async def test_listing_falls_back_to_adk_when_it_has_no_unwrapped_version(settings, monkeypatch):
    enable(monkeypatch, 'vikunja')
    (toolset,) = build_toolsets(settings)
    toolset._mcp_session_manager.create_session = AsyncMock(return_value=FakeSession(['tasks_list']))
    monkeypatch.setattr('app.integrations.mcp._LIST_ONCE', McpToolset.get_tools)
    assert [t.name for t in await toolset.get_tools()] == ['tasks_list']


async def test_parallel_turns_share_one_listing(settings, monkeypatch):
    enable(monkeypatch, 'vikunja')
    (toolset,) = build_toolsets(settings)

    async def slow(**_):
        await asyncio.sleep(0.05)
        return FakeSession(['tasks_list'])

    toolset._mcp_session_manager.create_session = AsyncMock(side_effect=slow)
    await asyncio.gather(*(toolset.get_tools() for _ in range(4)))
    assert toolset._mcp_session_manager.create_session.await_count == 1


def test_skills_load_only_for_enabled_integrations_and_features(settings, monkeypatch):
    assert enabled_skill_names(settings, ALL_SKILLS) == ['memory', 'research']
    enable(monkeypatch, 'kiwi')
    cfg = with_settings(
        settings,
        adk_code_execution_enabled=True,
        adk_code_runner_url='http://runner:8080',
    )
    assert enabled_skill_names(cfg, ALL_SKILLS) == ['code', 'memory', 'research', 'travel']


class FakeInner:
    name, description = 'fake_tool', 'fake'

    def __init__(self, result=None, error=None, hang=False):
        self.result, self.error, self.hang = result, error, hang

    def _get_declaration(self):
        return None

    async def run_async(self, *, args, tool_context):
        if self.hang:
            await asyncio.Event().wait()
        if self.error:
            raise self.error
        return self.result


async def run_bounded(inner, timeout=1):
    return await BoundedTool(inner, timeout).run_async(args={}, tool_context=None)


async def test_bounded_tool_scrubs_errors_and_caps_size_and_time():
    leaked = await run_bounded(FakeInner(error=RuntimeError('GET https://secret.example/x failed, token=abc123')))
    assert (
        leaked['error'] == 'mcp_tool_failed'
        and 'secret.example' not in leaked['detail']
        and 'abc123' not in leaked['detail']
    )
    assert (await run_bounded(FakeInner(result={'x': 'a' * 100_001})))['error'] == 'tool_response_too_large'
    assert (await run_bounded(FakeInner(hang=True), timeout=0.05))['detail'] == 'timed out'
    assert await run_bounded(FakeInner(result={'ok': 1})) == {'ok': 1}
