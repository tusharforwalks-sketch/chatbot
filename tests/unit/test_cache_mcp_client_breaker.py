"""Regression tests for the circuit breaker + retry backoff added to
services/cache/mcp_client.py's call_tool(). No real connection to
mcp-backend-service is ever made — _get_client() is monkeypatched to return
a fake client object that raises/succeeds on command, so these tests
exercise exactly the breaker/backoff logic that changed, not the MCP
transport itself (which the existing repo behavior already owned and this
change doesn't touch).
"""
import sys

import pytest


@pytest.fixture
def mcp_client(monkeypatch):
    monkeypatch.setenv("MCP_BACKEND_CB_FAILURE_THRESHOLD", "3")
    monkeypatch.setenv("MCP_BACKEND_CB_RECOVERY_TIMEOUT", "30")
    monkeypatch.setenv("MCP_BACKEND_RETRY_BACKOFF_SECONDS", "0")  # keep tests fast
    sys.modules.pop("services.cache.mcp_client", None)
    import services.cache.mcp_client as mod
    return mod


class _FakeToolResult:
    def __init__(self, value):
        self.is_error = False
        self.structured_content = {"ok": value}
        self.content = None


class _FakeClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)  # list of Exception or plain value
        self.calls = 0

    async def call_tool(self, name, arguments):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _FakeToolResult(outcome)


@pytest.mark.asyncio
async def test_successful_call_records_success_and_returns_result(mcp_client, monkeypatch):
    fake = _FakeClient(["hello"])
    monkeypatch.setattr(mcp_client, "_get_client", lambda: _async_return(fake))
    monkeypatch.setattr(mcp_client, "close", _async_noop)

    result = await mcp_client.call_tool("some_tool", {})
    assert result == {"ok": "hello"}
    assert mcp_client._breaker.state == "closed"


@pytest.mark.asyncio
async def test_transient_failure_retries_once_then_succeeds(mcp_client, monkeypatch):
    fake = _FakeClient([ConnectionError("dropped"), "recovered"])
    monkeypatch.setattr(mcp_client, "_get_client", lambda: _async_return(fake))
    monkeypatch.setattr(mcp_client, "close", _async_noop)

    result = await mcp_client.call_tool("some_tool", {})
    assert result == {"ok": "recovered"}
    assert fake.calls == 2
    # One failure was recorded but it self-healed, so the breaker stays shut.
    assert mcp_client._breaker.state == "closed"


@pytest.mark.asyncio
async def test_breaker_opens_after_threshold_and_then_fails_fast(mcp_client, monkeypatch):
    threshold = mcp_client._breaker.failure_threshold

    call_attempts = {"n": 0}

    async def _get_client_always_fails():
        call_attempts["n"] += 1
        return _FakeClient([ConnectionError("down"), ConnectionError("down")])

    monkeypatch.setattr(mcp_client, "_get_client", _get_client_always_fails)
    monkeypatch.setattr(mcp_client, "close", _async_noop)

    # Each call_tool() invocation retries once internally (2 failures
    # recorded per call), so it takes ceil(threshold/2) outer calls to open.
    outer_calls_to_open = 0
    while mcp_client._breaker.state != "open":
        outer_calls_to_open += 1
        with pytest.raises(ConnectionError):
            await mcp_client.call_tool("some_tool", {})
        if outer_calls_to_open > threshold:
            pytest.fail("breaker never opened")

    attempts_before_open = call_attempts["n"]

    # Now that the breaker is open, calls must fail fast (CircuitBreakerOpenError)
    # WITHOUT ever calling _get_client() again — i.e. no attempt to reach
    # mcp-backend-service at all, exactly the "heavy load pile-up" fix.
    with pytest.raises(mcp_client.CircuitBreakerOpenError):
        await mcp_client.call_tool("some_tool", {})
    assert call_attempts["n"] == attempts_before_open


@pytest.mark.asyncio
async def test_application_level_tool_error_does_not_trip_breaker(mcp_client, monkeypatch):
    """A tool call that succeeds at the transport level but returns
    is_error=True (e.g. bad arguments) is an application error, not a
    backend-health signal, and must not count against the breaker."""

    class _ErrorResult:
        is_error = True

        class _Content:
            text = "bad arguments"

        content = [_Content()]

    class _FakeClientAppError:
        async def call_tool(self, name, arguments):
            return _ErrorResult()

    monkeypatch.setattr(mcp_client, "_get_client", lambda: _async_return(_FakeClientAppError()))
    monkeypatch.setattr(mcp_client, "close", _async_noop)

    with pytest.raises(RuntimeError, match="bad arguments"):
        await mcp_client.call_tool("some_tool", {"bad": "args"})

    assert mcp_client._breaker.state == "closed"
    assert mcp_client._breaker.failure_count == 0


async def _async_return(value):
    return value


async def _async_noop(*args, **kwargs):
    return None
