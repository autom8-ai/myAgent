# myAgent

An open-source, self-hosted personal assistant agent you own: any model, your data, your tools. Built on [Google ADK](https://google.github.io/adk-docs/), it runs on your own machine or LAN with Docker Compose, talks over a small HTTP API (or Telegram / Slack), and uses only the tools and services you choose to enable.

## Features

- **One ADK agent, any model.** Any [LiteLLM](https://docs.litellm.ai/) model id (OpenRouter, Anthropic, Gemini, a local OpenAI-compatible server, ...). Optional second model for images/PDFs and as a fallback when the main model fails.
- **Long-term memory** through an external [Hindsight](https://hindsight.vectorize.io/) server, with a durable retry queue (outbox) in PostgreSQL.
- **Web search and page reading**: bundled SearXNG (Brave API engine) and an optional Firecrawl server.
- **MCP integrations**, each switched on by a URL: Nextcloud (notes, calendar, files), Vikunja (tasks), Pushover (notifications), travel search (trivago, Tripadvisor, Kiwi.com). Tools are allowlisted and none can delete.
- **Document generation**: PDF, DOCX and XLSX files returned as attachments.
- **Files in**: images, PDFs (rendered to page images) and, with code execution on, CSV/XLSX.
- **Offline code execution** (optional): model-written Python runs in a separate sandbox container with no network and no secrets.
- **Skills**: short instruction files the model loads on demand; only skills for enabled features are loaded.
- **Idempotent API**: every turn has a `request_id`; replays return the stored answer.
- **Async triggers**: `/trigger` runs a turn in the background and pushes the answer as a notification; `/webhook` is the synchronous variant.
- **Chat bridges**: Telegram (long polling) and Slack (Socket Mode), allowlisted users only.

## Architecture

```mermaid
flowchart LR
    client["curl / scripts / webhooks"] -->|HTTP| agent
    tg["Telegram bridge"] -->|HTTP| agent
    sl["Slack bridge"] -->|HTTP| agent
    subgraph stack["Docker Compose stack"]
        agent["agent<br/>FastAPI + ADK"]
        pg[("PostgreSQL<br/>sessions, receipts, outbox")]
        sx["SearXNG"]
        cr["code-runner<br/>offline sandbox"]
        agent --> pg
        agent --> sx
        agent -->|"internal network"| cr
    end
    agent -->|LiteLLM| llm["Model provider"]
    agent --> hs["Hindsight memory<br/>external"]
    agent --> mcp["MCP servers<br/>Nextcloud, Vikunja, Pushover, travel"]
    agent --> fc["Firecrawl<br/>optional"]
    sx --> brave["Brave Search API"]
```

Details: [docs/architecture.md](docs/architecture.md).

## Quick start

Prerequisites:

- Docker Engine 28 or newer and Docker Compose 2.24 or newer (Engine 28 is needed for the isolated code-runner network).
- A reachable [Hindsight](https://hindsight.vectorize.io/) memory server (not part of this stack). Set `HINDSIGHT_API_URL` (required). If the server is unreachable the agent still starts, and memory calls report `unavailable`.
- An API key for a model provider (the example config uses OpenRouter).
- Optional: a [Brave Search API](https://brave.com/search/api/) key. Without it, web search returns nothing.

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` and set at least:

```bash
COMPOSE_PROFILES=postgres                 # use the bundled PostgreSQL
HINDSIGHT_API_URL=http://<hindsight-host>:8888
OPENROUTER_API_KEY=<your key>             # or another provider's key, with ADK_MODEL changed
SEARXNG_SECRET=<output of: openssl rand -hex 32>   # compose refuses to start without it
BRAVE_API_KEY=<your key>                  # optional
```

Start it and talk to it:

```bash
docker compose up -d --build --wait
curl -s localhost:18080/health/ready
curl -s -X POST localhost:18080/chat -H 'content-type: application/json' \
  -d '{"session_id":"demo","request_id":"r1","message":"Hello"}'
```

The API listens on `127.0.0.1:18080` by default. Read [docs/deployment.md](docs/deployment.md) before exposing it to a LAN.

The defaults live in `config/example/` (model, timezone, a generic `instructions.md`). Copy that folder, set `ADK_CONFIG_DIR` in `.env` to your copy, and edit it to personalize the assistant. Secrets always go in `.env`.

## Documentation

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Components, request lifecycle, model routing, memory, code execution, security model, module map |
| [docs/configuration.md](docs/configuration.md) | Config layering, compose profiles, every environment variable, choosing models, writing `instructions.md` |
| [docs/deployment.md](docs/deployment.md) | Local run, LAN deployment, profiles, Postgres migration, backups, troubleshooting |
| [docs/extending.md](docs/extending.md) | Add an MCP integration, skill, native tool, model provider, chat bridge or endpoint; ideas |
| [docs/api.md](docs/api.md) | HTTP API reference with examples, error codes and idempotency rules |

## Project layout

```
compose.yaml                  Stack: agent, postgres, code-runner, telegram, slack, searxng
.env.example                  Reference for every environment variable
ruff.toml                     Lint and format rules
.github/workflows/ci.yml      GitHub Actions: lint and tests
config/example/               Generic config: assistant.env + instructions.md
docs/                         Documentation
services/agent/               FastAPI + ADK agent
  app/api/                    HTTP routes, auth, body limits
  app/integrations/           Integration loader, bounded MCP toolsets, hooks
  integrations.yaml           The MCP integrations (URL variable, allowlists, skill, prompt snippet)
  prompts/                    System prompt text (Markdown)
  skills/                     SKILL.md files loaded on demand
  tests/
services/bridges/             Telegram and Slack bridges (one image, `python -m bridges <name>`)
services/code-runner/         Offline Python sandbox (pandas, numpy, matplotlib, PDF and Office libraries)
```

## Development

Each service has its own `pyproject.toml` and `uv.lock`:

```bash
cd services/agent       && uv sync --frozen && uv run pytest -q
cd services/bridges     && uv sync --frozen && uv run pytest -q
cd services/code-runner && uv sync --frozen && uv run pytest -q
uvx ruff@0.17.6 check . && uvx ruff@0.17.6 format --check .   # from the repo root
```

Agent tests that need PostgreSQL read `ADK_TEST_DATABASE_URL` and skip when it is unset.

## Contributing

Issues and pull requests are welcome. Before opening a PR, run `ruff` (check and format) and the tests as shown above. To add an integration, skill or provider, see [docs/extending.md](docs/extending.md). Report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## License

Copyright 2026 autom8-ai. Licensed under Apache-2.0, see [LICENSE](LICENSE).
