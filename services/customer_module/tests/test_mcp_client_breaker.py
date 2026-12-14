"""Regression tests for the circuit breaker + retry backoff added to
src/mcp_client.py's call_tool() (the sync wrapper around the persistent
background-thread MCP session). No real connection to mcp-backend-service
is made — _get_client() is monkeypatched to return a fake client, so this
exercises exactly the breaker/backoff logic that changed.
"""
import sys

import pytest


@pytest.fixture
def mcp_client(monkeypatch):
    monkeypatch.setenv("MCP_BACKEND_CB_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("MCP_BACKEND_CB_RECOVERY_TIMEOUT", "30")
    monkeypatch.setenv("MCP_BACKEND_RETRY_BACKOFF_SECONDS", "0")
    sys.modules.pop("src.mcp_client", None)
    import src.mcp_client as mod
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


async def _async_return(value):
    return value


async def _async_noop(*args, **kwargs):
    return None


def test_successful_call_via_background_loop(mcp_client, monkeypatch):
    fake = _FakeClient(["hello"])
    monkeypatch.setattr(mcp_client, "_get_client", lambda: _async_return(fake))
    monkeypatch.setattr(mcp_client, "_drop_client", _async_noop)

    result = mcp_client.call_tool("some_tool", {})  # sync entry point
    assert result == {"ok": "hello"}
    assert mcp_client._breaker.state == "closed"


def test_breaker_opens_after_threshold_and_fails_fast(mcp_client, monkeypatch):
    call_count = {"n": 0}

    async def _get_client_always_fails():
        call_count["n"] += 1
        return _FakeClient([ConnectionError("down"), ConnectionError("down")])

    monkeypatch.setattr(mcp_client, "_get_client", _get_client_always_fails)
    monkeypatch.setattr(mcp_client, "_drop_client", _async_noop)

    threshold = mcp_client._breaker.failure_threshold
    outer_calls = 0
    while mcp_client._breaker.state != "open":
        outer_calls += 1
        with pytest.raises(ConnectionError):
            mcp_client.call_tool("some_tool", {})
        if outer_calls > threshold + 2:
            pytest.fail("breaker never opened")

    calls_before_open = call_count["n"]

    with pytest.raises(mcp_client.CircuitBreakerOpenError):
        mcp_client.call_tool("some_tool", {})
    # Fails fast without ever touching the background loop/session again.
    assert call_count["n"] == calls_before_open
