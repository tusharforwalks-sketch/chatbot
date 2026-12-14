"""Python client for kiotel_chatbot, mirroring portals/kiotel_chatbot/static/index.html
exactly: same endpoints, same request/response contracts, driven by code
instead of a human clicking buttons. Used by the case runners in this
package (run_text_cases.py).

Two things worth knowing before writing new cases against this client:

1. /chat/debug (APP_ENV=dev only) returns the routing decision and tool
   results as JSON -- use it for guardrail/tool-routing checks.

2. The live /chat SSE stream never actually emits a top-level {"type":
   "blocked"} event — guardrail blocks show up as {"type": "metadata",
   "guardrail_blocked": true} followed by the explanation as a normal
   {"type": "chunk"} (see run_orchestrator_stream in packages/ai_layer/
   orchestrator.py). index.html's "blocked" branch is accordingly dead code
   client-side today; .chat() below keys off guardrail_blocked, with a
   fallback for a "blocked" event in case that ever gets wired up.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

import httpx


@dataclass
class ChatResult:
    session_id: str
    text: str
    intent: str
    guardrail_blocked: bool
    l1_hit: bool
    l2_hit: bool
    raw_events: list = field(default_factory=list)


class ChatbotClient:
    """Drives the same endpoints/protocols as static/index.html, from code."""

    def __init__(self, base_url: str, api_token: str, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.timeout = timeout

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_token}"}

    # ---- plain HTTP endpoints (all behind the Bearer token except /health) ----

    def health(self) -> dict:
        resp = httpx.get(f"{self.base_url}/health/details", headers=self._headers(), timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def list_tools(self) -> list[str]:
        resp = httpx.get(f"{self.base_url}/debug/tools", headers=self._headers(), timeout=self.timeout)
        resp.raise_for_status()
        return resp.json().get("tools", [])

    def delete_session(self, session_id: str, user_role: str = "user", device_id: Optional[str] = None) -> dict:
        # A session belongs to the (role, device) that created it.
        params = {"user_role": user_role}
        if device_id:
            params["device_id"] = device_id
        resp = httpx.delete(
            f"{self.base_url}/session/{session_id}", params=params, headers=self._headers(), timeout=self.timeout
        )
        resp.raise_for_status()
        return resp.json()

    def cache_stats(self, frontend_version: str = "v1") -> dict:
        resp = httpx.get(
            f"{self.base_url}/cache/stats",
            params={"frontend_version": frontend_version},
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    # ---- POST /chat (SSE) — same contract as index.html's sendMessage() ----

    def chat(
        self,
        message: str,
        session_id: Optional[str] = None,
        user_role: str = "user",
        device_id: Optional[str] = None,
        frontend_version: str = "v1",
    ) -> ChatResult:
        metadata = {"user_role": user_role}
        if device_id:
            metadata["device_id"] = device_id
        payload = {
            "message": message,
            "session_id": session_id,
            "frontend_version": frontend_version,
            "metadata": metadata,
        }

        text_parts: list[str] = []
        intent = "unknown"
        guardrail_blocked = False
        l1_hit = False
        l2_hit = False
        result_session_id = session_id or ""
        raw_events: list = []

        with httpx.Client(timeout=self.timeout) as client:
            with client.stream("POST", f"{self.base_url}/chat", json=payload, headers=self._headers()) as resp:
                resp.raise_for_status()
                buffer = ""
                for text_chunk in resp.iter_text():
                    buffer += text_chunk
                    while "\n\n" in buffer:
                        line, buffer = buffer.split("\n\n", 1)
                        if not line.startswith("data:"):
                            continue
                        data_str = line[len("data:"):].strip()
                        if data_str == "[DONE]":
                            continue
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        raw_events.append(event)

                        etype = event.get("type")
                        if etype == "metadata":
                            result_session_id = event.get("session_id") or result_session_id
                            intent = event.get("intent", intent)
                            guardrail_blocked = event.get("guardrail_blocked", guardrail_blocked)
                            l1_hit = event.get("l1_hit", l1_hit)
                            l2_hit = event.get("l2_hit", l2_hit)
                        elif etype == "chunk":
                            text_parts.append(event.get("text", ""))
                        elif etype == "blocked":
                            # Not emitted by the current server — see module
                            # docstring — kept for forward-compat.
                            guardrail_blocked = True
                            text_parts.append(event.get("message", ""))

        return ChatResult(
            session_id=result_session_id,
            text="".join(text_parts),
            intent=intent,
            guardrail_blocked=guardrail_blocked,
            l1_hit=l1_hit,
            l2_hit=l2_hit,
            raw_events=raw_events,
        )

    # ---- POST /chat/debug — structured, non-streamed (APP_ENV=dev only). ----

    def chat_debug(
        self,
        message: str,
        session_id: Optional[str] = None,
        user_role: str = "user",
        device_id: Optional[str] = None,
    ) -> dict:
        metadata = {"user_role": user_role}
        if device_id:
            metadata["device_id"] = device_id
        payload = {"message": message, "session_id": session_id, "metadata": metadata}
        resp = httpx.post(f"{self.base_url}/chat/debug", json=payload, headers=self._headers(), timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()
