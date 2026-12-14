"""Smoke test for the circuit breaker added to app/mcp_client.py's
call_tool() — structurally identical to services/cache/mcp_client.py's
(see tests/unit/test_cache_mcp_client_breaker.py in the repo root for the
exhaustive version); this just confirms the same behavior holds in this
service's copy. No real connection to mcp-backend-service is made.
"""
import sys
import types

import pytest


@pytest.fixture
def mcp_client(monkeypatch):
    monkeypatch.setenv("MCP_BACKEND_CB_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("MCP_BACKEND_RETRY_BACKOFF_SECONDS", "0")
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.mcp_client as mod
    return mod


class _FakeToolResult:
    def __init__(self, value):
        self.is_error = False
        self.structured_content = {"ok": value}
        self.content = None


class _FakeClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    async def call_tool(self, name, arguments):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _FakeToolResult(outcome)


async def _async_noop(*a, **k):
    return None


@pytest.mark.asyncio
async def test_breaker_opens_and_fails_fast(mcp_client, monkeypatch):
    settings = types.SimpleNamespace(mcp_backend_url="x", mcp_backend_api_key="", mcp_backend_timeout=1.0)

    call_count = {"n": 0}

    async def _get_client_always_fails(_settings):
        call_count["n"] += 1
        return _FakeClient([ConnectionError("down"), ConnectionError("down")])

    monkeypatch.setattr(mcp_client, "_get_client", _get_client_always_fails)
    monkeypatch.setattr(mcp_client, "close", _async_noop)

    threshold = mcp_client._breaker.failure_threshold
    outer = 0
    while mcp_client._breaker.state != "open":
        outer += 1
        with pytest.raises(ConnectionError):
            await mcp_client.call_tool(settings, "some_tool", {})
        if outer > threshold + 2:
            pytest.fail("breaker never opened")

    calls_before_open = call_count["n"]
    with pytest.raises(mcp_client.CircuitBreakerOpenError):
        await mcp_client.call_tool(settings, "some_tool", {})
    assert call_count["n"] == calls_before_open
