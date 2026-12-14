# doc-chat-service

FastAPI service with a single endpoint, `POST /chat`: it answers a chat query
using only the property rule owned by a given `device_id`, filtered down to
relevant context by a hosted LLM (Llama 4 Maverick via DigitalOcean's
inference API by default), and streamed back to the client over
Server-Sent Events as a short answer.

## Architecture

```
client --POST /chat--> FastAPI (async) --MCP--> mcp-backend-service --SQL--> Postgres (property_rules)
                              |
                              +--stream--> LLM provider (/chat/completions) --tokens--> SSE --> client
```

- **No direct database connection.** This service holds no Postgres
  credentials of its own — `property_rules` lives in the shared
  kiosk-dashboard production database, reached only through
  mcp-backend-service's `get_property_documents` MCP tool (see
  `app/repository.py`, `app/mcp_client.py`). That tool's own query runs
  inside a Postgres `READ ONLY` transaction on the readonly pool, enforced
  regardless of the connecting role's grants.
- **`property_rules`**: `(id, device_id, title, content,
  created_by_admin_id, updated_by_admin_id, created_at, updated_at)` — one
  row per `device_id` (`UNIQUE`), so a request resolves to at most one row,
  not a list of documents.
- **FastAPI**: async end-to-end (MCP client, httpx async streaming to the
  LLM provider, `StreamingResponse` back to the client). No blocking calls
  in the request path.
- **Plain text, no markup conversion.** `property_rules.content` is plain
  text already — unlike the old `property_document_contents` table this
  replaced, there's no HTML-to-Markdown step.
- **LLM provider**: any OpenAI-compatible `/chat/completions` endpoint,
  called with `stream: true`. Given a system prompt containing the rule's
  content and an instruction to extract only the relevant part and answer
  briefly, plus the user's query.

## Layout

```
services/workflow/
├── Dockerfile              ← builds the FastAPI image (built by the chatbot repo's
│                              root docker-compose.yml as the `doc_chat` service)
├── .env.example
└── api/
    ├── requirements.txt
    └── app/*.py            ← FastAPI source, copied into the image by Dockerfile
```

This service is one of several built by the chatbot repo's own root
`docker-compose.yml` (as `doc_chat`) — it isn't run standalone. (A
leftover `docker-compose.yml` + `db/init.sql` still sit in this directory
from before the mcp-backend-service migration, describing a local Postgres
this service no longer connects to — stale, not used by anything.)

## Run it

From the chatbot repo root — this service reads the repo's own root `.env`
(see `docker-compose.yml`'s `doc_chat` service), not a local one here;
`.env.example` in this directory just documents the variables it consumes:
```bash
docker compose up --build doc_chat
```

## Call it

```bash
curl -N -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{
        "query": "how do I reset it?",
        "user_role": "agent",
        "device_id": "device-001"
      }'
```

Response is `text/event-stream`:

```
event: start
data: {"docs":[1],"model":"llama-4-maverick"}

event: token
data: {"content":"To"}

event: token
data: {"content":" reset"}
...
event: done
data: {}
```

## Endpoints

- `GET /health` — liveness/readiness check used by the Docker healthcheck.
- `POST /chat` — the only functional endpoint.

### Request schema (`POST /chat`)

| field       | type   | required | notes                                     |
|-------------|--------|----------|--------------------------------------------|
| query       | string | yes      | the user's question                        |
| user_role   | string | yes      | **authorization gate, not a style hint.** Request is rejected with `403` unless this equals `REQUIRED_USER_ROLE` (default `"agent"`) |
| device_id   | string | yes      | selects which device's property rule to look up |

- Returns `403` if `user_role` doesn't match the configured required role —
  checked first, before any DB or LLM call.
- Returns `404` if no property rule exists for `device_id`.

## Config (env vars, see `.env.example`)

- `LLM_PROVIDER` — free-text label for logging/docs (e.g. `meta`).
- `LLM_BASE_URL` — base URL of an OpenAI-compatible API; `/chat/completions`
  is appended. Defaults to DigitalOcean's inference endpoint.
- `LLM_API_KEY` — bearer token sent as `Authorization: Bearer <key>`.
- `LLM_MODEL` — model name passed in the request body, defaults to
  `llama-4-maverick`.
- `LLM_REQUEST_TIMEOUT` — per-request timeout in seconds (default 120).
- `MAX_CHARS_PER_DOC`, `MAX_TOTAL_CONTEXT_CHARS` — bound how much rule
  content gets stuffed into the prompt so the model's context window isn't
  blown.
- `CORS_ALLOW_ORIGINS` — comma-separated, or `*`.
- `REQUIRED_USER_ROLE` — defaults to `agent`. Requests where `user_role`
  doesn't match this are rejected with `403` before any DB/LLM work.

## Notes on "prod-level" — what's actually covered and what isn't

**Covered:**
- Fully async end-to-end: pooled async SQLAlchemy (`pool_pre_ping=True`),
  httpx async streaming to the LLM provider, `StreamingResponse` to the
  client — no blocking calls in the request path.
- `postgres` has a healthcheck; `api` won't start serving until it's
  actually ready.
- Container runs as a non-root user.
- Rate limiting: `RATE_LIMIT_PER_MINUTE` (default 30/min) per client IP via
  `slowapi`, in-memory. **This only works correctly with a single uvicorn
  worker/replica** (see `Dockerfile` — `--workers 1`), since the counter
  lives in process memory. If you need to scale to multiple replicas, swap
  the limiter's storage for Redis (`slowapi` supports it out of the box)
  and add a `redis` service to `docker-compose.yml`.
- Structured request logging with a per-request `X-Request-Id`, request
  method/path/status/duration on every call (`app/middleware.py`).
- Global error handling: request validation errors → `422` with details,
  DB errors → `503` (not a stack trace), any other unhandled exception →
  logged with a traceback and returned as a generic `500` (no internals
  leaked to the client). LLM/HTTP errors during streaming are caught and
  sent as a terminal `error` SSE event instead of hanging the connection.
- Request body size capped (`MAX_REQUEST_BODY_BYTES`, default 20KB) before
  it touches the DB or LLM.

**Not covered — explicitly, by your choice, for now:**
- **No authentication.** `user_role` is a self-declared field in the request
  body, not an identity check — any caller can send `"user_role": "agent"`
  and pass the gate. It filters out accidental/wrong-role callers (e.g. a
  different internal service that shouldn't be hitting this endpoint), but
  it is **not** a security boundary against a malicious client. Anyone who
  can reach the `api` container's port can still query any `device_id`.
  Fine behind a private network / internal VPC where only the trusted
  agent service can reach this port; add a real API key or JWT check in
  `app/main.py` before this is exposed anywhere less trusted.
- **CORS defaults to `*`** — tighten `CORS_ALLOW_ORIGINS` before prod.

**On latency:** there's no hard "<300ms" total-response guarantee, and for
a streaming LLM answer that isn't the right metric — the model streams
tokens as it generates them, so total time scales with answer length by
design. What's actually true here: the DB lookup + prompt build add
negligible overhead (single indexed query, no blocking I/O), so
**time-to-first-token is dominated entirely by the LLM provider's own
queueing + first-token latency**, which this service doesn't control.

- Access control beyond `device_id` scoping is not implemented —
  `user_role` only shapes whether the request is processed at all today. If
  you need per-role authorization, add a `min_role` column to
  `property_rules` and filter in mcp-backend-service's
  `get_property_documents` tool (`repository.get_property_rules_for_device`
  just calls it as-is).
