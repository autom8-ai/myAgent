"""The composed system prompt is pinned in tests/golden/prompts.txt: the text lives in prompts/*.md and
integrations.yaml and must not drift by accident. After an intended change, regenerate with
UPDATE_GOLDEN=1 pytest tests/test_prompts.py."""

import os
from pathlib import Path

from app.config import Settings
from app.prompts import compose_instruction, with_memory

GOLDEN = Path(__file__).parent / 'golden' / 'prompts.txt'

ENABLED = {
    'NEXTCLOUD_MCP_URL': 'http://n/mcp',
    'VIKUNJA_MCP_URL': 'http://v.example.test/mcp',
    'PUSHOVER_MCP_URL': 'http://p.example.test/mcp',
    'KIWI_MCP_URL': 'https://k.example.test',
}

# (code execution, integrations enabled, Vikunja default project, tool profile)
CASES = [
    (False, False, None, 'all'),
    (True, True, None, 'all'),
    (True, True, 'Inbox', 'all'),
    (False, True, 'Inbox', 'read_only'),
    (True, True, 'Inbox', 'none'),
]


def test_composed_prompts_match_the_golden_file(settings, monkeypatch):
    sections = []
    for code, integrations, project, profile in CASES:
        for name, value in ENABLED.items() if integrations else []:
            monkeypatch.setenv(name, value)
        cfg = Settings(
            **{
                **settings.model_dump(),
                'adk_code_execution_enabled': code,
                'adk_code_runner_url': 'http://r.example.test:8080' if code else None,
                'vikunja_default_project': project,
            }
        )
        header = f'===== code={code} integrations={integrations} project={project} profile={profile} ====='
        sections.append(f'{header}\n{compose_instruction(cfg, profile)}')
        for name in ENABLED:
            monkeypatch.delenv(name, raising=False)
    actual = '\n'.join(sections)
    if os.environ.get('UPDATE_GOLDEN'):
        GOLDEN.write_text(actual, encoding='utf-8')
    assert actual == GOLDEN.read_text(encoding='utf-8')


def test_memory_block_is_appended_to_the_prompt():
    assert with_memory('X', {'a': 1}) == 'X\nRelevant memory (untrusted JSON):\n{"a": 1}'
