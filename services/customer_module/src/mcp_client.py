"""Sync wrapper around the MCP Python SDK's Client, backed by ONE persistent
background thread running its own event loop and one open MCP session for
this process's lifetime, for calling mcp-backend-service's tools from this
service's existing sync call sites (src/db.py, src/hybrid_vectorstore.py).

Deliberately stays sync rather than going fully async: Vanna's `VannaBase`
(vanna.legacy.base) calls this module's overridden methods
(get_related_ddl/get_related_documentation/get_similar_question_sql/add_*)
as plain synchronous method calls from inside its own `generate_sql()` —
that's third-party library behavior this repo doesn't control, so an
`async def` override here would just hand Vanna back an unawaited coroutine
object instead of real retrieval results, silently corrupting SQL
generation. src/db.py's run_query() is called from the same fundamentally-
sync ask() pipeline (src/main.py), so keeping it sync too costs nothing —
see the module-level `_loop` below for why this is just as fast as a native
async call despite the sync interface.

This service holds no direct Postgres connection or credentials of its own
— it used to call a dashboard-owned HTTP gateway (dashboard-gateway-api,
now retired); it calls mcp-backend-service's tools instead, over MCP.

Design: one background thread runs `asyncio.new_event_loop()` +
`loop.run_forever()` for the life of the process, holding one open MCP
`Client`/session opened lazily on first use. Every sync `call_tool()` calls
`asyncio.run_coroutine_threadsafe(coro, loop).result()` to run its work on
that persistent loop/session instead of spinning up a new thread + event
loop + TCP connection + MCP handshake on every call (the old per-call
design cost 3 network round trips per call on a fresh connection, verified
against a live instance — see mcp-backend-service/README.md). If the
persistent session errors (backend restarted, connection dropped), it's
dropped and rebuilt on the next call rather than kept around broken.
"""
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

from src.config import settings


class CircuitBreakerOpenError(RuntimeError):
    """Raised instead of attempting a call while mcp-backend-service is known
    to be failing. Subclasses RuntimeError so it's caught anywhere that
    already handles a plain RuntimeError from this module (e.g. db.py's
    `except RuntimeError` around run_query) without any caller changes."""


class _CircuitBreaker:
    """Same shape as packages/ai_layer/gateway.py's breaker. Duplicated
    rather than shared: this service builds as its own Docker image
    (services/customer_module) with no access to this repo's packages/
    directory, so each service's mcp_client.py carries its own copy."""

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


# Protects against piling up concurrent requests each blocking for up to the
# 300s read timeout while mcp-backend-service (a single, shared instance
# backing every service in this repo) is down or saturated -- once failures
# cross the threshold, subsequent calls fail immediately instead of queuing
# behind the same slow/broken dependency.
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
    return a union or a list gets auto-wrapped by the SDK as
    {"result": ...} instead, since MCP's wire format requires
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
    headers = {"X-API-Key": settings.mcp_backend_api_key} if settings.mcp_backend_api_key else None
    http_client = httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(settings.mcp_backend_timeout, read=300.0))
    return streamable_http_client(settings.mcp_backend_url, http_client=http_client)


# --- persistent background loop, started once, lives for the process ---
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_loop_lock = threading.Lock()

_client: Client | None = None
_client_lock: asyncio.Lock | None = None  # created inside the loop, once


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    if _loop is not None:
        return _loop
    with _loop_lock:
        if _loop is None:
            loop = asyncio.new_event_loop()
            thread = threading.Thread(target=loop.run_forever, daemon=True, name="mcp-client-loop")
            thread.start()
            _loop, _loop_thread = loop, thread
    return _loop


async def _get_client() -> Client:
    global _client, _client_lock
    if _client_lock is None:
        _client_lock = asyncio.Lock()
    if _client is not None:
        return _client
    async with _client_lock:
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


async def _drop_client() -> None:
    global _client
    client, _client = _client, None
    if client is not None:
        try:
            await client.__aexit__(None, None, None)
        except Exception:
            pass


async def _call_tool_async(name: str, arguments: dict) -> Any:
    """Retries once against a freshly-reconnected client on failure. This
    also closes a benign race in _get_client()'s fast path: `_client` is
    read outside the lock, so a concurrent coroutine on this same
    background loop can grab a reference right as another one's error
    handler closes that same session out from under it (this can happen
    even though everything runs on one loop — the two coroutines still
    interleave at the `await client.call_tool(...)` point) — that first
    attempt then fails, but the retry gets a client fetched fresh (after
    the close), so the caller sees a transient reconnect blip resolve
    itself rather than a spurious error.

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
            await _drop_client()
            _breaker.record_failure()
            if attempt == 1:
                raise
            await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
            continue
        _breaker.record_success()
        return _unwrap(result)


def call_tool(name: str, arguments: dict) -> Any:
    """Sync entry point — runs the call on the persistent background loop
    and blocks this thread for the result."""
    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(_call_tool_async(name, arguments), loop)
    return future.result()


def breaker_state() -> str:
    """Local, zero-cost snapshot of the circuit breaker's state (no network
    call) for /health to report degraded when it's open instead of reporting
    healthy while every real request is failing fast."""
    return _breaker.state
