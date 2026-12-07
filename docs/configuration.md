# Configuration

The agent reads its settings from environment variables only (`app/config.py`). Docker Compose assembles those variables from several places. This page explains the layers, lists every variable, and covers model choice and the instructions file.

Conventions used below: "secret" means treat the value as a credential (do not commit it, keep it out of logs). An empty value counts as unset for the agent, but do not set optional variables to empty strings in `.env` on purpose; leave the line commented out.

## How configuration is layered

| Layer | File | Use it for | Reaches |
|---|---|---|---|
| 1 | `.env` in the repo root (git-ignored, `chmod 600`) | Secrets and host-specific URLs | Compose interpolation, and the agent as an `env_file` |
| 2 | `${ADK_CONFIG_DIR}/assistant.env` (default `./config/example/assistant.env`) | Non-secret settings: model, timezone, limits, and MCP URLs that are public (for example the travel servers) | The agent only (as an `env_file`) |
| 3 | `${ADK_CONFIG_DIR}/instructions.md` | Your own prompt additions | The agent, through `ADK_INSTRUCTIONS_FILE` |
| 4 | `environment:` blocks in `compose.yaml` | Values compose computes | The container; wins over both env files |

Rules that follow from how Compose works:

- The agent's `env_file` list is `.env` then `assistant.env`. Both are optional. When a name appears in both, `assistant.env` wins.
- `environment:` entries win over `env_file`. The agent's `environment:` sets `SEARXNG_URL`, `ADK_CODE_RUNNER_URL` and `ADK_DATABASE_URL` through `${...}` interpolation.
- Interpolation reads the shell environment and the project `.env`, **not** `assistant.env`. So `ADK_DATABASE_URL` and `SEARXNG_URL` (and `ADK_CODE_RUNNER_URL`, `ADK_BIND`, `ADK_PORT`, `ADK_CONFIG_DIR`, `COMPOSE_FILE`, `COMPOSE_PROFILES`, `POSTGRES_*`, `SEARXNG_SECRET`, `BRAVE_API_KEY`) must be set in `.env` or the shell. Putting `ADK_DATABASE_URL` in `assistant.env` has no effect because the compose `environment:` value overrides it.
- The bridges do not use `env_file`. They get an explicit list of variables, all interpolated from `.env` or the shell (`ADK_API_TOKEN`, `ADK_REQUEST_TIMEOUT_SECONDS`, the platform tokens and allowlists). Set `ADK_API_TOKEN` in `.env`, not only in `assistant.env`, or the agent will require a token that the bridges do not send.
- Integrations are switched on by their URL. A URL that is unset (or empty) turns the integration off; no other flag is needed. URLs that contain a LAN IP, a host name you would rather not publish or an access key belong in `.env`; only public URLs belong in a committed `assistant.env`.
- The agent validates every value at start-up and exits on an invalid one (for example a token shorter than 32 characters, a URL with credentials or a query string, an unknown timezone, or a database URL that is not `postgresql+asyncpg://`). Secret values are not echoed in the error.

### Config directory

`ADK_CONFIG_DIR` is mounted read-only at `/config` in the agent. Defaults live in `config/example/`. To personalize, copy that folder, set `ADK_CONFIG_DIR` to the copy (in `.env`), and edit `assistant.env` and `instructions.md` there. `ADK_INSTRUCTIONS_FILE=/config/instructions.md` is already set in the example `assistant.env`.

### Compose profiles

Set `COMPOSE_PROFILES` (comma separated) in `.env`. With no profile, only `agent` and `searxng` start.

| Profile | Adds | Also needed |
|---|---|---|
| `postgres` | Bundled PostgreSQL 16 (`postgres-data` volume, no published port) | Leave `ADK_DATABASE_URL` unset, or match it to `POSTGRES_*` |
| `code` | `code-runner` sandbox | `ADK_CODE_EXECUTION_ENABLED=true` and `ADK_API_TOKEN` |
| `telegram` | Telegram bridge | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS` |
| `slack` | Slack bridge (Socket Mode) | `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN`, `SLACK_ALLOWED_USERS` |

`COMPOSE_FILE` (colon-separated) lets you layer an extra compose file, for example your own overlay; see [deployment.md](deployment.md).

## Environment variable reference

### Compose level

Read by Compose (from `.env` or the shell), not by the agent.

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `COMPOSE_PROFILES` | unset (agent + searxng) | no | no | Profiles to start: `postgres`, `code`, `telegram`, `slack` |
| `COMPOSE_FILE` | `compose.yaml` | no | no | Colon-separated compose files |
| `ADK_CONFIG_DIR` | `./config/example` | no | no | Directory with `assistant.env` and `instructions.md`, mounted at `/config` |
| `ADK_BIND` | `127.0.0.1` | no | no | Host address the agent port is published on. `0.0.0.0` exposes it to the LAN |
| `ADK_PORT` | `18080` | no | no | Host port (the container listens on 8080) |
| `POSTGRES_USER` | `adk` | no | no | Bundled PostgreSQL user; also used to build the default `ADK_DATABASE_URL` |
| `POSTGRES_DB` | `adk` | no | no | Bundled PostgreSQL database |
| `POSTGRES_PASSWORD` | `adk` | no | yes | Bundled PostgreSQL password. Change it if the database is reachable beyond the compose network |
| `SEARXNG_SECRET` | none | **yes** | yes | SearXNG secret key. Compose refuses to start without it. `openssl rand -hex 32` |
| `BRAVE_API_KEY` | none | no | yes | Brave Search API key for the `braveapi` engine. Without it SearXNG returns no results |

### Agent: API and identity

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `ADK_API_TOKEN` | unset (no auth) | with code execution | yes | Bearer token for `/chat`, `/chat/media`, `/memory/*`. At least 32 characters. The bridges send it too |
| `ADK_TRIGGER_API_TOKEN` | unset (routes disabled) | no | yes | Token for `/webhook` and `/trigger`. At least 32 characters. Sent as Bearer, `X-Webhook-Token` or `X-Gitlab-Token` |
| `ADK_USER_ID` | `owner` | no | no | The single user identity (1-100 characters). Also determines the Hindsight bank id |
| `LOG_LEVEL` | `INFO` | no | no | Agent log level (`DEBUG`, `INFO`, `WARNING`, ...). Read directly from the environment |

### Agent: models

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `ADK_MODEL` | none (`config/example` sets `openrouter/deepseek/deepseek-v4.1-flash`) | **yes** | no | Main model as a LiteLLM model id |
| `ADK_MODEL_API_BASE` | unset | no | no | Custom endpoint for `ADK_MODEL` (for example an OpenAI-compatible server) |
| `ADK_MODEL_API_KEY` | unset | no | yes | Key for the custom endpoint, or when the provider key is not in the environment. With `ADK_MODEL_API_BASE` and no key, the placeholder `local` is sent |
| `ADK_MAIN_MODEL_TIMEOUT_SECONDS` | unset (uses `ADK_TURN_TIMEOUT_SECONDS`) | no | no | Per main-model call timeout, 5-300, before a fallback is tried |
| `ADK_MODEL_INPUT_MODALITIES` | `text` | no | no | Input types the main model accepts: comma list of `text`, `image`, `audio`; must include `text` |
| `ADK_MEDIA_FALLBACK_MODEL` | unset (no fallback) | no | no | Second LiteLLM model id for turns the main model cannot read, and for failure retries |
| `ADK_MEDIA_FALLBACK_INPUT_MODALITIES` | `text,image` | no | no | Input types the fallback accepts |
| `ADK_FALLBACK_ON_FAILURE` | `false` | no | no | Retry a failed or timed-out main-model turn once on the fallback. Requires `ADK_MEDIA_FALLBACK_MODEL` |
| `ADK_FALLBACK_MODEL_API_BASE` | unset | no | no | Endpoint for the fallback model (separate from the main model's) |
| `ADK_FALLBACK_MODEL_API_KEY` | unset | no | yes | Key for the fallback model |
| Provider keys, e.g. `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` | unset | for the provider you use | yes | Not agent settings: LiteLLM reads them from the environment. Put them in `.env` |

### Agent: storage and memory

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `ADK_DATABASE_URL` | compose default: bundled DB `postgresql+asyncpg://adk:adk@postgres:5432/adk` (built from `POSTGRES_*`) | **yes** (compose supplies a default) | yes | `postgresql+asyncpg://user:password@host:port/db`. Set it in `.env`, not `assistant.env` |
| `HINDSIGHT_API_URL` | none | **yes** | no | Hindsight API base URL reachable from the agent container |
| `HINDSIGHT_API_KEY` | unset | no | yes | Sent as a Bearer token if the Hindsight server needs one |
| `HINDSIGHT_BANK_PREFIX` | `adk-agent` | no | no | Memory bank prefix: 1-40 characters of letters, digits, `_`, `-` |
| `ADK_MEMORY_FLUSH_SECONDS` | `15` | no | no | Interval of the outbox retry loop, 5-300 |

### Agent: integrations

The integrations are declared in `services/agent/integrations.yaml` (see [extending.md](extending.md#add-an-mcp-integration)); each names the variables below as its `url_env` and `token_env`. A URL enables the integration (and its skill and prompt snippet). URLs must be HTTP(S) with a valid port, no credentials, query or fragment; an invalid one stops the agent at start-up. These variables are read straight from the environment, not through `Settings`; only `VIKUNJA_DEFAULT_PROJECT`, `SEARXNG_URL` and `FIRECRAWL_API_URL` are settings.

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `NEXTCLOUD_MCP_URL` | unset (off) | no | no | Nextcloud MCP: notes, calendar, files |
| `VIKUNJA_MCP_URL` | unset (off) | no | no | Vikunja MCP: tasks and projects |
| `VIKUNJA_MCP_TOKEN` | unset | no | yes | Bearer token for the Vikunja MCP |
| `VIKUNJA_DEFAULT_PROJECT` | unset | no | no | Project used when a request names none (max 100 characters). Unset: the agent asks |
| `PUSHOVER_MCP_URL` | unset (off) | no | no | Pushover MCP. Also required for `/trigger` notifications |
| `PUSHOVER_MCP_AUTH_TOKEN` | unset | no | yes | Bearer token for the Pushover MCP |
| `TRIVAGO_MCP_URL` | unset (off; `config/example` sets the public URL) | no | no | trivago hotel search |
| `KIWI_MCP_URL` | unset (off; `config/example` sets the public URL) | no | no | Kiwi.com flight search |
| `TRIPADVISOR_MCP_URL` | unset (off) | no | yes | Tripadvisor MCP. Its path contains an access key |
| `SEARXNG_URL` | compose default `http://searxng:8080`; code default unset (search tool reports not configured) | no | no | SearXNG base URL. Set in `.env` to use another instance |
| `FIRECRAWL_API_URL` | unset (`web_extract` unavailable) | no | no | Self-hosted Firecrawl base URL |

### Agent: limits and behavior

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `ADK_TURN_TIMEOUT_SECONDS` | `240` | no | no | Whole-turn timeout, 10-300 (covers waiting for a slot) |
| `ADK_TOOL_TIMEOUT_SECONDS` | `30` | no | no | Per tool call and per outbound HTTP request, 1-60 |
| `ADK_MCP_TOOLS_CACHE_SECONDS` | `300` | no | no | How long an MCP server's tool list is reused instead of listed before every model call, 0-86400 |
| `ADK_MCP_FAILURE_BACKOFF_SECONDS` | `300` | no | no | After one failed tool listing (HTTP error, connection error, timeout) the server is skipped this long after an HTTP 4xx (60 s after a timeout, connection error or 5xx), 0-86400 |
| `ADK_MAX_LLM_CALLS` | `50` | no | no | Model calls per turn, 1-50 |
| `ADK_MAX_OUTPUT_TOKENS` | `8192` | no | no | Output tokens per model call, 128-16384 |
| `ADK_TIMEZONE` | `UTC` | no | no | IANA zone assumed for dates the model sends without an offset (`config/example` sets `UTC`) |
| `ADK_INSTRUCTIONS_FILE` | unset | no | no | Path inside the container of your instructions file; the example config sets `/config/instructions.md` |

### Agent: code execution

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `ADK_CODE_EXECUTION_ENABLED` | `false` | no | no | Let the model run Python in the code-runner. Requires `ADK_CODE_RUNNER_URL` and `ADK_API_TOKEN` |
| `ADK_CODE_RUNNER_URL` | compose default `http://code-runner:8080`; code default unset | with code execution | no | Runner base URL |
| `ADK_CODE_TIMEOUT_SECONDS` | `30` | no | no | Per code run, 1-60 |

### Bridges (`telegram`, `slack`)

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `ADK_URL` | `http://agent:8080` (set by compose) | no | no | Agent base URL |
| `ADK_API_TOKEN` | empty (no header sent) | if the agent has a token | yes | Same token as the agent's |
| `ADK_REQUEST_TIMEOUT_SECONDS` | `300` | no | no | Seconds to wait for one answer. Keep it above `ADK_TURN_TIMEOUT_SECONDS` |
| `BRIDGE_STATE_PATH` | `/data/state.json` (set by compose, on a named volume) | no | no | Stores the per-chat `/new` counters |
| `TELEGRAM_BOT_TOKEN` | none | **yes** (telegram) | yes | Bot token from BotFather |
| `TELEGRAM_ALLOWED_USERS` | none | **yes** (telegram) | no | Comma-separated numeric Telegram user ids. Empty refuses to start |
| `SLACK_APP_TOKEN` | none | **yes** (slack) | yes | Socket Mode app-level token (`xapp-...`) |
| `SLACK_BOT_TOKEN` | none | **yes** (slack) | yes | Bot token (`xoxb-...`) |
| `SLACK_ALLOWED_USERS` | none | **yes** (slack) | no | Comma-separated Slack user ids. Empty refuses to start |

The bridge log level is fixed at INFO; `LOG_LEVEL` applies to the agent only.

### Code runner

| Name | Default | Required | Secret | Description |
|---|---|---|---|---|
| `RUNNER_PORT` | `8080` | no | no | Listen port. Compose does not set it, and the code-runner container receives no other environment |

## Choosing models

The model id is any [LiteLLM model string](https://docs.litellm.ai/docs/providers). The provider's API key is read from the environment by LiteLLM, so put it in `.env`.

| Goal | Settings |
|---|---|
| OpenRouter | `ADK_MODEL=openrouter/<provider>/<model>` and `OPENROUTER_API_KEY` |
| Anthropic | `ADK_MODEL=anthropic/<model>` and `ANTHROPIC_API_KEY` |
| Gemini | `ADK_MODEL=gemini/<model>` and `GEMINI_API_KEY` |
| Local OpenAI-compatible server (vLLM, llama.cpp, LM Studio, ...) | `ADK_MODEL=openai/<served-model-name>`, `ADK_MODEL_API_BASE=http://<host>:<port>/v1`; `ADK_MODEL_API_KEY` only if the server checks one. The host must be reachable **from the agent container** |
| Provider key not named like the provider's own variable | `ADK_MODEL_API_KEY` |

The model must support tool calling. Choose model ids that exist at your provider; the example default is only an example.

**Vision and a fallback model.** `ADK_MODEL_INPUT_MODALITIES` defaults to `text`, which means image and PDF uploads are refused unless a fallback model handles them. Two common setups:

- Main model is multimodal: `ADK_MODEL_INPUT_MODALITIES=text,image`. No fallback needed.
- Main model is text only: set `ADK_MEDIA_FALLBACK_MODEL=<vision model>` (its `ADK_MEDIA_FALLBACK_INPUT_MODALITIES` defaults to `text,image`). Image and PDF turns run on it automatically.

**Failure fallback.** Add `ADK_FALLBACK_ON_FAILURE=true` to retry a failed or timed-out turn once on the fallback model. `ADK_MAIN_MODEL_TIMEOUT_SECONDS` (5-300) decides how long the main model gets per call before that happens. Give the fallback its own endpoint and key with `ADK_FALLBACK_MODEL_API_BASE` and `ADK_FALLBACK_MODEL_API_KEY` if it is on a different provider. The `audio` token is accepted in the modality settings, but no endpoint currently accepts audio input.

## Writing an `instructions.md`

`instructions.md` is plain text appended to the system prompt, after the built-in rules and the enabled-integration snippets. Use it for facts and defaults the assistant cannot know:

- the default Nextcloud folder and calendar name (the Nextcloud skill tells the model to use "the default named in your instructions");
- the preferred currency (the travel skill asks once if none is given);
- your timezone habits, preferred language, tone, units;
- standing rules such as "ask before sending anything".

Guidelines:

- Keep it short and concrete. It is sent on every turn.
- Do not put secrets in it. The file is plain text in the prompt.
- It cannot override the safety rules in the base prompt. Do not tell the model to disable them.
- A missing or unreadable file stops the agent at start-up with a clear error.
- Edit the file and restart the agent (`docker compose restart agent`) to apply changes; the prompt is built once at start-up.

Starter (`config/example/instructions.md`):

```markdown
# Instructions

You are a personal assistant. Answer briefly and say when you are unsure.

- Ask before taking any action that sends a message, changes data or spends money.
- Use the timezone in ADK_TIMEZONE for dates and times unless the user names another one.
- Prefer the tools you have over guessing. Say which source an answer came from when it matters.
```
