# Kiotel Chatbot

AI support chatbot for the Kiotel dashboard (hotel/property management):
intent routing, guardrails, and tools for dashboard documentation, live
business data, property documents and support tickets. Text only (SSE).

This repo holds **no database connection and no database credentials**.
Every piece of business data is reached through **mcp-backend-service**, a
separate deployment next to the Kiotel Postgres database.

Full system design, security model and deployment steps: **[ARCHITECTURE.md](ARCHITECTURE.md)**.

## Services (`docker-compose.yml`)

| Service | Container | Port | What it does |
|---|---|---|---|
| `kiotel_chatbot` | `kiotel-chatbot` | `127.0.0.1:8010` | FastAPI + LangGraph orchestrator |
| `ollama` | `chatbot-ollama` | internal | Local model for greetings / small talk |
| `kiotel_rag` | `kiotel-rag-api` | internal | Dashboard documentation RAG |
| `customer_module` | `customer-module-api` | internal | NL question → SQL → mcp-backend-service |
| `doc_chat` | `doc-chat-api` | internal | Per-device property document Q&A |
| `customer_module_train` | — | `train` profile | One-off Vanna training |
| `ingest` / `evaluate` | — | `ingest` / `evaluate` profiles | One-off RAG ingest / evaluation |

## API (kiotel_chatbot)

All routes except `/health` need `Authorization: Bearer <API_TOKEN>`.

| Route | Notes |
|---|---|
| `POST /chat` | `{message, session_id?, frontend_version?, metadata: {user_role, device_id?}}` → SSE events `metadata`, `chunk`, `error`, then `[DONE]` |
| `DELETE /session/{id}?user_role=&device_id=` | Same role/device that created the session |
| `GET /cache/stats`, `POST /cache/warm`, `DELETE /cache/version/{v}` | Token must allow `admin` |
| `GET /health` | Public liveness |
| `GET /health/details` | Circuit-breaker states |
| `/`, `/docs`, `/debug/tools`, `POST /chat/debug` | `APP_ENV=dev` only |

Errors are always `{"detail", "code", "request_id"}`.

## Roles

`user_role` is chosen per request but must be allowed for the token
(`API_TOKEN_ROLES`, default `user,agent,admin,customer`). Tool access per
role is in ARCHITECTURE.md §3.

## Running it

```bash
cp .env.example .env          # fill every key; generate with: python -c "import secrets; print(secrets.token_urlsafe(32))"
docker compose build
docker compose up -d
docker compose logs -f kiotel_chatbot

docker compose --profile train run --rm customer_module_train   # Vanna training
docker compose --profile ingest run --rm ingest                 # RAG ingest
docker compose --profile evaluate run --rm evaluate             # RAG evaluation
```

Put `deploy/nginx/chatbot.conf` (TLS + rate limiting) in front for any
non-local deployment. For local development set `APP_ENV=dev` to enable the
test page at `http://localhost:8010/`.

## Tests

```bash
pytest tests/unit tests/simulation/test_guardrails.py tests/simulation/test_role_gates.py
(cd services/customer_module && pytest)
(cd services/workflow/api && pytest)
(cd services/kiotel_dashboard_step_guide && pytest)
python -m tests.simulation.run_text_cases      # against a running dev instance
```

## Repo notes

Everything under `src/` is design notes and proposals, not documentation of
current behaviour — check `packages/` and `services/` before relying on them.
