# Extending the assistant

Recipes for the common extension points. Each one names the files to touch and the tests to add. Read [architecture.md](architecture.md) first for the module map.

Before you start: `cd services/agent && uv sync --frozen && uv run pytest -q`, and run `uvx ruff@0.17.6 check . && uvx ruff@0.17.6 format --check .` from the repo root (single quotes, line length 120). CI runs both.

| I want to... | Recipe |
|---|---|
| Connect another MCP server | [Add an MCP integration](#add-an-mcp-integration) |
| Teach the model a procedure or policy | [Add a skill](#add-a-skill) |
| Give the model a Python function as a tool | [Add a native tool](#add-a-native-python-tool) |
| Use another LLM provider | [Use a different model provider](#use-a-different-model-provider) |
| Add a chat platform | [Add a chat bridge](#add-a-chat-bridge) |
| Add an HTTP route | [Add an HTTP endpoint](#add-an-http-endpoint) |

## Add an MCP integration

An integration is one MCP server (streamable HTTP) exposed to the model as tools named `<name>_<tool>`. It is declared in `services/agent/integrations.yaml`, shipped in the image, and enabled when its URL variable is set. No Python is needed unless the server needs an argument-repair hook.

1. **Add an entry** to `services/agent/integrations.yaml`:

   | Key | Meaning |
   |---|---|
   | `name` | Tool prefix the model sees. Lowercase letters, digits, `_`. Unique |
   | `url_env` | Environment variable holding the MCP URL (http or https, valid port, no credentials, query or fragment). Set means enabled; empty counts as unset |
   | `allowed_tools` | Explicit allowlist of the server's tool names (without the prefix). A tool the server adds later is never exposed. Leave out anything destructive; the tests reject names containing `delete` or `remove` |
   | `token_env` | Optional. Environment variable with the bearer token |
   | `read_only_tools` | The subset of `allowed_tools` that only read or search; default none. These are all a `/webhook` turn with `tools: "read_only"` can call, so list a tool only if it can never create, change, send or delete anything. Never derive it from names |
   | `skill` | Optional. Skill directory covering this integration. Defaults to `name`; several integrations may share one (the travel ones share `travel`) |
   | `instruction` | Optional. System-prompt text, added only when enabled. A string whose lines are joined with a space (a `>-` block with a blank line starts a new line). `{setting}` placeholders name a field of `Settings` (for example `{vikunja_default_project}`); a line whose placeholder is unset is left out |
   | `fix_args` | Optional. Name of a hook in `app/integrations/hooks.py`, `(tool_name, args, timezone) -> dict`, run by `ToolGuard` before every call to a tool whose name starts with `<name>_`; the returned dict is merged into the arguments |

   ```yaml
   - name: widgets
     url_env: WIDGETS_MCP_URL
     token_env: WIDGETS_MCP_TOKEN
     allowed_tools: [list_widgets, get_widget, create_widget]
     read_only_tools: [list_widgets, get_widget]
     instruction: 'Widgets: list before creating, never delete.'
   ```

   The file is checked at start-up: an unknown key, an unknown hook name, a `read_only_tools` entry that is not in `allowed_tools`, a placeholder that is not a setting, or a duplicate name stops the agent with a message naming the entry.
2. **Skill** (optional). Create `skills/<name>/SKILL.md` (see [Add a skill](#add-a-skill)). It loads only when the integration is enabled.
3. **Hook** (only if needed). Write the function in `app/integrations/hooks.py` and add it to `HOOKS`; refer to it by name from `fix_args`.
4. **Document** the new variables in `.env.example` and [configuration.md](configuration.md): a URL with a LAN IP or an access key goes in `.env`, a public one may go in `assistant.env`.

Behaviors you get for free: per-call timeout (`ADK_TOOL_TIMEOUT_SECONDS`), a 100 000-byte response cap, scrubbed error text, a cached tool list (`ADK_MCP_TOOLS_CACHE_SECONDS`), one fast listing attempt then a backoff when the server fails (`ADK_MCP_FAILURE_BACKOFF_SECONDS`), and a `<name>_unavailable` placeholder tool when it exposes no allowed tools.

Pitfall: tool names with `update` in them are checked by the guard and refused if the call carries only identifier arguments. Names starting with `create_` or `memory_` are not captured as code-execution inputs (`UNCAPTURED_PREFIXES`); a prefixed MCP tool is named `<name>_create_x`, so it is captured.

**Tests** (`services/agent/tests/test_integrations.py`): the existing allowlist, read-only and loader tests cover every entry automatically (no delete/remove, unique prefixes, read-only is a subset). For a new integration add, if it has behaviour of its own, a discovery test with a fake MCP session like the existing ones. If you wrote a hook, test it directly (see `test_guard.py`). Tests enable an integration with `monkeypatch.setenv('<URL_ENV>', ...)`.

## Add a skill

A skill is a directory `services/agent/skills/<name>/SKILL.md`: YAML frontmatter, then Markdown instructions.

```markdown
---
name: widgets
description: Use when the user asks to create, find or update widgets. One sentence, written for the model.
---

# Widgets

- Search before creating, to avoid duplicates.
- Never delete. Report exactly what the tool result says.
```

Rules:

- `name` must equal the directory name (ADK refuses to load it otherwise). Use lowercase letters, digits, `-` or `_`.
- `description` is what the model sees in the skill list; it decides when the model loads the full text. Say when to use it.
- Put policy, not code. Only the four skill tools (`list_skills`, `load_skill`, `search_skills`, `unload_skill`) are enabled; scripts and resources in a skill are not exposed.
- Refer to real tool names, including the integration prefix (`vikunja_tasks_list`).
- Only the Dockerfile's `COPY skills ./skills` ships them; rebuild the image to apply changes.

Gating (`enabled_skill_names` in `app/integrations/__init__.py`):

- A skill whose directory name (or `skill=` value) belongs to an integration loads only when that integration is enabled.
- `code` loads only with `ADK_CODE_EXECUTION_ENABLED=true`.
- Any other skill (like `memory` and `research`) always loads.
- To gate a skill on something that is not an integration (for example a native tool's setting), add a rule to `enabled_skill_names`: put the name in `tied` and, when the feature is on, in `active`.

**Tests:** add the skill name to the list used in `test_skills_load_only_for_enabled_integrations_and_features` and assert when it appears.

## Add a native Python tool

Use a native tool when the capability is code in this repository rather than an external MCP server. Examples: `app/web.py` (a class whose bound methods are the tools), `app/documents.py` (a `BaseToolset` that decides per turn whether to offer its tools), `app/memory_tools.py` (plain functions that close over shared state).

1. **Write the functions.** `async def` with typed parameters and a Google-style docstring; ADK turns the signature and docstring into the tool schema and description, so write the docstring for the model:

   ```python
   async def convert_units(value: float, from_unit: str, to_unit: str) -> dict:
       """Convert a value between units.

       Args:
           value: The number to convert.
           from_unit: Source unit, e.g. "km".
           to_unit: Target unit, e.g. "mi".
       """
       ...
       return {'status': 'ok', 'result': 12.5}
   ```

   Conventions used here: return a dict with `status` (`ok`, `error`, `unavailable`) and a short stable `error` code; never raise for expected failures; never include secrets or raw exception text; mark fetched content `untrusted_content: True`.
2. **Outbound HTTP.** Reuse the shared `httpx.AsyncClient` created in `Runtime.__init__` (`self.http`: no redirects, no proxy env, `ADK_TOOL_TIMEOUT_SECONDS`). For user- or model-supplied URLs, call `await public_url(url)` and `fetch_bounded(...)` from `app/url_safety.py`.
3. **Per-turn data.** Use the `_turn` ContextVar from `app/context.py` (for example `attachments`, `request_id`). To offer files, append `{'name', 'mime_type', 'data'}` to `_turn.get()['attachments']` and handle `None` (the caller cannot receive files).
4. **Register** in `Runtime.__init__` (`app/runtime.py`): add the function, bound method or toolset to the `turn_tools` list. The same list feeds both the main and the fallback agent.
5. **Gate it** if needed. Either check a setting inside the tool and return `unavailable`, or build a `BaseToolset` whose `get_tools` returns `[]` when the tool should not be offered (as `DocumentToolset` does).
6. **Settings and docs** if the tool is configurable (`config.py`, `.env.example`, [configuration.md](configuration.md)).
7. Optionally add a skill telling the model when to use it, and mention it in a prompt snippet only if it must always know about it.

`ToolGuard` applies to every tool: required arguments, identical-call repeats and the 20-calls-per-turn cap.

**Tests:** call the tool function directly with fakes (see `test_documents.py`, `test_url_safety.py`, `test_memory.py`); use `httpx.MockTransport` for HTTP. For wiring, `test_runtime.py` builds a `Runtime` with an injected model, memory, session service and `tools=`. Do not require network or a real model.

## Use a different model provider

No code change is needed for any provider LiteLLM supports. Set `ADK_MODEL` to the LiteLLM id and put the provider's key variable in `.env`; for a custom endpoint use `ADK_MODEL_API_BASE` and `ADK_MODEL_API_KEY`. Details and examples: [configuration.md](configuration.md#choosing-models).

Checks for a new provider: it must support tool calling; set `ADK_MODEL_INPUT_MODALITIES` to what it accepts; put the provider's key in `.env`.

Only if you need a model class that is not LiteLLM: change `build_model` in `app/models.py` (ADK's `Agent` takes any ADK model object) and adjust the `LiteLlm` type hints in `app/runtime.py`.

**Tests:** `test_config.py` has the pattern for accepting a model id with an optional endpoint and key.

## Add a chat bridge

A bridge is a long-running process that receives platform messages and calls the agent's `/chat` or `/chat/media`. Everything platform-independent is in `services/bridges/bridges/core.py`. The contract (also in that file's docstring):

Create `bridges/<name>.py` with:

1. A frozen dataclass `Config` with `core: CoreConfig`, `allowed_users: frozenset[str]`, platform fields, and a `from_env(env)` classmethod. Build it with `CoreConfig.from_env(env)`, `require(env, 'NAME')` and `parse_allowlist(env, 'NAME')`; raise `ConfigError` for anything missing. An empty allowlist must refuse to start.
2. `async def run(config, bridge: Bridge) -> None` that, for each incoming message:
   1. checks `bridge.is_allowed(user_id)` first and ignores everyone else, before downloading anything;
   2. gets a session with `bridge.session_id(prefix, chat_id)` and builds a stable per-message `request_id` (the agent requires `[A-Za-z0-9_-]`, up to 100 characters; use the platform's message or update id);
   3. checks any file with `file_problem(mime, size)`, then calls `await bridge.handle(user_id, session, request_id, text, media)` (`Media(data, mime_type)` for a file; `default_caption(mime)` when there is no text);
   4. sends `reply_chunks(reply.text, limit)` (pass a `unit` function if the platform counts differently), then calls `deliver_attachments(reply.attachments, ...)`;
   5. maps the platform's "new conversation" command to `bridge.new_conversation(chat_id)`.
3. Register it in `bridges/__main__.py`: import the module and add it to `ADAPTERS`.

`Bridge.handle` never raises and never retries; a retry would need a new `request_id` and could repeat side effects. Add the dependency to `services/bridges/pyproject.toml` and refresh `uv.lock`.

**Compose service.** Copy the `telegram` block in `compose.yaml`:

```yaml
  matrix:
    <<: *hardening
    profiles: [matrix]
    build: ./services/bridges
    image: adk-assistant-bridges
    command: ["matrix"]
    environment:               # explicit only: the bridge must not see model, DB or MCP secrets
      ADK_URL: http://agent:8080
      ADK_API_TOKEN: ${ADK_API_TOKEN:-}
      ADK_REQUEST_TIMEOUT_SECONDS: ${ADK_REQUEST_TIMEOUT_SECONDS:-300}
      BRIDGE_STATE_PATH: /data/state.json
      MATRIX_TOKEN: ${MATRIX_TOKEN:-}
      MATRIX_ALLOWED_USERS: ${MATRIX_ALLOWED_USERS:-}
    volumes:
      - matrix-data:/data      # and declare matrix-data under top-level volumes
    restart: unless-stopped
    depends_on:
      agent:
        condition: service_healthy
```

Then document the variables in `.env.example` and [configuration.md](configuration.md), and add the profile to the table in [deployment.md](deployment.md).

**Tests** (`services/bridges/tests/`): follow `test_adapters.py`. Build a `Bridge` over `AdkClient(..., transport=httpx.MockTransport(handler))`, fake the platform API, and assert: an allowlisted user gets the reply with the expected session and request ids; a user outside the allowlist produces no ADK call; `Config.from_env` rejects an empty allowlist and a missing token; long replies are chunked. Shared behavior is covered in `test_core.py`.

## Add an HTTP endpoint

1. Create `app/api/<name>.py` with an `APIRouter`:

   ```python
   from fastapi import APIRouter, Depends, Request
   from pydantic import BaseModel, ConfigDict, Field

   from .auth import require_token

   router = APIRouter()


   class EchoRequest(BaseModel):
       model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
       text: str = Field(min_length=1, max_length=1000)


   @router.post('/echo', dependencies=[Depends(require_token)])
   async def echo(body: EchoRequest, request: Request) -> dict:
       return {'text': body.text}
   ```

2. **Auth.** Use `Depends(require_token)` for the same Bearer token as `/chat` (open when `ADK_API_TOKEN` is unset), or `Depends(require_webhook_token)` for the trigger token (404 when it is unset). Do not put the user identity in the request; use `request.app.state.settings.adk_user_id`.
3. **Body limit.** Add the exact path to `BODY_LIMITS` in `app/api/limits.py`. Paths that are not listed have **no** limit.
4. **Register** the router in the `for router in (system, chat.router, media.router, triggers.router)` tuple in `app/api/app.py`.
5. **Errors.** Return `{'error': '<stable_code>'}`. Pydantic validation failures already become a generic `422 {"error": "invalid_request"}`. Never echo input or log message content.
6. **Running a model turn.** Do not call the runtime directly. Use `run_turn` from `app/api/chat.py`; it applies the turn timeout, turn slot, session lock and receipts, and never raises. Prefix session ids if the caller must not reach `/chat` sessions (as `/webhook` does).
7. Document the route in [api.md](api.md).

**Tests** (`services/agent/tests/test_http_api.py`): the file builds the app with a fake store and runtime (no network, no PostgreSQL). Test: 401 with a missing or wrong token, 413 over the limit, 422 for a bad body, the success path, and idempotency if you use `run_turn`.

## Ideas / roadmap

These are ideas, not planned work or existing features.

- **More MCP servers.** Calendar and mail (read-only first), home automation, a notes app, a read-only database or search index. Each fits the Integration pattern with an allowlist.
- **Scheduled triggers.** Call `/trigger` from cron, a systemd timer or a scheduled CI job (daily briefing, reminders). `/trigger` already runs in the background and notifies through Pushover.
- **Web UI.** A small page that calls `/chat` and `/chat/media` with the API token (served from a separate container or a reverse proxy), with attachment download from `attachments[]`.
- **Voice through bridges.** Speech-to-text in a bridge before calling `/chat`, and text-to-speech on the reply. The `audio` modality token already exists in the settings but no endpoint accepts audio.
- **Split MCP servers into separate projects.** Maintain Nextcloud, Vikunja or travel MCP servers in their own repositories and images, so this project only holds the client side.
- **Streaming responses.** Server-sent events for `/chat` so bridges can show partial answers.
- **Multi-user support.** Today there is one fixed `ADK_USER_ID`; per-token identities would change auth, memory banks and receipts.
- **Receipt and outbox retention.** A periodic job that prunes old `adk_turn_receipts` and finished `adk_memory_outbox` rows.
- **Metrics and tracing.** A Prometheus endpoint or OpenTelemetry export built on the existing per-turn telemetry (no message content).
- **Richer documents.** Tables, fonts beyond Latin-1, and templates for the PDF and DOCX tools.
