"""Regression tests for packages/ai_layer/gateway.py's load-hardening fixes:
per-call-type circuit breaker isolation, and the reserved rate-limit budget
for the Ollama-receptionist's fallback-to-paid-LLM path. No real LLM
provider is ever contacted — see conftest.py's FakeChatOpenAI.
"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _no_retry_backoff(gateway):
    """safe_invoke() sleeps between retries (BASE_BACKOFF_SECONDS, default
    0.5s) — irrelevant to what these tests check and would just slow them
    down, so zero it out for this module only."""
    gateway.BASE_BACKOFF_SECONDS = 0
    gateway.MAX_BACKOFF_SECONDS = 0


async def _fail_n_times(gateway, breaker_key: str, n: int):
    """Directly drives a breaker's own state machine `n` times — avoids
    coupling these tests to safe_invoke's internal retry count (each fully
    failing call records more than one failure, since MAX_RETRIES > 1)."""
    for _ in range(n):
        gateway._breakers[breaker_key].record_failure()


@pytest.mark.asyncio
async def test_faithfulness_failures_do_not_trip_generate_breaker(gateway):
    """Before this fix, one shared CircuitBreaker covered every call type —
    a burst of faithfulness-check failures would fail-fast unrelated main
    answer generation too. Now they're isolated per call type.
    """
    await _fail_n_times(gateway, "faithfulness", gateway._CB_FAILURE_THRESHOLD)

    assert gateway._breakers["faithfulness"].state == "open"
    assert gateway._breakers["generate"].state == "closed"

    # Main generate path must still work normally — not fail-fast just
    # because the faithfulness breaker tripped.
    gateway.client.queue_response("a real answer")
    result = await gateway.call_llm("system prompt", [], "hello")
    assert result == "a real answer"

    # And the faithfulness call type itself now fails fast without ever
    # reaching the (fake) LLM.
    with pytest.raises(gateway.CircuitBreakerOpenError):
        await gateway.call_llm_for_faithfulness("resp", "ctx")


@pytest.mark.asyncio
async def test_classify_failures_do_not_trip_rewrite_breaker(gateway):
    await _fail_n_times(gateway, "classify", gateway._CB_FAILURE_THRESHOLD)

    assert gateway._breakers["classify"].state == "open"
    assert gateway._breakers["rewrite"].state == "closed"

    # call_llm_for_classify_and_route catches everything internally
    # (including CircuitBreakerOpenError) and returns a safe fallback dict
    # rather than raising — verify that still happens correctly now that
    # the breaker is open.
    result = await gateway.call_llm_for_classify_and_route("q", [{"name": "svc"}])
    assert result["query_type"] == "service_query"


@pytest.mark.asyncio
async def test_open_breaker_fails_fast_under_concurrent_load(gateway):
    """The core "heavy load" regression: once a call type's breaker is open,
    concurrent callers must fail in microseconds (CircuitBreakerOpenError)
    rather than each one attempting (and blocking on) a real call, and must
    not consume any of the shared rate-limiter's token budget.
    """
    await _fail_n_times(gateway, "faithfulness", gateway._CB_FAILURE_THRESHOLD)
    assert gateway._breakers["faithfulness"].state == "open"

    async def _one_call():
        with pytest.raises(gateway.CircuitBreakerOpenError):
            await gateway.safe_invoke([], llm_client=gateway._faithfulness_client)

    tokens_before = gateway._rate_limiter.tokens
    # 50 concurrent callers against an open breaker.
    await asyncio.gather(*[_one_call() for _ in range(50)])
    assert gateway._rate_limiter.tokens == tokens_before


@pytest.mark.asyncio
async def test_receptionist_fallback_uses_reserved_budget_not_shared_bucket(gateway):
    """A chit-chat storm during an Ollama outage must not be able to exhaust
    the shared _rate_limiter budget that real business queries (classify/
    rewrite/faithfulness/generate) depend on.
    """
    for _ in range(gateway._receptionist_circuit_breaker.failure_threshold):
        gateway._receptionist_circuit_breaker.record_failure()
    assert not gateway._receptionist_circuit_breaker.allow_request()

    shared_tokens_before = gateway._rate_limiter.tokens
    fallback_tokens_before = gateway._receptionist_fallback_rate_limiter.tokens
    gateway.client.queue_response("fallback answer")
    reply = await gateway.call_ollama_receptionist("hi", [], user_role="user")

    assert reply == "fallback answer"
    # The shared bucket for real business calls must be untouched.
    assert gateway._rate_limiter.tokens == shared_tokens_before
    # The reserved fallback bucket is what actually got consumed instead.
    assert gateway._receptionist_fallback_rate_limiter.tokens < fallback_tokens_before


@pytest.mark.asyncio
async def test_receptionist_fallback_exhaustion_does_not_starve_generate(gateway):
    """Even if the reserved fallback bucket is completely drained, real
    business calls on the shared bucket must still go through.
    """
    gateway._receptionist_fallback_rate_limiter.tokens = 0
    gateway.RATE_LIMIT_WAIT_TIMEOUT = 0.05  # keep the test fast

    with pytest.raises(gateway.RateLimitExceededError):
        await gateway.call_llm(
            "sys", [], "hi", rate_limiter=gateway._receptionist_fallback_rate_limiter
        )

    # Meanwhile the shared bucket (used by real business calls) is untouched
    # and generate still works.
    gateway.client.queue_response("real answer")
    result = await gateway.call_llm("sys", [], "hello")
    assert result == "real answer"


@pytest.mark.asyncio
async def test_call_llm_stream_uses_generate_breaker(gateway):
    """call_llm_stream checks a breaker directly (doesn't go through
    safe_invoke) — verify it was rewired to the isolated "generate" breaker
    rather than a stale/removed global, and that it's affected by generate
    failures but not by unrelated call types.
    """
    await _fail_n_times(gateway, "faithfulness", gateway._CB_FAILURE_THRESHOLD)

    chunks = []
    async for chunk in gateway.call_llm_stream("sys", [], "hi"):
        chunks.append(chunk)
    assert "".join(chunks) == "ok"

    await _fail_n_times(gateway, "generate", gateway._CB_FAILURE_THRESHOLD)
    with pytest.raises(gateway.CircuitBreakerOpenError):
        async for _ in gateway.call_llm_stream("sys", [], "hi"):
            pass
