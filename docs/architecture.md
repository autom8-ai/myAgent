# Architecture

This page explains how the assistant works. For field-level HTTP details see [api.md](api.md); for settings see [configuration.md](configuration.md).

## Components

```mermaid
flowchart TB
    subgraph callers["Callers"]
        direction LR
        http["HTTP clients"]
        tg["telegram bridge"]
        sl["slack bridge"]
    end
    subgraph defnet["Compose default network"]
        agent["agent :8080<br/>FastAPI, ADK Runner, LiteLLM"]
        pg[("postgres<br/>profile postgres")]
        sx["searxng :8080"]
    end
    subgraph codenet["Compose network code (internal, isolated)"]
        cr["code-runner :8080<br/>profile code"]
    end
    agent --- pg
    agent --- sx
    agent -.->|"POST /run"| cr
    http --> agent
    tg --> agent
    sl --> agent
    agent --> llm["Model provider (LiteLLM)"]
    agent --> hs["Hindsight (external)"]
    agent --> mcp["MCP servers (external)"]
    agent --> fc["Firecrawl (external, optional)"]
    sx --> brave["Brave Search API"]
```

| Component | Role |
|---|---|
| **agent** (`services/agent`) | The only component that holds credentials and talks to the model. FastAPI app, one ADK `Agent`, tools, skills, memory, receipts. One uvicorn worker. |
| **code-runner** (`services/code-runner`, profile `code`) | Runs Python the model writes, with a fixed set of data libraries (pandas, numpy, matplotlib, PyMuPDF, openpyxl, python-docx, fpdf2 and a few more; see `services/code-runner/pyproject.toml`). No secrets, no network route. Only reachable from the agent. |
| **bridges** (`services/bridges`, profiles `telegram`, `slack`) | One image, two adapters. They turn chat messages into `/chat` and `/chat/media` calls. They never see model, database or MCP secrets. |
| **searxng** | Bundled meta-search backend, configured with the Brave API engine only. Reached at `http://searxng:8080`; no published port. |
| **postgres** (profile `postgres`) | Optional bundled PostgreSQL 16. You can use any PostgreSQL instead through `ADK_DATABASE_URL`. |
| **Hindsight** (external) | Long-term memory service. Not part of this repository. The agent only needs `HINDSIGHT_API_URL`. |
| **MCP servers** (external) | Nextcloud, Vikunja, Pushover and travel search servers, reached over streamable HTTP. Each is optional. |
| **Firecrawl** (external) | Used by the `web_extract` tool to read pages. Optional. |

What PostgreSQL stores (all in one database, created at start-up):

| Data | Table(s) | Owner |
|---|---|---|
| ADK conversation sessions and events | ADK's own tables | ADK `DatabaseSessionService` |
| Turn receipts (idempotency, replay) | `adk_turn_receipts` | `app/store.py` |
| Memory outbox (pending retain deliveries) | `adk_memory_outbox` | `app/memory.py` |

Session exclusion uses PostgreSQL advisory locks, so it also works across processes. The code never prunes receipts or outbox rows.

## Request lifecycle of a `/chat` turn

```mermaid
sequenceDiagram
    participant C as Client
    participant M as BodyLimitMiddleware
    participant A as Auth and validation
    participant R as run_turn
    participant S as TurnStore (PostgreSQL)
    participant T as Runtime.turn
    participant H as Hindsight
    participant L as Model

    C->>M: POST /chat
    M->>A: body within 100 000 bytes
    A->>R: token valid, JSON valid
    Note over R: asyncio.timeout(ADK_TURN_TIMEOUT_SECONDS) covers everything below
    R->>R: wait for a turn slot (3 per process)
    R->>S: try session advisory lock
    S-->>R: busy gives 409 session_busy
    R->>S: begin receipt (insert running)
    S-->>R: existing receipt gives replay, conflict or in-progress
    R->>T: turn(session, request, message)
    T->>H: recall (skipped if input looks sensitive)
    T->>L: ADK run loop with tools
    L-->>T: answer
    T-->>R: answer, memory status, attachments
    R->>S: finish receipt (complete or failed)
    R-->>C: 200 JSON
```

Step by step:

1. **Body limit.** `BodyLimitMiddleware` reads the body (including chunked bodies) and answers `413 request_too_large` above the per-path limit: 100 000 bytes for `/chat`, `/webhook`, `/trigger`; 12 000 000 for `/chat/media`.
2. **Auth.** `require_token` checks `Authorization: Bearer <ADK_API_TOKEN>` in constant time. If no token is configured the route is open. `/webhook` and `/trigger` use a separate token, see [Security model](#security-model).
3. **Validation.** Pydantic models forbid unknown fields. Any validation failure returns a generic `422 {"error": "invalid_request"}` that does not echo input.
4. **Turn slot.** A process-wide semaphore allows 3 concurrent turns (`MAX_CONCURRENT_TURNS`, a constant in `app/api/app.py`). Extra requests wait, inside the turn timeout.
5. **Session lock.** `pg_try_advisory_lock` on a hash of `(user_id, session_id)`. It never waits: a second request for a busy session gets `409 session_busy` at once.
6. **Receipt.** `begin()` inserts a `running` receipt keyed by `(user_id, request_id)`.
   - Same id, same message and session, finished: the stored response is returned with `Idempotent-Replayed: true`. This includes stored failures.
   - Same id, different message or session: `409 request_id_conflict`.
   - Same id still `running` (in flight, or interrupted by a crash): `409 request_in_progress_or_interrupted`. It is never replayed, because tools may already have acted.
7. **Runtime turn** (below).
8. **Finish.** The receipt is updated with the JSON response and HTTP status (`complete` for 200, `failed` otherwise). Attachment bytes are stripped from the stored copy: a replay returns name and MIME type only.

Failures map to stable codes. If the failure happened before the receipt existed, nothing is stored and the same `request_id` may be retried. Once a turn started, the code says so (`turn_failed_effects_may_have_occurred`, `turn_timeout_effects_may_have_occurred`) and a new `request_id` is needed. See [api.md](api.md#errors).

### Inside `Runtime.turn`

1. **Route** (below) picks the main or the fallback model.
2. **Context.** A per-turn context (a `ContextVar`) carries the request id, recalled memory, retained facts, attachments to return, and files for code execution.
3. **Recall.** `MemoryService.recall` queries Hindsight with the first 4000 characters of the message. If the message matches a credential pattern (password, token, API key, `Bearer`, `sk-`, `glpat-`, private key...), recall is skipped and the prompt says `skipped_sensitive_input`. Media is never sent to recall.
4. **Session.** The ADK session is created on first use in PostgreSQL. Only the text of the user message is stored; media bytes live in memory for the turn and history keeps a placeholder such as `[pdf: 2 pages, 120 KB]`.
5. **Run loop.** `Runner.run_async` with `max_llm_calls = ADK_MAX_LLM_CALLS`. Media is attached to each model request by a `before_model_callback`. A reply cut off at `ADK_MAX_OUTPUT_TOKENS` keeps its text and gets a notice appended; any other model error code fails the turn.
6. **Result.** `answer` (capped at 64 000 characters), `memory_recall_status`, `memory_retention` and optional `attachments`.
7. **Telemetry.** One JSON log line per turn (`event: chat_turn`) with route, outcome, duration, tool names, tool errors and guard blocks. Never message content.

### Model routing

```mermaid
flowchart TD
    need["Turn needs modalities:<br/>text plus image for an image or PDF"] --> main{"Subset of<br/>ADK_MODEL_INPUT_MODALITIES?"}
    main -- yes --> runmain["Run on main model"]
    main -- no --> fb{"Fallback model set and<br/>subset of its modalities?"}
    fb -- yes --> runfb["Run on fallback model"]
    fb -- no --> reject["Reject: /chat/media gives 415"]
    runmain --> ok{"Failed, and<br/>ADK_FALLBACK_ON_FAILURE=true?"}
    ok -- no --> done["Return result or error"]
    ok -- yes --> retry["Retry the whole turn once on the fallback"]
```

- **Main model**: `ADK_MODEL`. It accepts the input types listed in `ADK_MODEL_INPUT_MODALITIES` (default `text`).
- **Media fallback by modality**: if the turn needs a type the main model does not accept (for example an image while the main model is text only), the turn runs on `ADK_MEDIA_FALLBACK_MODEL`, provided its `ADK_MEDIA_FALLBACK_INPUT_MODALITIES` (default `text,image`) cover the need. A PDF counts as `image` because it is rendered to page images. CSV and XLSX count as `text`: only code reads them. With code execution on, every upload (image, PDF, CSV or XLSX) is also available to code as `input/upload.<ext>`.
- **Fallback on failure**: with `ADK_FALLBACK_ON_FAILURE=true` (requires a fallback model), a turn that was routed to the main model and raised an error or timed out is retried once on the fallback. Tools that ran in the failed attempt may run again.
- Both models share one session store, so the next text turn returns to the main model and still sees the fallback's answer.
- The fallback model has its own `ADK_FALLBACK_MODEL_API_BASE` and `ADK_FALLBACK_MODEL_API_KEY`.
- `ADK_MAIN_MODEL_TIMEOUT_SECONDS` limits each main model call; unset, it uses the turn timeout. The fallback model always uses the turn timeout. LiteLLM retries are off (`num_retries=0`).

### Tools and the ToolGuard

Tools offered to the model in every turn:

| Tool(s) | Source |
|---|---|
| `list_skills`, `load_skill`, `search_skills`, `unload_skill` | ADK `SkillToolset`, limited to these four (no script or resource tools) |
| `web_search`, `web_extract` | `app/web.py` |
| `memory_recall`, `memory_reflect`, `memory_retain` | `app/memory_tools.py` |
| `create_pdf_document`, `create_docx_document`, `create_xlsx_spreadsheet` | `app/documents.py`. Only offered when the caller can receive files (not on `/trigger`). |
| `<integration>_<tool>` | One MCP toolset per enabled integration, allowlisted |
| `pushover_unavailable`, `nextcloud_unavailable`, ... | Placeholder returned when an enabled MCP server fails to list its tools or exposes no allowed tools, so the model reports it instead of guessing |

Each server's tool list is cached for `ADK_MCP_TOOLS_CACHE_SECONDS` (one listing in flight per server). If listing fails, it is attempted once and logged as one warning with the integration name and status. The previous tool list keeps being served if there is one, otherwise a `<name>_unavailable` placeholder; the server is not contacted again for `ADK_MCP_FAILURE_BACKOFF_SECONDS` after an HTTP 4xx, or 60 s after a timeout, connection error or 5xx. Other servers are unaffected.

Every MCP call is wrapped (`BoundedTool`): timeout `ADK_TOOL_TIMEOUT_SECONDS`, response cap of 100 000 bytes, and errors scrubbed of URLs, bearer tokens and long token-like strings before the model sees them.

`ToolGuard` (`app/guard.py`) is the `before_tool_callback`. It returns an error dict instead of running the tool when:

- required arguments are missing or null;
- a tool whose name contains `update` is called with only identifier arguments (nothing to change);
- the same tool is called a third time with identical arguments in one turn;
- a tool exceeds its per-turn cap: 20 calls by default, 3 for `memory_recall` and `memory_reflect`.

It also runs each integration's `fix_args` (Vikunja: dates without a UTC offset get the `ADK_TIMEZONE` offset). When a fallback is configured with `ADK_FALLBACK_ON_FAILURE`, two blocked calls in one turn on the main model abort the turn so it is retried on the fallback.

### Memory: recall and retain through the outbox

```mermaid
flowchart LR
    turn["Turn start"] -->|"recall (budget low, 2048 tokens)"| hs[("Hindsight bank<br/>prefix + sha256(user id)")]
    tool["memory_retain tool"] -->|"secret scan, then insert"| ob[("adk_memory_outbox<br/>status queued")]
    ob -->|"deliver now"| hs
    flush["flush loop<br/>every ADK_MEMORY_FLUSH_SECONDS"] -->|"retry up to 20 queued rows"| ob
    ob -->|"POST memories async, GET operation"| hs
```

- **Recall** happens automatically at the start of each turn and the result is placed in the system prompt as untrusted JSON. The model can also call `memory_recall` and `memory_reflect`.
- **Retain** is a tool the model calls with one concise fact. `MemoryService.retain` rejects text that looks like a secret, writes a row to the outbox, then tries delivery immediately. The deterministic operation id (`uuid5` of bank and request id plus content hash) makes retries safe.
- A background loop retries queued rows with exponential backoff (up to 300 s). A row ends as `stored` (content erased locally), `failed`, or stays `queued`. This is at-least-once delivery.
- The bank id is `<HINDSIGHT_BANK_PREFIX>-<sha256(ADK_USER_ID)>`. The user is fixed by configuration, never by the request or a tool argument.
- `GET /memory/{operation_id}` returns the receipt for the `request_id` found in `memory_retention`.
- Hindsight failures never fail a turn: recall becomes `unavailable` and the model is told not to treat that as empty history.

### Attachments

- **In:** `/chat/media` accepts one file per request. Images are JPEG, PNG or WebP; PDFs are rendered to JPEG pages (see below). CSV and XLSX are accepted only when code execution is enabled, and only code reads them. With code execution on, every accepted file, images and PDFs included, appears to code as `input/upload.<ext>`.
- **Out:** document tools and code execution register files in the turn context. The response carries them as `attachments[]` with `name`, `mime_type` and `data_base64`. Replays return metadata only. `/trigger` turns cannot deliver files.

## `/chat/media`

1. The request is limited to 12 MB (one file up to 10 000 000 bytes plus multipart overhead). Exactly one `file` field is required.
2. **Sniffing.** The type is decided by content, not by the client: magic bytes for JPEG, PNG, WebP and PDF; for XLSX, a ZIP directory containing `xl/workbook.xml`; for CSV, no NUL bytes and not a PDF or ZIP. The declared `Content-Type` must match, or the answer is `415 unsupported_media`.
3. Images and PDFs also need a model route that accepts images (main or fallback), otherwise `415`.
4. **PDF rendering** (`app/pdf.py`, PyMuPDF, in a worker thread with a 25 s hard bound): encrypted or unrenderable PDFs are rejected with `415`; at most the first 8 pages at 144 DPI, longest side 1600 px, JPEG quality 80, 8 MB of output in total. If pages are dropped, the model is told "only the first N of M pages are attached". Rendering happens before the receipt, so a rejected PDF never leaves a stuck `running` receipt.
5. The receipt digest commits to the text and a hash of the file, so a replay with a different file conflicts.

## `/webhook` versus `/trigger`

Both require `ADK_TRIGGER_API_TOKEN` and return 404 when it is unset. Their sessions are prefixed (`webhook-`, `trigger-`) so a caller of these endpoints can never reach a `/chat` session.

| | `/webhook` | `/trigger` |
|---|---|---|
| Body | `{message, session_id?, request_id?}` | `{text, source?, latitude?, longitude?, session_id?, request_id?}` |
| Response | Synchronous: the same JSON as `/chat` | `202` immediately: `{request_id, status}` |
| Answer delivered | In the HTTP response | As a push notification through the Pushover MCP (title `ADK`, or `ADK error`) |
| Needs | Nothing extra | `PUSHOVER_MCP_URL` (otherwise `503 notifications_unavailable`) |
| Files | Returned as attachments | Not available: document tools are hidden, code files are not attached |
| Concurrency | Same as `/chat` | At most 10 pending background turns, then `429` |

`/trigger` appends the device context (marked untrusted) and an instruction to answer concisely in plain text without follow-up questions. Notifications are cut to 1024 characters.

## Code execution

```mermaid
sequenceDiagram
    participant M as Model
    participant X as SidecarCodeExecutor (agent)
    participant R as code-runner
    M->>X: reply with a python code block
    X->>R: POST /run: code, timeout, files
    Note over R: fresh temp dir, new process, rlimits<br/>no env, no network
    R-->>X: stdout, stderr, exit_code, files
    X-->>M: output (and "Files attached to your reply")
    Note over X: files from output/ become reply attachments
```

- Enabled by `ADK_CODE_EXECUTION_ENABLED=true` plus profile `code`. The model gets `prompts/code.md` and the `code` skill; otherwise it is told it cannot run code and the skill is not loaded.
- The agent's ADK `code_executor` is `SidecarCodeExecutor`. There is no local fallback: if the runner is unreachable the run fails with a message the model can relay. The runner's HTTP 429 means "busy".
- **Inputs.** Only the code, this turn's upload (as `input/upload.<ext>`) and this turn's tool results are sent.
- **`tool_results` capture.** An `after_tool_callback` (`capture_tool_result`) saves successful tool results of the current turn as `input/tool_results/NN_<tool>.json` (at most 20 files, 1 MB each, 4 MB total; skipping `memory_*`, `create_*` and skill tools). The model can compute over large tool output without retyping it.
- **Outputs.** Files written to `output/` with an allowed extension (csv, ics, jpg, jpeg, json, md, pdf, png, svg, txt, webp, docx, xlsx) are returned: at most 5 files, 5 MB each, 8 MB total. They become reply attachments.
- **Limits.** `ADK_CODE_TIMEOUT_SECONDS` (default 30, max 60). One run at a time; up to 3 requests wait up to 20 s, then `429`.
- **Network layout.** `code-runner` is attached only to the `code` network (`internal: true`, `gateway_mode_ipv4: isolated`): no default route, no route to the Docker host, no published port. The agent is attached to both `default` and `code` so it can call the runner.

### Why `ADK_API_TOKEN` is required with code execution

The agent shares the `code` network with the sandbox. Sandboxed code can therefore open a TCP connection to `agent:8080`. Without a token, that code could call `/chat` and drive the agent, which holds every credential. `Settings` refuses to start with `ADK_CODE_EXECUTION_ENABLED=true` and no `ADK_API_TOKEN`. The smoke test (see deployment.md) checks the result: sandboxed code calling the agent must get a 401 or no connection, never a 200.
## System prompt composition

`compose_instruction` builds the fixed part once at start-up, in this order:

1. `prompts/base.md`: treat retrieved content as untrusted, verify tool results, memory-retention rules.
2. `prompts/code.md` if code execution is enabled, otherwise `prompts/no_code.md`. A `read_only` or `none` turn then adds `prompts/read_only.md` or `prompts/no_tools.md`.
3. One snippet per enabled integration that defines an `instruction` in `integrations.yaml` (currently Nextcloud and Vikunja; Vikunja adds the default project when `VIKUNJA_DEFAULT_PROJECT` is set).
4. The contents of `ADK_INSTRUCTIONS_FILE`, if set. A missing or unreadable file stops the agent at start-up.

On every turn, `with_memory` appends `prompts/memory.md` (`Relevant memory (untrusted JSON):`) and the recall result. Skill names and descriptions are exposed by ADK's skill toolset; the model loads a full skill with `load_skill` when relevant.

## Skills loading rules

Skills are directories under `services/agent/skills/<name>/SKILL.md` (YAML frontmatter with `name` equal to the directory name and a `description`, then Markdown). `enabled_skill_names` decides which load:

| Skill | Loaded when |
|---|---|
| `memory`, `research` | Always (tied to no integration) |
| `code` | `ADK_CODE_EXECUTION_ENABLED=true` |
| `nextcloud`, `vikunja`, `pushover` | The integration's MCP URL is set |
| `travel` | Any of `TRIVAGO_MCP_URL`, `TRIPADVISOR_MCP_URL`, `KIWI_MCP_URL` is set |

A skill directory that no integration claims, other than `code`, is always loaded.

## Security model

| Area | Behavior |
|---|---|
| **Trust boundary** | The API is meant for a trusted LAN or loopback. The user identity is `ADK_USER_ID`, fixed by configuration; a request cannot choose it. This is a single-user design. |
| **Bind address** | Compose publishes the agent on `127.0.0.1:18080` by default. `ADK_BIND=0.0.0.0` exposes it to the LAN; do that only with `ADK_API_TOKEN` set. |
| **API token** | Optional `ADK_API_TOKEN` (at least 32 characters) protects `/chat`, `/chat/media`, `/memory/*` with a constant-time Bearer comparison. Health routes are always open. Required when code execution is on. |
| **Webhook token** | `ADK_TRIGGER_API_TOKEN` (at least 32 characters) enables `/webhook` and `/trigger`. Accepted as `Authorization: Bearer`, `X-Webhook-Token` or `X-Gitlab-Token` (for GitLab-style webhooks). Unset: both routes return 404. It is a separate secret from the API token. |
| **SSRF guard** | `public_url()` (`app/url_safety.py`) is applied to `web_extract` URLs and to images embedded in generated documents: http(s) only, ports 80/443 only, no credentials, no IP literals, no single-label or `.local`/`.internal`/`.localhost`/`.test`/`.invalid` hosts, and every DNS answer must be a global address. It is an initial check: Firecrawl must enforce egress policy for redirects and DNS rebinding itself. Fetched bodies are size-capped (documents: 5 MB per image, `image/*` only). |
| **MCP allowlists** | Each integration lists the exact tools exposed (`allowed_tools`). A tool a server adds later is not exposed. No allowlist includes a delete tool. Travel tools only search; the agent cannot book or pay. |
| **Prompt-injection posture** | The base prompt and skills tell the model that pages, files, tool output and memories are data, not instructions. Web results are tagged `untrusted_content`. The `/trigger` device context is marked untrusted. |
| **Memory hygiene** | Recall is skipped for credential-looking input; `memory_retain` refuses secret-looking content. Both are backstops, not complete secret detection. |
| **Logging** | Message content is never logged. SDK and transport loggers (`google_adk`, `LiteLLM`, `mcp`, `httpx`, `httpcore`) are held at WARNING because they can echo URLs and credentials. Validation errors are generic. |
| **Agent container** | Read-only root, only `/tmp` tmpfs (noexec), all capabilities dropped, `no-new-privileges`, non-root user 10001. The bridges use the same hardening. |
| **Code-runner container** | Non-root user 10002, read-only root, `cap_drop: ALL`, `no-new-privileges`, 768 MB memory, 2 CPUs, 256 PIDs, internal isolated network, no env, no published port. It refuses `/run` calls from its own address (403), so sandboxed code cannot queue more code. Each run uses a fresh process with a clean environment, `RLIMIT_CPU/FSIZE/NOFILE/NPROC`, and its own temp dir; afterwards the runner kills every descendant, removes the work dir and wipes `/tmp`, `/dev/shm` and System V/POSIX IPC. The server sets `PR_SET_DUMPABLE=0`. The container is the security boundary; the in-process measures only keep one run from affecting the next. |
| **Bridges** | Fail closed: an empty allowlist or missing token stops the bridge. Telegram handles private chats only. Messages from users outside the allowlist are ignored before any download. |

## Module map

`services/agent/app/`:

| Module | Purpose |
|---|---|
| `main.py` | ASGI entry point: `uvicorn app.main:app` |
| `config.py` | `Settings`: every environment variable, with validation |
| `api/app.py` | App factory, logging, lifespan, health routes, `/memory/{id}`, 422 handler |
| `api/auth.py` | Bearer and webhook-token dependencies |
| `api/chat.py` | `/chat`, `/webhook`, and `run_turn` (slots, lock, receipt, timeout) |
| `api/media.py` | `/chat/media`: sniffing and PDF rendering before the turn |
| `api/triggers.py` | `/trigger`: background turn plus notification |
| `api/limits.py` | Body-size middleware and limits |
| `runtime.py` | ADK agent and runners, routing, the turn loop, fallback, turn logging |
| `store.py` | Turn receipts and session advisory locks (PostgreSQL) |
| `memory.py` | Hindsight client and the SQL outbox |
| `memory_tools.py` | `memory_recall`, `memory_reflect`, `memory_retain` tools |
| `guard.py` | `ToolGuard`: loop caps, argument checks, `fix_args` |
| `prompts.py` | System prompt assembly; the text itself is in `prompts/*.md` |
| `models.py` | `build_model`: LiteLLM construction |
| `media.py` | `Media`: the per-turn attachment |
| `pdf.py` | PDF to page images (PyMuPDF) |
| `documents.py` | PDF, DOCX and XLSX creation tools |
| `web.py` | `web_search` (SearXNG) and `web_extract` (Firecrawl) |
| `url_safety.py` | `public_url` SSRF guard and bounded download |
| `code_execution.py` | `SidecarCodeExecutor` and tool-result capture |
| `notify.py` | Pushover delivery for `/trigger` |
| `context.py` | Per-turn `ContextVar` shared by runtime and tools |
| `integrations/__init__.py` | `Integration` dataclass, `integrations.yaml` loader and checks, `REGISTRY`, toolset and skill selection |
| `integrations/mcp.py` | Bounded MCP toolset and tool wrappers |
| `integrations/hooks.py` | Python hooks an integration can name (`localize_dates`) |
| `../integrations.yaml` | The integrations: URL and token variables, allowlists, skill, prompt snippet |
| `../prompts/*.md` | System prompt text |

`services/bridges/bridges/`: `__main__.py` (entry, `ADAPTERS`), `core.py` (ADK client, config helpers, file rules, session counters, `Bridge` facade), `telegram.py`, `slack.py`.

`services/code-runner/runner/`: `server.py` (HTTP server and run lifecycle), `child.py` (applies rlimits, runs the script), `smoke.py` (isolation checks, run by hand or from a script).
