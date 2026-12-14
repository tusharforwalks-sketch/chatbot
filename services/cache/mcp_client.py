import sys
sys.path.insert(0, "/app")

# Async wrapper around the MCP Python SDK's Client, for calling
# mcp-backend-service's tools from this process's async call sites
# (services/cache/l2_store.py, called from packages/ai_layer/orchestrator.py
# — already an async pipeline). This repo no longer holds any direct
# Postgres connection or credentials — services/cache/l2_store.py used to
# call a dashboard-owned HTTP gateway (dashboard-gateway-api, now retired);
# it calls mcp-backend-service's cache_* tools instead, over MCP.
#
# Reuses ONE persistent MCP session across every call (opened lazily on
# first use, kept alive for this process's lifetime) instead of paying a
# fresh TCP connection + MCP initialize handshake per call — the latter
# costs 3 network round trips per call (verified against a live instance:
# initialize, notifications/initialized, tools/call, each on a brand-new
# connection) instead of 1. If the persistent session errors (backend
# restarted, connection dropped), it's dropped and rebuilt on the next
# call rather than kept around broken.

import asyncio
import json
import os
import time
import threading
from typing import Any

import httpx2
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult

MCP_BACKEND_URL = os.getenv("MCP_BACKEND_URL", "http://localhost:8000/mcp")
MCP_BACKEND_API_KEY = os.getenv("MCP_BACKEND_API_KEY", "")
MCP_BACKEND_TIMEOUT = float(os.getenv("MCP_BACKEND_TIMEOUT", "30.0"))

_client: Client | None = None
_lock = asyncio.Lock()


class CircuitBreakerOpenError(RuntimeError):
    """Raised instead of attempting a call while mcp-backend-service is known
    to be failing. Subclasses RuntimeError so it's caught anywhere that
    already handles a plain RuntimeError from this module (e.g. _unwrap's
    is_error path) without any caller changes."""


class _CircuitBreaker:
    """Same shape as packages/ai_layer/gateway.py's breaker. Duplicated
    rather than imported: this module ships inside kiotel_chatbot's own
    image, but the equivalent breaker in customer_module/workflow/
    kiotel_dashboard_step_guide's mcp_client.py runs in a separately-built
    Docker image with no access to this repo's packages/ directory, so each
    copy has to be self-contained."""

    def __init__(self, failure_threshold: int, recovery_timeout: float):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failure_count = 0
        self.state = "closed"
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    def allow_request(self) -> bool:
        with self._lock:
            if self.state == "open":
                if self.opened_at is not None and (time.time() - self.opened_at) >= self.recovery_timeout:
                    self.state = "half_open"
                    return True
                return False
            return True

    def record_success(self) -> None:
        with self._lock:
            self.failure_count = 0
            self.state = "closed"
            self.opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self.failure_count += 1
            if self.failure_count >= self.failure_threshold:
                self.state = "open"
                self.opened_at = time.time()


# Protects against piling up concurrent requests each blocking for up to
# MCP_BACKEND_TIMEOUT/300s read timeout while mcp-backend-service (a single,
# shared instance backing every service in this repo) is down or saturated --
# once failures cross the threshold, subsequent calls fail immediately
# instead of queuing behind the same slow/broken dependency.
_breaker = _CircuitBreaker(
    failure_threshold=int(os.getenv("MCP_BACKEND_CB_FAILURE_THRESHOLD", "5")),
    recovery_timeout=float(os.getenv("MCP_BACKEND_CB_RECOVERY_TIMEOUT", "30")),
)

# Small delay before the single retry below, instead of retrying immediately
# -- an immediate retry storm from many concurrent callers all hitting a
# freshly-dropped connection at once just adds to the load on an already
# struggling backend.
_RETRY_BACKOFF_SECONDS = float(os.getenv("MCP_BACKEND_RETRY_BACKOFF_SECONDS", "0.25"))


def _unwrap(result: CallToolResult) -> Any:
    """mcp-backend-service tools typed to return a plain dict (dict[str, Any])
    come back with that dict directly as structured_content. A tool typed to
    return a union or a list (cache_lookup's dict-or-None) gets auto-wrapped
    by the SDK as {"result": ...} instead, since MCP's wire format requires
    structuredContent to be a top-level object — verified against mcp 2.2.0.
    """
    if result.is_error:
        message = getattr(result.content[0], "text", None) if result.content else None
        raise RuntimeError(message or "mcp-backend-service tool call failed")

    if result.structured_content is not None:
        sc = result.structured_content
        if isinstance(sc, dict) and set(sc.keys()) == {"result"}:
            return sc["result"]
        return sc

    if not result.content:
        return None
    text = getattr(result.content[0], "text", None)
    return json.loads(text) if text is not None else None


def _new_transport():
    headers = {"X-API-Key": MCP_BACKEND_API_KEY} if MCP_BACKEND_API_KEY else None
    http_client = httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(MCP_BACKEND_TIMEOUT, read=300.0))
    return streamable_http_client(MCP_BACKEND_URL, http_client=http_client)


async def _get_client() -> Client:
    global _client
    if _client is not None:
        return _client
    async with _lock:
        if _client is None:
            # mode="legacy" skips the mcp 2.2.0 client's default "auto" discover
            # probe (server/discover) before falling back to a plain initialize --
            # against mcp-backend-service, that fallback fails on the
            # already-touched session even though a bare initialize on a fresh
            # connection succeeds (verified directly). "legacy" goes straight to
            # that working plain-initialize handshake instead.
            client = Client(_new_transport(), mode="legacy")
            await client.__aenter__()
            _client = client
    return _client


async def close() -> None:
    """Call from kiotel_chatbot's own FastAPI shutdown hook for a clean
    teardown — see portals/kiotel_chatbot/main.py's lifespan."""
    global _client
    async with _lock:
        client, _client = _client, None
    if client is not None:
        try:
            await client.__aexit__(None, None, None)
        except Exception:
            pass


async def call_tool(name: str, arguments: dict) -> Any:
    """Retries once against a freshly-reconnected client on failure. This
    also closes a benign race in _get_client()'s fast path: `_client` is
    read outside the lock, so a caller can grab a reference right as a
    concurrent caller's error handler closes that same session out from
    under it — that first attempt then fails, but the retry gets a client
    fetched fresh (after the close), so the caller sees a transient
    reconnect blip resolve itself rather than a spurious error.

    Guarded by a circuit breaker: once repeated failures cross the
    threshold, calls fail immediately (CircuitBreakerOpenError) instead of
    each new caller blocking for the full connect/read timeout against a
    backend that's already known to be down.
    """
    if not _breaker.allow_request():
        raise CircuitBreakerOpenError("mcp-backend-service circuit breaker is open; failing fast.")

    for attempt in range(2):
        client = await _get_client()
        try:
            result = await client.call_tool(name, arguments)
        except Exception:
            # Session might be dead (server restarted, connection dropped,
            # or closed by a concurrent caller above) -- drop it so the
            # retry (or the next call, if this was already the retry)
            # reconnects instead of repeatedly failing against it.
            await close()
            _breaker.record_failure()
            if attempt == 1:
                raise
            await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
            continue
        _breaker.record_success()
        return _unwrap(result)


def breaker_state() -> str:
    """Local, zero-cost snapshot of the circuit breaker's state (no network
    call) for /health to report degraded when it's open instead of reporting
    healthy while every real request is failing fast."""
    return _breaker.state
