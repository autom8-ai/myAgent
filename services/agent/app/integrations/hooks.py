"""Python hooks an integration can name in integrations.yaml (`fix_args: <name>`).

A fix_args hook is `(tool_name, args, timezone) -> dict`; the guard merges the returned dict into the
arguments before every call to one of that integration's tools. Register new hooks in HOOKS.
"""

import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DATE_FIELDS = frozenset({'due_date', 'start_date', 'end_date'})
_NAIVE_DATETIME = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$')


def localize_dates(tool_name: str, args: dict, timezone: str) -> dict:
    """Date fields the model wrote without a UTC offset, rewritten with the local offset for `timezone`."""
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return {}
    fixed = {}
    for key in DATE_FIELDS & args.keys():
        value = args[key]
        if isinstance(value, str) and _NAIVE_DATETIME.match(value.strip()):
            parsed = datetime.fromisoformat(value.strip().replace(' ', 'T')).replace(tzinfo=zone)
            offset = parsed.strftime('%z')
            fixed[key] = parsed.strftime('%Y-%m-%dT%H:%M:%S') + offset[:3] + ':' + offset[3:]
    return fixed


HOOKS = {'localize_dates': localize_dates}
