"""Regression test for src/generation/llm_client.py's event-loop-blocking
fix. Before this fix, LLMClient wrapped the *synchronous* openai.OpenAI
client, and rag_chain.py's query() (an async generator) iterated its
streaming response with a plain `for` loop — no asyncio.to_thread, no
async client. Since this service runs a single uvicorn worker, that froze
the entire process (including unrelated concurrent RAG queries and
/health) for the full duration of every streamed LLM response.

No real LLM provider is contacted — openai.AsyncOpenAI is replaced with a
fake that simulates the real shape (an async iterator of SSE-style delta
chunks, with a delay between chunks standing in for real network wait
time) so this test can prove the *dispatch* is now genuinely async.
"""
import asyncio
import sys
import time
import types

import pytest


def _make_fake_async_openai(tokens, delay):
    class _FakeStreamResponse:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for t in tokens:
                await asyncio.sleep(delay)  # stands in for real network wait
                yield types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=t))]
                )

    class _FakeCompletions:
        async def create(self, **kwargs):
            if kwargs.get("stream"):
                return _FakeStreamResponse()
            full = "".join(tokens)
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=full))],
                usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeAsyncOpenAI:
        def __init__(self, api_key=None, base_url=None):
            self.chat = _FakeChat()

    return _FakeAsyncOpenAI


@pytest.fixture
def llm_client_module():
    sys.modules.pop("src.generation.llm_client", None)
    import src.generation.llm_client as mod
    return mod


@pytest.mark.asyncio
async def test_streaming_chat_does_not_block_event_loop(llm_client_module, monkeypatch):
    monkeypatch.setattr(
        llm_client_module, "AsyncOpenAI", _make_fake_async_openai(["hel", "lo", " world"], delay=0.1)
    )
    client = llm_client_module.LLMClient()

    other_ran_at = None

    async def _cheap_concurrent_task():
        nonlocal other_ran_at
        await asyncio.sleep(0.05)
        other_ran_at = time.monotonic()

    start = time.monotonic()
    task = asyncio.create_task(_cheap_concurrent_task())

    stream = await client.chat([{"role": "user", "content": "hi"}], stream=True)
    collected = []
    async for chunk in stream:
        collected.append(chunk)
    await task

    assert "".join(collected) == "hello world"
    assert other_ran_at is not None
    # 3 chunks * 0.1s = 0.3s total streaming time. If this were still a
    # blocking sync loop, the cheap task's 0.05s sleep couldn't complete
    # until the whole stream finished (~0.3s). It should instead complete
    # close to its own 0.05s deadline.
    assert other_ran_at - start < 0.2


@pytest.mark.asyncio
async def test_non_streaming_chat_still_works(llm_client_module, monkeypatch):
    monkeypatch.setattr(llm_client_module, "AsyncOpenAI", _make_fake_async_openai(["full answer"], delay=0))
    client = llm_client_module.LLMClient()
    result = await client.chat([{"role": "user", "content": "hi"}], stream=False)
    assert result == "full answer"


@pytest.mark.asyncio
async def test_stream_chunk_error_is_logged_and_stops_cleanly(llm_client_module, monkeypatch):
    """A malformed chunk (no .choices) must not crash the generator."""

    class _BadChunk:
        choices = []

    class _FakeBadStream:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield types.SimpleNamespace(choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="ok"))])
            yield _BadChunk()

    class _FakeCompletions:
        async def create(self, **kwargs):
            return _FakeBadStream()

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeAsyncOpenAI:
        def __init__(self, api_key=None, base_url=None):
            self.chat = _FakeChat()

    monkeypatch.setattr(llm_client_module, "AsyncOpenAI", _FakeAsyncOpenAI)
    client = llm_client_module.LLMClient()
    stream = await client.chat([{"role": "user", "content": "hi"}], stream=True)
    collected = [chunk async for chunk in stream]
    assert collected == ["ok"]
