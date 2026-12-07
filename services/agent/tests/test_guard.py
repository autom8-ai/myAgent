"""Tool guard: loop caps, repeated calls, argument checks and Vikunja date fixes."""

from types import SimpleNamespace

import pytest
from app.guard import ToolGuard, ToolLoopError
from app.integrations.hooks import localize_dates


class FakeTool:
    def __init__(self, name, required=()):
        self.name = name
        self._required = list(required)

    def _get_declaration(self):
        return SimpleNamespace(parameters=SimpleNamespace(required=self._required))


def ctx(invocation='turn-1'):
    return SimpleNamespace(invocation_id=invocation)


def call(guard, name, args, required=(), invocation='turn-1'):
    return guard.before_tool(FakeTool(name, required), args, ctx(invocation))


def test_first_calls_pass():
    assert call(ToolGuard(), 'vikunja_tasks_list', {'filter': 'done = false'}) is None


def test_third_identical_call_is_refused_but_a_changed_call_passes():
    guard = ToolGuard()
    args = {'task': 11, 'due_date': '2026-11-03T20:00:00-05:00'}
    assert call(guard, 'vikunja_tasks_update', dict(args)) is None
    assert call(guard, 'vikunja_tasks_update', dict(args)) is None
    refused = call(guard, 'vikunja_tasks_update', dict(args))
    assert refused['error'] == 'tool_call_refused' and 'exact arguments' in refused['detail']
    assert call(guard, 'vikunja_tasks_update', {'task': 11, 'title': 'x'}) is None


def test_memory_recall_is_capped_at_three_per_turn_and_resets_per_turn():
    guard = ToolGuard()
    assert [call(guard, 'memory_recall', {'query': f'q{i}'}) for i in range(3)] == [None] * 3
    assert call(guard, 'memory_recall', {'query': 'q4'})['error'] == 'tool_call_refused'
    assert call(guard, 'memory_recall', {'query': 'q4'}, invocation='turn-2') is None


def test_other_tools_allow_bulk_work_up_to_the_default_cap():
    guard = ToolGuard()
    for i in range(20):
        assert call(guard, 'nextcloud_nc_calendar_create_event', {'title': f'event {i}'}) is None
    assert call(guard, 'nextcloud_nc_calendar_create_event', {'title': 'one more'})['error'] == 'tool_call_refused'


def test_missing_required_argument_is_named():
    refused = call(
        ToolGuard(),
        'nextcloud_nc_calendar_create_event',
        {'title': 'x'},
        required=['title', 'calendar_name', 'start_datetime'],
    )
    assert 'calendar_name, start_datetime' in refused['detail']


def test_update_without_any_field_to_change_is_refused():
    guard = ToolGuard()
    args = {'calendar_name': 'c', 'event_uid': 'u', 'etag': '"e"'}
    assert 'without any field to change' in call(guard, 'nextcloud_nc_calendar_update_event', args)['detail']
    assert call(guard, 'nextcloud_nc_calendar_update_event', {**args, 'title': 'New'}) is None


def test_persistent_loop_aborts_the_turn_only_when_escalating():
    guard = ToolGuard(escalate=True)
    for _ in range(2):
        call(guard, 'vikunja_tasks_list', {})
    assert call(guard, 'vikunja_tasks_list', {})['error'] == 'tool_call_refused'
    with pytest.raises(ToolLoopError):
        call(guard, 'vikunja_tasks_list', {})
    calm = ToolGuard(escalate=False)
    for _ in range(10):
        call(calm, 'vikunja_tasks_list', {})
    assert calm.blocks('turn-1') == 8


def test_vikunja_naive_datetime_gets_the_local_offset():
    guard = ToolGuard('America/New_York')
    args = {'title': 't', 'due_date': '2026-11-03T20:00:00'}
    assert call(guard, 'vikunja_tasks_create', args) is None
    assert args['due_date'] == '2026-11-03T20:00:00-05:00'
    summer = {'due_date': '2026-07-03 20:00'}
    call(guard, 'vikunja_tasks_create', summer)
    assert summer['due_date'] == '2026-07-03T20:00:00-04:00'


def test_dates_with_an_offset_and_other_tools_are_left_alone():
    assert localize_dates('vikunja_tasks_create', {'due_date': '2026-11-03T20:00:00Z'}, 'America/New_York') == {}
    args = {'start_datetime': '2026-11-03T20:00:00'}
    call(ToolGuard(), 'nextcloud_nc_calendar_create_event', args)
    assert args['start_datetime'] == '2026-11-03T20:00:00'


def test_unknown_timezone_changes_nothing():
    assert localize_dates('vikunja_tasks_create', {'due_date': '2026-11-03T20:00:00'}, 'Nowhere/Land') == {}
