"""Regression test for services/cache/l2_store.py's event-loop-blocking fix:
_embed() (fastembed/ONNX, CPU-bound) used to run synchronously inline inside
async get()/set(), freezing the single event loop kiotel_chatbot runs on for
the duration of every embedding call — including unrelated concurrent
requests. Now dispatched via asyncio.to_thread.

fastembed's real TextEmbedding is faked out (see _install_fake_fastembed
below) so this test never downloads a real model or does real inference —
it only needs to prove the *dispatch* is non-blocking, not that the
embedding model itself works.
"""
import asyncio
import sys
import time
import types

import pytest


def _install_fake_fastembed(sleep_seconds: float):
    fastembed = types.ModuleType("fastembed")

    class FakeTextEmbedding:
        def __init__(self, model_name):
            self.model_name = model_name

        def embed(self, texts):
            time.sleep(sleep_seconds)  # simulate real CPU-bound ONNX inference
            return [[0.1, 0.2, 0.3] for _ in texts]

    fastembed.TextEmbedding = FakeTextEmbedding
    sys.modules["fastembed"] = fastembed


@pytest.fixture
def l2_store(monkeypatch):
    _install_fake_fastembed(sleep_seconds=0.3)
    sys.modules.pop("services.cache.l2_store", None)
    sys.modules.pop("services.cache.mcp_client", None)
    import services.cache.l2_store as mod

    async def _fake_call_tool(name, arguments):
        return None  # cache miss for every lookup — irrelevant to this test

    monkeypatch.setattr(mod, "call_tool", _fake_call_tool)
    return mod


@pytest.mark.asyncio
async def test_embed_does_not_block_event_loop(l2_store):
    """While one coroutine is inside l2_store.get() (embedding "costs" 0.3s
    of simulated CPU work), a concurrently-scheduled cheap coroutine must
    still get to run promptly — proving the embed call was handed off to a
    thread instead of blocking the loop inline.
    """
    other_task_ran_at = None

    async def _cheap_concurrent_task():
        nonlocal other_task_ran_at
        await asyncio.sleep(0.05)
        other_task_ran_at = time.monotonic()

    start = time.monotonic()
    task = asyncio.create_task(_cheap_concurrent_task())
    await l2_store.get("some question", "portal", "1.0.0", "knowledge_query")
    await task

    assert other_task_ran_at is not None
    # If _embed() blocked the loop, the cheap task's 0.05s sleep couldn't
    # complete until *after* the 0.3s embed call finished. It should
    # instead complete close to its own 0.05s deadline, well before that.
    assert other_task_ran_at - start < 0.2


@pytest.mark.asyncio
async def test_get_still_returns_correct_result_via_to_thread(l2_store, monkeypatch):
    async def _fake_call_tool(name, arguments):
        assert name == "cache_lookup"
        assert arguments["embedding"] == [0.1, 0.2, 0.3]
        return {"answer": "cached answer", "intent": "knowledge_query", "score": 0.95}

    monkeypatch.setattr(l2_store, "call_tool", _fake_call_tool)
    result = await l2_store.get("q", "portal", "1.0.0", "knowledge_query")
    assert result == {"answer": "cached answer", "intent": "knowledge_query", "score": 0.95}
