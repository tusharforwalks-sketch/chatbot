> **Status (2026-12):** `agent_behavior`, `ai_agent_execution`, the `guest` role and voice were
> removed from this repo. API-key auth (`API_KEYS`, one key per consumer) is implemented in
> kiotel_rag, customer_module and doc_chat. See ARCHITECTURE.md for the current design.

# Independent Chatbot Deployment — DB Access via a Gateway

> Supersedes the first draft of this file, which assumed 3 dashboards each
> with their own database (a multi-tenant registry). The real shape is
> simpler: there's **one** Kiotel business DB. The problem is that the
> services which reach it are only network-reachable from inside one
> docker-compose stack, so an independently-deployed chatbot — or PMS,
> a separate product that also needs this data — can't get to it.

## Context

Role-based access already works and isn't part of this problem: agents get
`kiotel_dashboard_step_guide` + `workflow` (doc_chat), guests get
`agent_behavior` + `ai_agent_execution`, admins get everything — enforced by
`ToolRegistry.portal_ids` (`packages/ai_layer/tool_registry.py:30-34`) and
per-tool `user_role` checks (`_ALLOWED_ROLES` in
`services/customer_module/tool.py:23`, `REQUIRED_USER_ROLE` for doc_chat).
None of that changes here.

What actually blocks independent deployment:

- `customer_module` (NL → SQL → Postgres) and `doc_chat` (property docs) hold
  the only DB credentials in the system and run as containers inside
  `docker-compose.yml:134-241`, on the same Docker network as
  `kiotel_chatbot` — by design, "no published host port... reached only
  internally." That network is presumably inside Kiotel Dashboard's own
  infra, wherever the real business DB lives.
- The chatbot's client code for these is **already** env-var driven, not
  hardcoded — `CUSTOMER_MODULE_URL` / `CUSTOMER_MODULE_API_KEY`
  (`services/customer_module/tool.py:17-19`) and `DOC_CHAT_URL`
  (`services/workflow/tool.py:22-23`). The blocker is that those URLs
  currently only resolve *inside that one compose network* — there's
  nothing for a chatbot deployed on a different server, or for PMS, to
  point at.
- `doc_chat` has **no real auth today** — its `user_role` gate is
  "self-declared, not real auth" (comment at `docker-compose.yml:223`).
  That's fine when it's unreachable from outside the compose network; it
  stops being fine the moment it's exposed further.

## Goal

One standalone, authenticated HTTPS service in front of `customer_module` +
`doc_chat`, hosted wherever the Kiotel business DB is actually reachable,
that any independently-deployed consumer — `kiotel_chatbot`, PMS, future
dashboards — can call with just a URL + API key. No consumer other than that
one service ever gets DB credentials or DB network access.

## How it works

```
kiotel_chatbot (own server)  ─┐
                               ├──▶  HTTPS + API key + IP allowlist  ──▶  customer_module / doc_chat  ──▶  Kiotel DB
PMS (own server)             ─┘        (gateway, public but locked down)      (unchanged: direct creds,
                                                                                 SQL Guard, read-only role)
```

### 1. Pull `customer_module` / `doc_chat` out of the chatbot's compose stack

They keep their direct DB credentials exactly as today — that boundary
doesn't move. What changes is *where* they run: as their own deployment,
hosted on/near whatever network already has a route to the Kiotel DB,
instead of bundled with `kiotel_chatbot`'s stack. This is the actual
"independent deployment" move for the chatbot: once these two services live
on their own, `kiotel_chatbot` no longer needs to be co-located with
anything DB-related — it just needs a URL.

### 2. Expose them over public HTTPS, locked down (per your call)

- Real subdomains + TLS in front (e.g. `queryweaver.kiotel.co`,
  `docchat.kiotel.co}`), terminated at a reverse proxy / cloud load balancer
  — not the FastAPI process directly.
- **IP allowlist at the gateway/firewall** — the primary control. Only the
  known egress IP(s) of the chatbot's server and PMS's server are allowed
  through; everyone else gets rejected before the request reaches the app.
- **API key as defense-in-depth behind the allowlist** — `customer_module`
  already has this (`api.py:26-31`, `X-API-Key` header); it just needs a
  real non-empty `API_KEY` now that it's public instead of Docker-internal.
  `doc_chat` needs the same mechanism added — it has none today.
- Rate limiting at the gateway is a cheap add worth doing once this is
  public, even with the allowlist in place.
- No app-code change to make them "reachable" — they already bind
  `0.0.0.0:8000`; "no published host port" was purely a compose-file
  choice. Publishing = mapping the port behind the gateway above.

### 3. Point every independent consumer at the new URL

- `kiotel_chatbot`, deployed wherever: set `CUSTOMER_MODULE_URL`,
  `CUSTOMER_MODULE_API_KEY`, `DOC_CHAT_URL` (+ its new API key) in its own
  `.env` to the public gateway URLs. Zero code change — already
  parameterized.
- PMS: hand its team the two URLs + API keys. It's an external HTTP client
  from this repo's point of view — PMS's own stack calls `POST /ask` /
  `POST /chat` with the header, same contract `kiotel_chatbot` uses.
- Keep exactly one path for everyone, including whatever currently talks to
  these services from inside Kiotel Dashboard's network — no special-cased
  "internal" shortcut, so there's only one auth/access story to reason
  about.

### 4. What stays exactly as-is

- Role/portal tool gating — orthogonal axis ("which tools can this user see")
  vs. this change ("how does a tool reach the DB").
- SQL Guard (`services/customer_module/src/sql_guard.py`) and the read-only
  DB role — unchanged, still the safety net no matter who's calling.
- `agent_behavior` / `ai_agent_execution` — don't touch the DB at all
  (static-text lookup / stubbed dashboard client per `docker-compose.yml`
  comments), so out of scope here even though guests use them.

## Security notes specific to going public

- **Add API-key auth to `doc_chat` before exposing it** — non-negotiable
  given its current gate is self-declared, not real auth.
- **Static egress IPs required for the allowlist to hold.** If either the
  chatbot's or PMS's hosting is autoscaled/dynamic-IP, the allowlist needs a
  NAT gateway or static egress IP pinned for that deployment — otherwise the
  allowlist can't actually be maintained and degrades toward "open to
  anyone with the key." Worth confirming before committing to this path.
- **Separate API keys per consumer** (chatbot vs. PMS vs. any future one) so
  a leaked/compromised key can be rotated for one without affecting the
  other. `api.py` currently checks a single `API_KEY` — trivial to extend
  to a small `{key: label}` map for this.
- Consider basic request logging/rate-limit alerting at the gateway so a
  leaked key shows up as a traffic spike — nothing like this exists today.

## Rollout path

1. Add API-key auth to `doc_chat`, mirroring `customer_module`'s existing
   pattern (`api.py:26-31`).
2. Move `customer_module` + `doc_chat` out of `chatbot/docker-compose.yml`
   into their own deployment, hosted wherever the Kiotel DB is
   network-reachable.
3. Put both behind a TLS-terminating gateway with a real API key + IP
   allowlist — infra/compose config only, no app code.
4. Point `kiotel_chatbot`'s own `.env` at the new public URLs and deploy it
   independently, anywhere.
5. Hand PMS's team the URLs + its own API key.

## Open decisions

- Who provisions the subdomain + TLS cert for the gateway?
- Are the chatbot's and PMS's hosting environments static-IP enough to
  allowlist as-is, or does this need a NAT gateway first?
- Per-consumer API keys — recommended, small change to `api.py`.
- Should `doc_chat`'s new API key be shared with `customer_module`'s or
  kept separate? Recommend separate — they're logically distinct services
  even when colocated behind the same gateway.
