> **Status (2026-12):** `agent_behavior`, `ai_agent_execution`, the `guest` role and voice were
> removed from this repo. API-key auth (`API_KEYS`, one key per consumer) is implemented in
> kiotel_rag, customer_module and doc_chat. See ARCHITECTURE.md for the current design.

Mechanically, the exchange itself doesn't change — the chatbot already talks to these services this exact way today (POST /ask to customer_module, POST /chat to doc_chat, POST /query to kiotel_rag, etc.), it's just doing it over a private Docker network right now. What changes is the path the request travels and how it proves it's allowed to be there. Here's the full picture.

What the exchange looks like (unchanged)

- Protocol: plain HTTPS requests, JSON in, JSON (or a streamed token-by-token response, for the chat-like ones) out. Same as today.
- Shape: each backend already has a fixed contract — customer_module takes {question}, doc_chat takes {query, user_role, device_id}, kiotel_rag takes {question}, etc. None of that needs to change.
- Direction: always chatbot → backend, never the other way. The dashboard side never calls into the chatbot to fetch data.

What's newly required to make that exchange safe over the open internet

1. A real, permanent web address for each service — right now the chatbot reaches them by an internal nickname (http://customer_module:8000) that only works inside one Docker setup. Each service needs a real domain (e.g. queryweaver.kiotel.co, docchat.kiotel.co) with an HTTPS certificate, so the connection is both reachable from outside and encrypted in transit.

2. Something sitting in front of each service to guard the door — a reverse proxy / gateway that terminates that HTTPS certificate and checks two things before the request is even allowed to reach the actual app:
- An IP allowlist: only requests coming from the chatbot's known server address (and later, PMS's, if that happens) get through at all. Everyone else is rejected at the door, before any app code runs.
- This is the main real defense once these are public — nothing else here matters much if this isn't in place.

3. An API key on every request, as a second layer behind the allowlist — customer_module already checks for one (X-API-Key header); doc_chat, kiotel_rag, agent_behavior, and ai_agent_execution currently accept anyone with none required, so a small check needs to be added to each. Best practice: a separate key per consumer (chatbot gets its own key, PMS would get a different one later), so if one leaks you can revoke just that one.

4. A fixed, unchanging outbound address for the chatbot itself — the allowlist in step 2 only works if the chatbot's own address doesn't randomly change. If wherever the chatbot ends up hosted assigns it a floating/dynamic IP (common on some cloud platforms), that needs a static IP or NAT gateway pinned to it first — otherwise the allowlist has nothing stable to allow, and item 2 quietly stops working.

5. The keys and URLs actually handed over — once 1–4 exist, the dashboard side hands the chatbot's operator: one URL + one API key per service. Those get dropped into the chatbot's .env (CUSTOMER_MODULE_URL, CUSTOMER_MODULE_API_KEY, DOC_CHAT_URL + its key, and so on). Nothing else on the chatbot side changes.

6. Some basic logging/alerting at that gateway — not strictly required to function, but cheap and worth doing: if a key ever leaks, a sudden traffic spike from an unexpected pattern is how you'd notice.

Who does what

- Dashboard/infra side: provisions the domains + certs, sets up the gateway with the allowlist, adds the missing API-key checks to doc_chat/kiotel_rag/agent_behavior/ai_agent_execution, mints the keys, hands over the URLs+keys.
- Chatbot side: nothing code-wise beyond what we already discussed (removing its own leftover direct DB link) — just drops the received URLs+keys into its .env.
- Whoever hosts the chatbot: needs to confirm/arrange a static outbound IP so the allowlist can actually name it.
