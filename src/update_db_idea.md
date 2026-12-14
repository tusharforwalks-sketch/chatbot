# Auto-Sync Document Updates → Vector DB — Design Idea

## Context

Today, updating a source document requires a human to manually re-run an ingestion script, and even then the process is all-or-nothing:

- **`services/kiotel_dashboard_step_guide/scripts/ingest.py`** — reads the single markdown file under `data/raw/`, chunks it, embeds it, and inserts into the `kiotel_chunks` Postgres/pgvector table. Every run calls `vs.delete_all()` first (a full `DELETE FROM kiotel_chunks`), then re-embeds and re-inserts *everything*, even unchanged content. Chunk IDs are random (`uuid4()`), so there's no way to tell whether a chunk is new, changed, or identical to before. No `content_hash`, `updated_at`, or version column exists in the schema (`alembic/versions/0001_initial.py`).
- **`services/customer_module/src/train_vanna.py`** — trains Vanna (text-to-SQL) from hand-maintained JSON files (`schema/schema_context.json`, `training_examples.json`, `documentation.json`) into `vanna_ddl`/`vanna_documentation`/`vanna_sql` tables. Insert is idempotent (`ON CONFLICT (id) DO NOTHING`, id = `sha256(content)`), but there is **no cleanup**: if a row's content changes, the old row is never deleted — it just becomes an orphan, since `remove_training_data()` exists but nothing ever calls it.
- **`services/workflow` (doc_chat)** is not affected by this — it queries `property_document_contents` live via SQL (`ORDER BY updated_at DESC`), so it's already always fresh; the freshness problem is specific to the two embedding pipelines above.

Neither pipeline has a trigger: both are pure manual CLI invocations (or a one-time docker-compose `train` profile), with no file-watcher, cron, or API endpoint.

## Goal

When a source document changes:
1. Automatically detect the change (no human running a script).
2. Re-embed only what changed (not a full wipe-and-rebuild).
3. Remove or version stale embeddings for content that changed or was deleted, instead of leaving orphans or nuking everything.

## Part 1 — Make ingestion incremental & versioned (schema + script change)

This part is needed regardless of which trigger mechanism is chosen below.

**New tracking table** (`documents`):
```
doc_id        uuid primary key      -- uuid5(NAMESPACE_URL, source_path), stable per file
source_path   text
content_hash  text                  -- sha256 of raw file content
version       int                   -- incremented on every change
updated_at    timestamptz
```

**Sync logic** (replaces the blanket `delete_all()` in `ingest.py`):
- For each source file: compute `sha256` of its content.
- Look up `documents` row by `doc_id`.
  - **Missing** → new document: chunk, embed, insert, create `documents` row (version 1).
  - **Hash unchanged** → skip entirely (no re-embed, saves compute/API cost).
  - **Hash changed** → delete only `kiotel_chunks WHERE doc_id = X` (targeted, not `delete_all()`), re-chunk/re-embed just that file, insert with a new `doc_version`, bump the `documents` row's `version`/`content_hash`/`updated_at`.
- For files present in `documents` but missing from disk → delete their chunks (or flag them, see versioning below).

**Deterministic chunk IDs**: switch chunk id from random `uuid4()` to `uuid5(doc_id, chunk_index)` (or hash-of-chunk-content) so re-running against unchanged content naturally upserts onto the same rows instead of relying on a full wipe to avoid duplicates.

**"Versionize instead of delete" option**: add `is_active boolean default true` and `doc_version int` to `kiotel_chunks`. On a content change, mark the old chunks `is_active = false` instead of deleting them, insert the new chunks as `is_active = true`, and have retrieval queries filter on `is_active = true`. This keeps a full audit/rollback trail at the cost of table growth (can be pruned later with a retention job, e.g. "drop inactive chunks older than N days").

**Vanna side**: same idea — diff each training-source JSON entry's hash against a tracking table, and call the existing (currently unused) `remove_training_data(id)` for anything changed/removed, instead of only ever inserting.

## Part 2 — Trigger the sync automatically

Which option fits depends on how documents actually get updated in practice (open question — see below):

| Trigger | Fits when... | Notes |
|---|---|---|
| **CI/CD step** (e.g. GitHub Actions, path-filtered on `services/kiotel_dashboard_step_guide/data/**` or `services/customer_module/schema/**`) | Docs/schema files are edited and committed to git | Cleanest, auditable, no new runtime component; runs the sync script against the target DB on merge. |
| **File-watcher** (Python `watchdog`) inside the ingestion service | Docs live on a mounted volume/shared drive updated outside git | Reacts to filesystem events in near-real-time; needs the service to keep running (not a one-shot container). |
| **API endpoint** (`POST /ingest/sync`) | An internal admin tool/CMS lets non-engineers upload/edit docs | Most decoupled — the CMS calls the endpoint on save; ingestion service becomes a small always-on FastAPI app instead of a CLI script. |
| **Scheduled reconciliation cron** | As a safety net regardless of the above | Periodically re-runs the hash-diff sync so anything missed by a webhook/watcher still gets caught eventually. |

## Open decisions still needed

- How do the source documents (dashboard markdown, Vanna schema JSON) actually get updated today — direct git commits, a shared drive, or a future CMS/admin tool? This decides which trigger mechanism to build first.
- Hard delete vs. soft-delete (`is_active` versioning) for stale chunks — audit/rollback value vs. table growth.
- Whether the same pattern should also cover `services/customer_module`'s training JSON files, or just the dashboard RAG service first.
