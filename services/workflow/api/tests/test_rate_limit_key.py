"""Regression test for app/main.py's rate-limit key fix.

Before this fix, slowapi's Limiter was keyed on get_remote_address(request).
This service is only ever called from inside the Docker network by
kiotel_chatbot (see docker-compose.yml: "no published host port... reached
only internally"), so every real end user showed up as the same proxying
container's IP — the configured "N/minute" limit was a single ceiling
shared by the entire system, not per-device abuse protection.

Now keyed on the request body's device_id when present. These tests prove
(1) the key function itself extracts device_id correctly and falls back
safely, and (2) two different device_ids get independent buckets end to
end: exhausting one device's budget must not throttle a different device's
very first request.
"""
import json
import sys
import types

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def main_module(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "2")
    monkeypatch.setenv("REQUIRED_USER_ROLE", "agent")

    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]

    import app.main as mod
    return mod


def _fake_request(body_bytes: bytes | None):
    req = types.SimpleNamespace()
    req._body = body_bytes
    req.headers = {}
    req.client = types.SimpleNamespace(host="10.0.0.5")
    req.scope = {}
    return req


def test_key_extracts_device_id_from_cached_body(main_module):
    req = _fake_request(json.dumps({"query": "hi", "user_role": "agent", "device_id": "kiosk-42"}).encode())
    assert main_module._rate_limit_key(req) == "device:kiosk-42"


def test_key_falls_back_to_remote_address_when_body_missing(main_module, monkeypatch):
    monkeypatch.setattr(main_module, "get_remote_address", lambda r: "1.2.3.4")
    req = _fake_request(None)
    assert main_module._rate_limit_key(req) == "1.2.3.4"


def test_key_falls_back_to_remote_address_on_malformed_json(main_module, monkeypatch):
    monkeypatch.setattr(main_module, "get_remote_address", lambda r: "1.2.3.4")
    req = _fake_request(b"not json")
    assert main_module._rate_limit_key(req) == "1.2.3.4"


def test_key_falls_back_when_device_id_absent(main_module, monkeypatch):
    monkeypatch.setattr(main_module, "get_remote_address", lambda r: "1.2.3.4")
    req = _fake_request(json.dumps({"query": "hi"}).encode())
    assert main_module._rate_limit_key(req) == "1.2.3.4"


@pytest.fixture
def client(main_module, monkeypatch):
    async def _fake_get_property_rules_for_device(settings, device_id):
        class _Rule:
            id = f"doc-{device_id}"
            content = "some property document content"
            title = None

        return [_Rule()]

    async def _fake_stream_llm_chat(http_client, settings, messages):
        yield "hello"

    monkeypatch.setattr(main_module, "get_property_rules_for_device", _fake_get_property_rules_for_device)
    monkeypatch.setattr(main_module, "stream_llm_chat", _fake_stream_llm_chat)

    with TestClient(main_module.app) as test_client:
        yield test_client


def _chat(client, device_id: str):
    return client.post(
        "/chat",
        json={"query": "what is the pet policy", "user_role": "agent", "device_id": device_id},
    )


def test_rate_limit_is_scoped_per_device(client):
    # Exhaust device-a's 2/minute budget.
    assert _chat(client, "device-a").status_code == 200
    assert _chat(client, "device-a").status_code == 200
    assert _chat(client, "device-a").status_code == 429

    # A completely different device must not be affected by device-a's
    # exhausted budget — this is exactly the bug: previously every device
    # shared one bucket keyed on kiotel_chatbot's own container IP.
    assert _chat(client, "device-b").status_code == 200
