"""Entry point: `python -m bridges telegram|slack` loads that adapter's config and runs it."""

import asyncio
import contextlib
import logging
import os
import sys
from types import ModuleType

from bridges import slack, telegram
from bridges.core import AdkClient, Bridge, ConfigError, SessionCounters

ADAPTERS: dict[str, ModuleType] = {'telegram': telegram, 'slack': slack}


async def serve(adapter: ModuleType, config) -> None:
    async with AdkClient.from_config(config.core) as adk:
        bridge = Bridge(adk, config.allowed_users, SessionCounters(config.core.state_path))
        await adapter.run(config, bridge)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    # These libraries log request URLs at INFO, and Telegram's URL contains the bot token.
    for name in ('httpx', 'httpcore', 'slack_bolt', 'slack_sdk'):
        logging.getLogger(name).setLevel(logging.WARNING)
    if len(argv) != 2 or argv[1] not in ADAPTERS:
        print(f'usage: python -m bridges {"|".join(ADAPTERS)}', file=sys.stderr)
        return 2
    adapter = ADAPTERS[argv[1]]
    try:
        config = adapter.Config.from_env(os.environ)
    except ConfigError as error:
        logging.getLogger(__name__).error('%s', error)
        return 1
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(adapter, config))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
