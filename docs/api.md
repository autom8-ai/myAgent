# HTTP API reference

The agent serves JSON over HTTP on container port 8080 (published on `127.0.0.1:18080` by default). There is no OpenAPI or docs UI (`/docs`, `/redoc` and `/openapi.json` are disabled). Examples use `localhost:18080`.

## Routes at a glance

| Method and path | Auth | Purpose |
|---|---|---|
| `GET /health/live` | none | Liveness |
| `GET /health/ready` | none | Readiness (database check) |
| `POST /chat` | API token (if set) | One text turn |
| `POST /chat/media` | API token (if set) | One turn with one image, PDF, CSV or XLSX |
| `GET /memory/{operation_id}` | API token (if set) | Status of a memory write |
| `POST /webhook` | trigger token | Synchronous turn for scripts and webhooks |
| `POST /trigger` | trigger token | Background turn; the answer is pushed as a notification |

## Authentication

| Token | Variable | Routes | How to send |
|---|---|---|---|
| API token | `ADK_API_TOKEN` | `/chat`, `/chat/media`, `/memory/*` | `Authorization: Bearer <token>`. If the variable is unset, these routes need no authentication |
| Trigger token | `ADK_TRIGGER_API_TOKEN` | `/webhook`, `/trigger` | `Authorization: Bearer <token>`, or `X-Webhook-Token: <token>`, or `X-Gitlab-Token: <token>` (for GitLab-style webhooks). If the variable is unset, both routes return 404 |

Both tokens must be at least 32 characters. Comparison is constant-time. The two tokens are independent: the API token does not open `/webhook`.

A wrong or missing token returns `401` with `{"detail": "unauthorized"}`.

## Conventions

- Identifiers (`session_id`, `request_id`) match `^[A-Za-z0-9_-]+$`. `/chat` and `/chat/media`: up to 100 characters. `/webhook` and `/trigger`: up to 92 characters, because the server adds an 8-character prefix.
- Messages are 1 to 16 000 characters.
- Requests with unknown JSON fields are rejected (`422`).
- Errors from this API use `{"error": "<code>"}`, except authentication errors and unknown routes, which use FastAPI's `{"detail": "..."}`.
- The user is fixed by server configuration (`ADK_USER_ID`); a request cannot select one.

## Limits

| Limit | Value |
|---|---|
| JSON body (`/chat`, `/webhook`, `/trigger`) | 100 000 bytes, else `413 request_too_large` |
| Multipart body (`/chat/media`) | 12 000 000 bytes, else `413 request_too_large` |
| Uploaded file | 10 000 000 bytes (10 MB), else `413 media_too_large` |
| Files per `/chat/media` request | Exactly 1 |
| Image types | JPEG, PNG, WebP (verified by content) |
| PDF | First 8 pages are rendered; encrypted or unrenderable PDFs are rejected |
| CSV, XLSX | Only when `ADK_CODE_EXECUTION_ENABLED=true` |
| Answer length | At most 64 000 characters |
| Whole-turn time | `ADK_TURN_TIMEOUT_SECONDS` (default 240, max 300) |
| Concurrent turns | 3 per agent process; others wait |
| Pending `/trigger` turns | 10, else `429` |

## Health

### `GET /health/live`

```bash
curl -s localhost:18080/health/live
```
```json
{"status": "ok"}
```

### `GET /health/ready`

Runs a `SELECT 1` against PostgreSQL with a 5 s limit. It does not check Hindsight, the model or MCP servers.

```json
{"status": "ok"}
```

On failure: status `503`, body `{"status": "unavailable"}`.

## `POST /chat`

Run one turn in a session. A session keeps its conversation history across requests.

Request (JSON):

| Field | Type | Required | Notes |
|---|---|---|---|
| `session_id` | string | yes | 1-100 characters, `[A-Za-z0-9_-]` |
| `request_id` | string | yes | 1-100 characters, `[A-Za-z0-9_-]`. Use a new value per user message; reuse it only to retry the same request |
| `message` | string | yes | 1-16 000 characters |

```bash
curl -s -X POST localhost:18080/chat \
  -H 'Authorization: Bearer <ADK_API_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"demo","request_id":"r1","message":"Remember that I prefer metric units."}'
```

Response `200`:

```json
{
  "session_id": "demo",
  "request_id": "r1",
  "answer": "Noted: you prefer metric units.",
  "memory_recall_status": "ok",
  "memory_retention": [
    {"status": "queued", "request_id": "6f1d6c0e-5a0f-5c5e-9b8e-3d2d6f2f7a11"}
  ]
}
```

| Field | Meaning |
|---|---|
| `answer` | The reply text |
| `memory_recall_status` | `ok`, `unavailable` (memory could not be checked), `rejected`, or `skipped_sensitive_input` (the message looked like it contained a credential, so recall was skipped) |
| `memory_retention` | One entry per fact the model tried to remember this turn: `status` is `queued`, `stored`, `failed`, `rejected` or `unavailable`; `request_id` is the id to poll with `/memory/{operation_id}`; `error` appears on failure |
| `attachments` | Present only when files were produced (documents, code output). Each item: `name`, `mime_type`, `data_base64` |

Decoding an attachment:

```bash
curl -s ... | jq -r '.attachments[0].data_base64' | base64 -d > report.pdf
```

## `POST /chat/media`

Same turn, with one file. Send `multipart/form-data`.

| Form field | Required | Notes |
|---|---|---|
| `session_id` | yes | As in `/chat` |
| `request_id` | yes | As in `/chat` |
| `file` | yes | Exactly one file, at most 10 000 000 bytes |
| `message` | no | 1-16 000 characters. Default caption when omitted: `(image)`, `(pdf)` or `(data file)` |

```bash
curl -s -X POST localhost:18080/chat/media \
  -H 'Authorization: Bearer <ADK_API_TOKEN>' \
  -F session_id=demo -F request_id=m1 \
  -F 'message=What is on this receipt?' \
  -F 'file=@receipt.jpg;type=image/jpeg'
```

The response is identical to `/chat`.

Content is verified, not trusted:

- JPEG, PNG and WebP are recognized by magic bytes; PDF by `%PDF-`. The declared `Content-Type` must match the detected type.
- XLSX must be declared as `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` and contain `xl/workbook.xml`.
- CSV may be declared as `text/csv`, `text/comma-separated-values`, `application/csv` or `application/vnd.ms-excel`, and must not contain NUL bytes or look like a PDF or ZIP.
- CSV and XLSX are accepted only when code execution is enabled. The model never receives their bytes; code reads them as `input/upload.csv` or `input/upload.xlsx`.
- Images and PDFs need a configured model that accepts images (`ADK_MODEL_INPUT_MODALITIES` or a media fallback model); otherwise `415`.
- PDFs are rendered to at most 8 JPEG pages; if pages were dropped, the model is told.

Any file that fails these checks returns `415 {"error": "unsupported_media"}`. A request without exactly one `file` part, or with invalid form fields, returns `422`.

## `GET /memory/{operation_id}`

Reads the delivery status of a memory write, using the `request_id` from a `memory_retention` entry. It does not trigger a delivery.

```bash
curl -s -H 'Authorization: Bearer <ADK_API_TOKEN>' localhost:18080/memory/6f1d6c0e-5a0f-5c5e-9b8e-3d2d6f2f7a11
```
```json
{"status": "stored", "request_id": "6f1d6c0e-5a0f-5c5e-9b8e-3d2d6f2f7a11"}
```

`status` values: `queued` (delivery pending or retrying), `stored`, `failed` (with `error`), `not_found`. An id that is not a UUID returns `{"status": "rejected", "error": "invalid_memory_request_id"}`. If the database is unreachable: `503 {"status": "unavailable"}`. These all return HTTP 200 except the last.

## `POST /webhook`

A synchronous endpoint for scripts, CI and webhook senders. It runs the same pipeline as `/chat` and returns the same JSON.

| Field | Type | Required | Notes |
|---|---|---|---|
| `message` | string | yes | 1-16 000 characters |
| `session_id` | string | no | 1-92 characters. The server session is `webhook-<session_id>` |
| `request_id` | string | no | 1-92 characters. Generated if omitted |
| `instructions` | string | no | 1-32 000 characters. Extra system instructions for this turn only, appended after the built-in prompt and `ADK_INSTRUCTIONS_FILE`. Not accepted by `/chat` or `/trigger` |
| `tools` | string | no | `all` (default), `read_only` or `none`. See below |
| `ephemeral` | boolean | no | Default `false`. Run in a throwaway session; see below |
| `instructions_mode` | string | no | `append` (default) or `replace`. `replace` needs `instructions` and `tools` `read_only` or `none`, else `422` |
| `integrations` | string[] | no | Names from `integrations.yaml` this turn may use. Unknown name: `422`. `[]`: no MCP tools. Omitted: all enabled |

If `session_id` is omitted, the session is `webhook-<request_id>`, so each call without either id starts a new conversation. Reuse a `session_id` to keep context.

Caller `instructions` come after the built-in prompt and can contradict it, so treat the webhook token as owner-level access: the tool profile, not the prompt, is what limits a turn. A read-only turn can still search and read web pages, so untrusted calendar or task text could make it fetch a URL; use `tools: "none"` when a caller needs no lookups.

The options only narrow a turn; omitting them gives the normal turn. The idempotency check covers them: reusing a `request_id` with a different `message`, `instructions`, `tools`, `ephemeral`, `instructions_mode` or `integrations` returns `409 request_id_conflict`, and an identical replay returns the stored answer.

**`tools`**
- `all`: every tool, as for `/chat`.
- `read_only`: an explicit allowlist. From the integrations, each one's `read_only_tools` (Nextcloud calendar list/get and note search/get, Vikunja task and project list/read, and all travel searches; Pushover has none), plus `memory_recall`, `memory_reflect`, `web_search` and `web_extract`. No `memory_retain`, no document tools, no code execution, and only the skills of the tools that remain.
- `none`: no tools at all.

**`instructions_mode`**: `append` puts `instructions` after the built-in prompt. `replace` makes the system prompt only your `instructions`, the short read-only (or no-tools) note and, unless the turn is `ephemeral`, the recalled-memory block. The base assistant prompt, `ADK_INSTRUCTIONS_FILE`, skills and integration snippets are left out and no skills are loaded, so the model deliberates far less. The prompt also tells the model that tool output, retrieved text and memories are untrusted data and that it must never reveal credentials. Only `memory_recall` and `memory_reflect` (plus the listed integrations' read-only tools) are offered with `read_only`: `web_search` and `web_extract` are not available in `replace` mode.

**`integrations`**: limits the MCP integrations (and, in `append` mode, their skills and prompt snippets) for the turn. With `tools: "read_only"` each listed integration contributes its `read_only_tools`. Duplicates are ignored.

**`ephemeral`**: the turn runs in a fresh session (`ephemeral-<hash of request_id>`, outside the `webhook-` and `trigger-` namespaces) that is deleted when the turn ends, also if it fails, so no history is kept. The automatic memory recall before the turn is skipped (`memory_recall_status` is `skipped_ephemeral`); the model can still call `memory_recall` itself when its tools allow. The receipt is still stored, so a retry with the same `request_id` returns the stored answer. `ephemeral: true` together with `session_id` is rejected with `422`.

```bash
curl -s -X POST localhost:18080/webhook \
  -H 'X-Webhook-Token: <ADK_TRIGGER_API_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{"message":"Summarize today in one sentence.","session_id":"daily","request_id":"2026-01-01"}'
```

A one-shot, read-only call with its own prompt, limited to two integrations (fast refresh):

```bash
curl -s -X POST localhost:18080/webhook \
  -H 'X-Webhook-Token: <ADK_TRIGGER_API_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{"message":"{\"today\":\"2026-01-01\"}","instructions":"Reply with one JSON object only.","tools":"read_only","ephemeral":true,"instructions_mode":"replace","integrations":["nextcloud","vikunja"]}'
```

A one-shot, read-only call with its own prompt:

```bash
curl -s -X POST localhost:18080/webhook \
  -H 'X-Webhook-Token: <ADK_TRIGGER_API_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{"message":"{\"today\":\"2026-01-01\"}","request_id":"job-42","instructions":"Reply with one JSON object only.","tools":"read_only","ephemeral":true}'
```

## `POST /trigger`

Accepts a request, returns immediately, runs the turn in the background and sends the final answer as a push notification through the Pushover MCP (title `ADK`; on failure title `ADK error`). Requires `PUSHOVER_MCP_URL`. Intended for devices and automations that cannot wait.

| Field | Type | Required | Notes |
|---|---|---|---|
| `text` | string | yes | 1-16 000 characters |
| `source` | string | no | Up to 50 characters, `[A-Za-z0-9_ -]`. Passed to the model as untrusted device context |
| `latitude` | number | no | -90 to 90. Used only together with `longitude` |
| `longitude` | number | no | -180 to 180 |
| `session_id` | string | no | 1-92 characters. Session is `trigger-<session_id>` |
| `request_id` | string | no | 1-92 characters. Generated if omitted |

```bash
curl -s -X POST localhost:18080/trigger \
  -H 'Authorization: Bearer <ADK_TRIGGER_API_TOKEN>' \
  -H 'Content-Type: application/json' \
  -d '{"text":"Remind me what is on my task list today","source":"shortcut","request_id":"t-0001"}'
```
```json
{"request_id": "t-0001", "status": "accepted"}
```

Notes:

- The model is told the answer will be a short plain-text notification and not to ask follow-up questions. Notifications are cut to 1024 characters.
- Document tools are not offered and code output files are not attached, since there is nobody to receive files.
- Resending a `request_id` that was already accepted returns `202 {"request_id": ..., "status": "already_processed"}` with `Idempotent-Replayed: true`, and does not run or notify a second time.
- If the background turn fails, the notification says `Request failed (<code>). Check whether it had any effect before retrying.`

## Idempotency

Every turn is recorded in a receipt keyed by `request_id` (per configured user) before any model or tool runs. This makes client retries safe.

| Situation | Result |
|---|---|
| New `request_id` | The turn runs. The result is stored |
| Same `request_id`, same message and session, earlier attempt finished | The **stored** response and HTTP status are returned with header `Idempotent-Replayed: true`. Nothing runs again. This includes stored failures (for example a stored `503 turn_failed_effects_may_have_occurred`) |
| Same `request_id`, different message, file or session | `409 request_id_conflict` |
| Same `request_id` still running, or an earlier attempt was interrupted (crash, restart) | `409 request_in_progress_or_interrupted`. It is never replayed, because tools may already have acted. Check the effects, then use a new `request_id` |
| `409 session_busy`, `504 turn_timeout_not_started`, `503 service_unavailable` | Nothing was recorded; retrying with the **same** `request_id` is safe |

Replayed responses keep `answer`, memory fields and attachment metadata. `data_base64` is removed from stored attachments, so a replay never returns file bytes.

To make a new attempt after a failure that started, use a new `request_id`. Within a session, a client should send one turn at a time.

## Errors

Error bodies are `{"error": "<code>"}` unless noted.

| Status | Code | When |
|---|---|---|
| 401 | `{"detail": "unauthorized"}` | Missing or wrong token |
| 404 | `{"detail": "not_found"}` | `/webhook` or `/trigger` while `ADK_TRIGGER_API_TOKEN` is unset |
| 409 | `session_busy` | Another turn is running for this session. Not recorded; retry later |
| 409 | `request_id_conflict` | `request_id` reused with different content or session |
| 409 | `request_in_progress_or_interrupted` | `request_id` is running or was interrupted |
| 413 | `request_too_large` | Body over the per-route limit |
| 413 | `media_too_large` | Uploaded file over 10 000 000 bytes |
| 415 | `unsupported_media` | Unrecognized, mismatched, empty, encrypted or unrenderable file; no image-capable model; CSV/XLSX without code execution |
| 422 | `invalid_request` | Invalid or unknown fields, bad ids, wrong number of files. The response never echoes the rejected values |
| 429 | `too_many_pending_requests` | `/trigger`: 10 background turns already pending |
| 503 | `service_unavailable` | The turn could not start (for example the database is unreachable). Safe to retry with the same `request_id` |
| 503 | `turn_failed_effects_may_have_occurred` | The turn started and then failed (model error, empty reply, tool-loop abort). Includes `request_id` in the body. Inspect effects before retrying with a new `request_id` |
| 503 | `notifications_unavailable` | `/trigger` without `PUSHOVER_MCP_URL` |
| 504 | `turn_timeout_not_started` | The turn timed out while waiting for a slot. Safe to retry |
| 504 | `turn_timeout_effects_may_have_occurred` | The turn timed out after starting. Inspect effects first |

The `503` and `504` bodies from a turn also carry `"request_id"`.

Bridge behavior for reference: they show "busy" for 429 or plain 503, a "may have partly run" message for any error code containing `effects_may_have_occurred` and for 504, and do not retry.
