"""Shared fixtures for the fast, no-network unit tests under tests/unit/.

These tests exercise real repo modules (packages/ai_layer/gateway.py,
services/cache/*) but fake out the heavy/network-touching third-party
dependencies (langchain_openai's real ChatOpenAI, fastembed's real ONNX
model) so they run in milliseconds with zero calls to any real LLM
provider, mcp-backend-service, or embedding-model download — consistent
with this being pure regression coverage for the load-hardening changes,
not an integration/e2e suite.
"""
import sys
import types

import pytest


class FakeAIMessageChunk:
    def __init__(self, content):
        self.content = content


class FakeResponse:
    def __init__(self, content):
        self.content = content


class FakeChatOpenAI:
    """Stand-in for langchain_openai.ChatOpenAI. Construction just records
    kwargs (mirrors packages/ai_layer/gateway.py's module-level client
    instances); each instance's queued responses/exceptions are consumed in
    order by ainvoke(), falling back to a canned "ok" response so call sites
    that don't care about the exact reply still work.
    """

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.queue: list = []

    def queue_response(self, content: str):
        self.queue.append(FakeResponse(content))

    def queue_exception(self, exc: Exception):
        self.queue.append(exc)

    async def ainvoke(self, messages):
        if self.queue:
            item = self.queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        return FakeResponse("ok")

    async def astream(self, messages):
        if self.queue:
            item = self.queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            content = item.content
        else:
            content = "ok"
        for ch in content:
            yield FakeAIMessageChunk(ch)


def _install_fake_langchain():
    langchain_openai = types.ModuleType("langchain_openai")
    langchain_openai.ChatOpenAI = FakeChatOpenAI
    sys.modules["langchain_openai"] = langchain_openai

    langchain_core = types.ModuleType("langchain_core")
    langchain_core_messages = types.ModuleType("langchain_core.messages")

    class SystemMessage:
        def __init__(self, content):
            self.content = content

    class HumanMessage:
        def __init__(self, content):
            self.content = content

    class AIMessage:
        def __init__(self, content):
            self.content = content

    langchain_core_messages.SystemMessage = SystemMessage
    langchain_core_messages.HumanMessage = HumanMessage
    langchain_core_messages.AIMessage = AIMessage
    langchain_core.messages = langchain_core_messages
    sys.modules["langchain_core"] = langchain_core
    sys.modules["langchain_core.messages"] = langchain_core_messages


_install_fake_langchain()


@pytest.fixture
def gateway(monkeypatch):
    """Fresh import of packages.ai_layer.gateway with clean breaker/rate
    limiter state per test (module-level singletons would otherwise leak
    open-breaker state between tests)."""
    monkeypatch.setenv("LLM_MODEL", "test-model")
    sys.modules.pop("packages.ai_layer.gateway", None)
    import packages.ai_layer.gateway as gw
    return gw
