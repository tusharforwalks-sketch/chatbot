# QueryWeaver

Text-to-SQL for the Kiotel business database, built on
[Vanna](https://github.com/vanna-ai/vanna) (RAG-based schema retrieval) + a
hybrid pgvector/full-text vector store + a hosted LLM (Llama 4 Maverick by
default, via any OpenAI-compatible endpoint) for SQL generation.

**This service holds no direct database connection or credentials of any
kind.** Both the real business-data queries and Vanna's own training-data
store (schema DDL, documentation, example question→SQL pairs) go through
`mcp-backend-service` — a separate MCP server that owns the only real
Postgres connection in the whole system — over MCP, via `src/mcp_client.py`.
See `../../mcp-backend-service/README.md` for that service, and
`src/db.py` (business queries) / `src/hybrid_vectorstore.py` (Vanna's
retrieval store) here for how this service calls it.

`architecture.md` in this directory predates this design (it describes a
locally-bundled Postgres and vector store) and is stale — this README is
the accurate reference.

## Prerequisites

- A running `mcp-backend-service` instance, reachable at `MCP_BACKEND_URL`.
- An OpenAI-compatible LLM endpoint for SQL generation.

Neither requires this service to hold any database credentials — that's
the whole point of the MCP split.

## Configuration

This service is one of the containers in the repo root's
`docker-compose.yml` (`customer_module` + `customer_module_train`) and
reads from the repo root's `.env`, not a `.env` in this directory. Copy
`.env.example` (in this folder) for the full list of variables and what
each does — the key ones:

```
MCP_BACKEND_URL=http://mcp-backend-service-host:8000/mcp
MCP_BACKEND_API_KEY=
MCP_BACKEND_TIMEOUT=30

DEFAULT_ROW_LIMIT=5

LLM_PROVIDER=meta
LLM_BASE_URL=https://inference.do-ai.run/v1
LLM_API_KEY=
LLM_MODEL=llama-4-maverick

EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
RETRIEVAL_TOP_K=6

# Optional: require X-API-Key on this service's own HTTP API
API_KEY=
```

## Running (via the repo root's docker-compose)

From the repo root, not this directory:

```bash
docker compose up -d customer_module          # starts the HTTP API
docker compose run --rm customer_module_train # one-time: train Vanna on the schema
```

`customer_module` has no published host port (see the root
`docker-compose.yml`'s comments) — it's reached internally by
`kiotel_chatbot` at `http://customer_module:8000`. For manual testing,
either go through `kiotel_chatbot`'s own chat flow, or:

```bash
docker compose exec customer_module python -m src.main "How many devices are currently licensed?"
docker compose exec customer_module curl -s -X POST http://localhost:8000/ask \
  -H "Content-Type: application/json" -d '{"question": "..."}'
```

**First run only:** training/asking downloads a small local embedding
model (fastembed, `BAAI/bge-small-en-v1.5`) used to embed schema/questions
for retrieval — needs outbound internet once, then it's cached in the
`customer_module_model_cache` Docker volume.

## Usage (CLI)

```bash
python -m src.main "How many devices are currently licensed?"
python -m src.main "List the 10 most recent transactions" --no-execute
```

## HTTP API

```bash
curl -X POST http://customer_module:8000/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "How many devices are currently licensed?"}'
```

```json
{
  "question": "How many devices are currently licensed?",
  "sql": "SELECT COUNT(*) AS count FROM devices WHERE is_licensed = true\nLIMIT 5",
  "rows": [{"count": 42}]
}
```

GET variant for quick testing:
```
http://customer_module:8000/ask?question=How%20many%20devices%20are%20licensed%3F
```

Interactive Swagger docs: `http://customer_module:8000/docs` · Health check: `GET /health`

**Auth:** open by default. To require a shared secret, set
`CUSTOMER_MODULE_API_KEY` in the repo root's `.env` (docker-compose maps it
to this service's `API_KEY`), then pass it as a header on every request:
```bash
curl -X POST http://customer_module:8000/ask \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret" \
  -d '{"question": "..."}'
```
A shared-secret header, not real user auth/authorization — keep this
service on a private network in front of anything beyond that.

## Guardrails

Two independent layers, both applied inside `ask()` (`src/main.py`) before
a query ever reaches the real database:

- **`src/sql_guard.py`** — the generated SQL must be a single read-only
  `SELECT`/`WITH...SELECT`; re-validated again by `mcp-backend-service`
  itself before it runs, since a network caller's claim that it already
  validated its own SQL is never trusted.
- **`src/pii_mask.py`** — masks sensitive columns (email, phone, SSN,
  credit card, bank account, password, DOB, address, passport, tax ID,
  IBAN) in the returned rows instead of blocking the request outright.
  Masking is driven by the actual column names a query returns, not by
  how the question was phrased. A single row is only left unmasked if it
  carries exactly one *exemptable* sensitive field (email or phone — a
  plain "what's their contact info" lookup); anything else — a second
  sensitive field bundled in via a JOIN (a broad "tell me everything about
  transaction X" can pull in a related guest's full contact/payment
  details this way), or any occurrence of a non-exemptable field like SSN
  or a password even alone — gets masked. See the module docstring for
  the full reasoning and exactly which fields are/aren't covered.

Both layers log when they act — see `src/main.py`'s `ask()` — including
the question and generated SQL (never the actual masked/leaked values, to
avoid moving sensitive data into the logs instead of fixing the exposure).

## Checking accuracy

`tests/eval_cases.json` holds labeled (question, gold SQL) pairs. Run:

```bash
docker compose exec customer_module python -m tests.eval_accuracy --verbose
```

For each case this generates SQL, runs both the generated and gold queries
(via `mcp-backend-service`), and compares the **result rows** (not the SQL
text — two differently-worded queries can be equally correct). It prints
an overall `execution_accuracy` score plus per-case detail.

Start with 15-30 real questions your team actually asks, covering the
tables/joins you care about most, and re-run this after every training
change (new examples, new model, new prompt) to see if accuracy actually
improved rather than guessing.

## Improving accuracy

Retrieval quality (which tables get pulled in for a given question) is the
main accuracy lever — more than model size. Add real question→SQL examples
to `schema/training_examples.json`:

```json
{
  "question": "How many devices are currently licensed?",
  "sql": "SELECT COUNT(*) FROM devices WHERE is_licensed = true"
}
```

Re-run `docker compose run --rm customer_module_train` after adding
examples — it trains on both the table DDL and every example in that
file, writing to `mcp-backend-service`'s `vanna_ddl`/`vanna_documentation`/
`vanna_sql` tables (never real business row data). Keep these questions
distinct from `tests/eval_cases.json`, since training on the exact eval
questions would make the accuracy score meaningless.

## Project layout

```
services/customer_module/
├── architecture.md          # STALE — predates the MCP design, see the note above
├── README.md
├── .env.example
├── schema/
│   ├── schema_context.json      # table/column/FK schema, source for DDL generation
│   ├── training_examples.json   # hand-written question -> SQL training pairs
│   └── documentation.json       # free-text documentation strings, trained alongside DDL/examples
├── src/
│   ├── config.py
│   ├── mcp_client.py            # MCP client to mcp-backend-service (persistent background thread)
│   ├── db.py                    # execute_readonly_query via mcp_client.py
│   ├── pii_mask.py              # masks sensitive columns in returned rows
│   ├── schema_loader.py         # schema JSON -> DDL statements for training
│   ├── text_to_sql.py           # Vanna (hybrid vector store + hosted LLM) setup
│   ├── hybrid_vectorstore.py    # Vanna retrieval store, via mcp_client.py's vanna_* tools
│   ├── train_vanna.py           # one-time vector store training
│   ├── sql_guard.py             # read-only / single-statement enforcement
│   ├── result_formatter.py      # summarizes long fields, raw-mode escape hatch
│   ├── api.py                   # HTTP API (FastAPI)
│   └── main.py                  # ask() -- the shared CLI/API pipeline
└── tests/
    ├── test_sql_guard.py
    ├── test_pii_mask.py
    └── eval_accuracy.py / eval_cases.json
```

## Tests

```bash
docker compose exec customer_module pytest
```
