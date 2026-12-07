# Deployment

Prerequisites for any Docker deployment: Docker Engine 28 or newer and Docker Compose 2.24 or newer. The stack also needs a reachable Hindsight memory server and a model API key. See [configuration.md](configuration.md) for every variable.

## Local run with Compose

```bash
cp .env.example .env && chmod 600 .env
# set COMPOSE_PROFILES=postgres, HINDSIGHT_API_URL, a model key, SEARXNG_SECRET (see README)
docker compose up -d --build --wait
curl -s localhost:18080/health/ready
```

`--wait` returns once the services with health checks are healthy. The agent is published on `127.0.0.1:18080`, so only this machine can reach it. With no `ADK_API_TOKEN` there is no authentication, which is fine on loopback.

## Local run without Docker for the agent

The agent reads only environment variables (it does not load `.env` itself), so export them first. It needs a PostgreSQL it can reach; the bundled one publishes no port, so run your own for development:

```bash
docker run -d --name adk-dev-pg -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=adk -e POSTGRES_PASSWORD=adk -e POSTGRES_DB=adk postgres:16.16-bookworm

cd services/agent
uv sync --frozen
export ADK_MODEL=openrouter/<provider>/<model> OPENROUTER_API_KEY=<key>
export ADK_DATABASE_URL=postgresql+asyncpg://adk:adk@127.0.0.1:5432/adk
export HINDSIGHT_API_URL=http://<hindsight-host>:8888
export SEARXNG_URL=http://<searxng-host>:8080      # optional
uv run uvicorn app.main:app --port 8080
```

The `skills/` folder is found relative to the code, so run from `services/agent`.

## LAN deployment with Compose

To let other machines on a trusted network call the API:

1. Generate tokens: `openssl rand -hex 32` for `ADK_API_TOKEN` (and for `ADK_TRIGGER_API_TOKEN` if you use `/webhook` or `/trigger`). They must be at least 32 characters.
2. In `.env`:

   ```bash
   ADK_BIND=0.0.0.0
   ADK_PORT=18080
   ADK_API_TOKEN=<token>
   ```

3. `docker compose up -d --build --wait`.
4. Call it with `Authorization: Bearer <token>`.

The API has no TLS and no rate limiting. Keep it on a trusted network, behind a firewall, or put a reverse proxy with TLS in front. Do not expose it to the internet.

## Enabling profiles

Add to `COMPOSE_PROFILES` in `.env` (comma separated), then run `docker compose up -d --build --wait` again.

| Profile | Steps |
|---|---|
| `postgres` | Nothing else: the agent's default `ADK_DATABASE_URL` points at the bundled database. Change `POSTGRES_PASSWORD` if you want a non-default password (the default URL follows `POSTGRES_*`) |
| `code` | Set `ADK_CODE_EXECUTION_ENABLED=true` and a strong `ADK_API_TOKEN` (the agent refuses to start without it) |
| `telegram` | Create a bot with BotFather. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USERS` (numeric user ids). Run only one instance per bot token |
| `slack` | Create a Slack app with Socket Mode. Set `SLACK_APP_TOKEN` (`xapp-`), `SLACK_BOT_TOKEN` (`xoxb-`), `SLACK_ALLOWED_USERS`. The app needs a `/new` slash command, message events (DMs, channels you use) and `app_mention` |

Bridge behavior: Telegram works in private chats only; `/new` starts a fresh conversation. Slack replies in DMs, to `@mentions`, and to un-tagged replies in threads the bot has joined; conversations are per thread. Both fail closed on an empty allowlist.

## Bundled versus existing PostgreSQL

**Existing server.** Do not enable the `postgres` profile. Set in `.env`:

```bash
ADK_DATABASE_URL=postgresql+asyncpg://user:password@db-host:5432/dbname
```

The driver must be `postgresql+asyncpg` and a database name is required. URL-encode special characters in the password. The role needs to create tables: the agent creates its tables on start (ADK session tables, `adk_turn_receipts`, `adk_memory_outbox`). The database must be reachable from inside the agent container.

**Bundled server.** Enable the `postgres` profile and leave `ADK_DATABASE_URL` unset. Data lives in the `postgres-data` volume.

### Migrating an existing database into the bundled one

Restore before the agent first starts against the new database, because the agent creates empty tables at start-up and a restore over them would conflict.

```bash
# 1. Dump from the old server (custom format)
pg_dump -h <old-host> -U <old-user> -Fc <old-db> > adk.dump

# 2. Enable the profile in .env: COMPOSE_PROFILES=postgres, and unset ADK_DATABASE_URL
#    (or point it at postgresql+asyncpg://adk:adk@postgres:5432/adk)

# 3. Start only the database and restore
docker compose up -d postgres
docker compose exec -T postgres pg_restore -U adk -d adk --no-owner < adk.dump

# 4. Start the rest
docker compose up -d --build --wait
```

Stop the old agent first so nothing writes during the dump. Use the user and database names from your `POSTGRES_*` values if you changed them.

## Deploying from a host

On the machine that runs the stack, from a checkout of this repository:

```bash
git pull
docker compose up -d --build --remove-orphans --wait
```

Settings come from `.env` (secrets, host-specific URLs, `COMPOSE_PROFILES`, `ADK_PORT`, `ADK_BIND`) and from `ADK_CONFIG_DIR/assistant.env` (non-secret configuration). To layer extra services, ports or mounts, put them in your own compose file and set `COMPOSE_FILE=compose.yaml:path/to/overlay.yaml` in `.env`; Compose reads `COMPOSE_FILE` itself, so no `-f` flag is needed.

Continuous integration (`.github/workflows/ci.yml`) only lints and runs the tests. It does not deploy anything and uses no secrets.

### Code-runner smoke test

When the `code` profile is on, you can run the following from a second container on the `code` network, the way the agent would call the runner:

```bash
docker compose run --rm -T --no-deps code-runner \
  python -I /runner/smoke.py http://code-runner:8080 http://agent:8080
```

`services/code-runner/runner/smoke.py` sends code to the runner and checks, in order: the scientific libraries load and produce output files; the sandbox runs as non-root with no secret-like environment variables, a read-only root, no DNS, no default route, no reachable gateway or public address, no readable `/proc/1/environ`, no capabilities; the runner refuses a call from its own address (403); and, because an agent URL was given, **sandboxed code that calls the agent's `/chat` gets 401 or no connection, never 200**. Finally it checks that background processes, shared memory and temp files left by one run are gone before the next. Any failure means the sandbox is not isolated; do not use code execution until it is fixed.

## Upgrading

```bash
git pull
docker compose up -d --build --wait
```

- Images are rebuilt from the lock files. The PostgreSQL image and the SearXNG image are pinned to exact tags in `compose.yaml`; bump them deliberately.
- The agent creates missing tables at start-up. This repository has no schema migration tooling, so take a database backup before upgrading across ADK versions.
- Changes to `instructions.md` need only `docker compose restart agent`. Changes to environment variables need `docker compose up -d` so containers are recreated.

## Backups

Compose project name is `adk-assistant`, so volumes are named `adk-assistant_<volume>`.

| Volume | Contents | Back up? |
|---|---|---|
| `postgres-data` (profile `postgres`) | Sessions, turn receipts, memory outbox | Yes. Prefer a logical dump: `docker compose exec -T postgres pg_dump -U adk -Fc adk > adk.dump` |
| `telegram-data`, `slack-data` | `/new` conversation counters (`state.json`) | Optional. Losing it resets chats to their first conversation id |
| `searxng-cache` | Cache | No |

With an external PostgreSQL, use that server's backup process. Long-term memory itself lives in Hindsight and must be backed up there. The `.env` file and your config directory are not in any volume; keep copies.

## Troubleshooting

### Health and logs

| Check | Command |
|---|---|
| Liveness | `curl -s localhost:18080/health/live` gives `{"status":"ok"}` |
| Readiness (database) | `curl -s localhost:18080/health/ready` gives `{"status":"ok"}` or `503 {"status":"unavailable"}` |
| Service state | `docker compose ps` (agent and code-runner have health checks) |
| Logs | `docker compose logs -f agent` (also `code-runner`, `telegram`, `slack`, `searxng`) |
| More detail | Set `LOG_LEVEL=DEBUG` in `.env`, then `docker compose up -d` |

The agent logs one JSON line per turn (`event: chat_turn`) with route, outcome, duration, tool names and errors. Message content is never logged.

### Common problems

| Symptom | Cause and fix |
|---|---|
| Compose stops with "set SEARXNG_SECRET in .env" | `SEARXNG_SECRET` is required. Generate with `openssl rand -hex 32` |
| Agent exits at start: `ADK_CODE_EXECUTION_ENABLED requires ADK_API_TOKEN` | Code execution shares a network with the agent; set `ADK_API_TOKEN` (at least 32 characters) |
| Agent exits at start with another validation message | Read `docker compose logs agent`. The message names the setting: short token, URL with credentials or query, `ADK_DATABASE_URL` not `postgresql+asyncpg://`, unknown `ADK_TIMEZONE`, `ADK_FALLBACK_ON_FAILURE` without a fallback model, unreadable `ADK_INSTRUCTIONS_FILE` |
| Network `code` cannot be created, or the stack fails to start, on an older Docker | The `code` network uses `gateway_mode_ipv4: isolated`, which needs Docker Engine 28 or newer. The agent is attached to this network even when the `code` profile is off, so the whole stack needs Engine 28 |
| `/health/ready` returns 503 | The agent cannot reach PostgreSQL. Check `ADK_DATABASE_URL`, that the `postgres` profile is on, and the password encoding |
| `401 unauthorized` from `/chat` or from a bridge | Missing or wrong `ADK_API_TOKEN`. The bridges read it from `.env`; if it is only in `assistant.env` they send none |
| `404 not_found` on `/webhook` or `/trigger` | `ADK_TRIGGER_API_TOKEN` is not set |
| `503 notifications_unavailable` from `/trigger` | `PUSHOVER_MCP_URL` is not set |
| Web search returns nothing | `BRAVE_API_KEY` is missing or invalid; SearXNG only has the Brave engine |
| `memory_recall_status` is `unavailable` | Hindsight is unreachable or rejecting requests. Check `HINDSIGHT_API_URL`/`HINDSIGHT_API_KEY` from inside the container. The agent keeps working without memory |
| The model says an integration is unavailable (`<name>_unavailable` tool) | The MCP server was unreachable or exposes none of the allowed tools. Check its URL and token |
| `409 session_busy` | Another turn for the same `session_id` is running. Retry after it finishes |
| `409 request_in_progress_or_interrupted` | The same `request_id` is running, or an earlier attempt died mid-turn. It is not replayed because tools may have acted; inspect the effects and use a new `request_id` |
| `415 unsupported_media` for an image or PDF | No configured model accepts images. Set `ADK_MODEL_INPUT_MODALITIES=text,image` or a media fallback model. CSV/XLSX also need code execution |
| Telegram bridge logs conflict errors, or messages are answered twice | Telegram allows one long-polling consumer per bot token. Stop any other instance (a dev machine, a second deployment) using the same token |
| Slack bridge answers nothing | Check the allowlist holds your Slack user id, Socket Mode is enabled, and the app subscribes to message and `app_mention` events |
| A tool call or code run times out | Raise `ADK_TOOL_TIMEOUT_SECONDS` / `ADK_CODE_TIMEOUT_SECONDS` (max 60); a whole turn is limited by `ADK_TURN_TIMEOUT_SECONDS` (max 300) |
