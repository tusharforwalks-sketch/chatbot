# Kiotel Chatbot — System Design

Text support assistant for Kiotel staff and customers, called by the Kiotel
dashboard backend. One public service (`kiotel_chatbot`), three internal
backends, no database of its own.

## 1. Components

```
 Browser ──▶ Kiotel dashboard backend ──HTTPS + Bearer API_TOKEN──▶ nginx (TLS, rate limit, optional IP allowlist)
                                                                     │
                                                                     ▼  127.0.0.1:8010
                                                           ┌───────────────────┐
                                                           │  kiotel_chatbot   │  FastAPI + LangGraph
                                                           └─────────┬─────────┘
                         internal compose network, X-API-Key per service
          ┌──────────────┬──────────────┼───────────────┬───────────────┐
          ▼              ▼              ▼               ▼               ▼
       ollama       kiotel_rag    customer_module    doc_chat       LLM provider
   (greetings)    (dashboard docs)  (NL → SQL)     (property docs)   (HTTPS)
                         │              │               │
                         └──────────────┴───────┬───────┘   + chatbot's semantic cache
                                                ▼
                                   mcp-backend-service (separate deployment)
                                                ▼
                                       Kiotel Postgres
```

| Service | Published | Purpose |
|---|---|---|
| `kiotel_chatbot` | `127.0.0.1:8010` only | `/chat` (SSE), sessions, routing, guardrails, caches |
| `kiotel_rag` | no | Dashboard-documentation RAG |
| `customer_module` | no | Natural language → SQL (SQL guard), executed by MCP |
| `doc_chat` | no | Q&A over a device's property documents |
| `ollama` | no | Local small model for greetings / small talk (has no auth: never publish) |

No component in this repo holds database credentials. All data access goes
through **mcp-backend-service**, which owns the read-only DB role.

## 2. Request flow (`POST /chat`)

1. nginx terminates TLS, applies per-IP rate limits, forwards to loopback.
2. `require_token` resolves the bearer token to a **scope** (allowed roles).
   `metadata.user_role` must be inside that scope (403 otherwise); it is
   validated with `device_id`, `session_id`, `frontend_version` (422 on bad
   format, values never echoed back).
3. Per-client rate limit (real client IP via uvicorn `--proxy-headers`,
   trusted only from `FORWARDED_ALLOW_IPS`).
4. Session is claimed for the caller's identity (token scope + role +
   device). Another identity using the same `session_id` gets 404.
5. Orchestrator graph: input guardrail → L1 cache → L2 semantic cache →
   escalation keywords → classifier/router → tool → response.
6. The router's tool list is filtered with `registry.filter_allowed`, and
   `registry.allowed(tool, role, portal)` is re-checked immediately before
   **every** tool call, including the streaming paths.
7. Every streamed chunk passes `OutputStreamGuard` (credential redaction).
8. The turn is appended to the session (bounded history, TTL).

## 3. Roles and tools

Tools are **deny by default**: a tool without `allowed_roles` is usable by no one.

| Tool | Roles | Notes |
|---|---|---|
| `kiotel_dashboard_rag` | user, agent, admin, customer | Direct answer, cacheable |
| `kiotel_property_docs` | `PROPERTY_DOCS_ROLES` (agent, admin) | Needs `device_id`; never cached; doc_chat enforces the same list |
| `kiotel_customer_module` | admin, customer | Live data; never cached |
| `create_support_ticket` | user, agent, admin, customer | Writes `logs/tickets.jsonl` (PII-masked) |
| `lookup_ticket` | agent, admin | Tickets contain contact details |
| `get_account_info`, `get_usage_stats` | agent, admin | **Mock data** — disabled unless `APP_ENV=dev` or `ENABLE_MOCK_ACCOUNT_TOOLS=true` |

Escalations create a real ticket (`ESC-…`) through the ticket service; if it
cannot be saved, no ticket id is promised to the user.

## 4. Security controls

| Area | Control |
|---|---|
| Inbound auth | Bearer `API_TOKEN` (≥32 chars outside dev), constant-time compare; token decides allowed roles (`API_TOKEN_ROLES`) |
| Service auth | Each backend requires `X-API-Key` (`API_KEYS`, one labelled key per consumer, e.g. `chatbot:…,pms:…`); refuses to start without keys outside dev |
| Secrets | Only in `.env` (git- and docker-ignored). Compose passes each container only the variables it needs; required ones use `${VAR:?}` so compose fails fast |
| Network | Only the chatbot is published, on loopback; backends and Ollama are internal; CORS limited to configured origins (backends: none) |
| Prod lockdown | `/docs`, `/openapi.json`, test page, `/debug/tools`, `/chat/debug`, customer_module `GET /ask` exist only with `APP_ENV=dev` |
| Errors | One JSON shape `{detail, code, request_id}` + `X-Request-Id`; 500s are generic (traceback only in logs); backend errors are not forwarded to users or the LLM |
| PII | Text sent to the LLM provider, RAG and doc_chat is masked (`mask_pii`); every log line (app and uvicorn) passes `PIIMaskingLogFilter` |
| Output | `OutputStreamGuard` redacts credential-shaped strings; responses that trip it are never cached |
| Prompt injection | `injection_rules.scan` blocks override/jailbreak/exfiltration phrasing (with zero-width and look-alike-letter normalisation) in the chatbot, doc_chat and customer_module; tool results, RAG excerpts, property rules and DB text are wrapped by `wrap_untrusted` in a random, unguessable boundary |
| SQL (customer_module) | Parsed with sqlglot, not keyword regex: one read-only SELECT, function allow-list, known business tables only, no system catalogs or other schemas, deny-list for credential/OAuth/guest-PII tables (`SQL_GUARD_DENY_TABLES`), no whole-row references, no FOR UPDATE / INTO / RECURSIVE, joins must be correlated |
| Card numbers | Luhn-valid card numbers are redacted from responses |
| Memory/DoS | Bounded session store (LRU + TTL), bounded rate-limit buckets, bounded L1 cache and per-turn checkpoint cleanup, request size limits, 4 000-char messages |
| Containers | Non-root users (chatbot, customer_module, doc_chat), `no-new-privileges`, log rotation, healthchecks |
| Caching | L1/L2 partitioned by role; device-scoped and live-data answers never cached |

## 5. Deployment

1. `cp .env.example .env`, fill every key (one distinct random value per key).
2. `docker compose build && docker compose up -d`.
3. Install `deploy/nginx/chatbot.conf` on the host (TLS cert, domain,
   rate-limit zones at `http{}`), set `FORWARDED_ALLOW_IPS` to the proxy's
   address as seen from the container.
4. Give the dashboard backend `API_TOKEN`; keep it server-side.
5. Optional jobs: `--profile train` (Vanna training), `--profile ingest`,
   `--profile evaluate`.

Exposing a backend to another consumer (e.g. PMS): publish it behind its own
TLS proxy with an IP allowlist and add a separate labelled key to its
`API_KEYS` (see `src/multi_tenant_db_access.md`).

## 6. Scaling limits (known, by design)

`kiotel_chatbot` keeps sessions, rate limits, L1 cache and LLM budgets in
process, so it runs **one replica with one worker**. To scale horizontally,
move `SessionStore`, `SlidingWindowRateLimiter` (`packages/shared/security.py`)
and the gateway token buckets to a shared store (e.g. Redis), or use sticky
routing by session. Session history is lost on restart.

## 7. Configuration reference

See `.env.example` — every variable is documented there.
