"""HTTP-layer security of portals/kiotel_chatbot/main.py: auth, role scope,
validation, session ownership, rate limiting, error shape, prod lockdown.

The orchestrator and cache backends are replaced with stubs, so this runs
with no LLM, no MCP and no network.
"""
import json
import sys
import types

import pytest
from fastapi.testclient import TestClient

TOKEN = "test-token-" + "x" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _install_stubs(captured: list):
    orch = types.ModuleType("packages.ai_layer.orchestrator")

    async def run_orchestrator_stream(state):
        captured.append(state)
        yield json.dumps({"type": "metadata", "session_id": state.session_id, "guardrail_blocked": False,
                          "l1_hit": False, "l2_hit": False, "intent": "general"})
        yield json.dumps({"type": "chunk", "text": f"history={len(state.messages)}"})

    async def run_orchestrator(state):
        raise AssertionError("not used")

    async def close_http_client():
        pass

    orch.run_orchestrator_stream = run_orchestrator_stream
    orch.run_orchestrator = run_orchestrator
    orch.close_http_client = close_http_client
    orch._cache_portal_id = lambda portal, role: f"{portal}:{role}"

    l2 = types.ModuleType("services.cache.l2_store")

    async def stats(portal_id, fv):
        return {"portal": portal_id}

    async def invalidate_version(portal_id, v):
        return 1

    l2.stats = stats
    l2.invalidate_version = invalidate_version

    warmer = types.ModuleType("services.cache.warmer")

    async def warm(*a, **k):
        return {"warmed": 0}

    warmer.warm = warm

    mcp = types.ModuleType("services.cache.mcp_client")

    async def close():
        pass

    mcp.close = close
    mcp.breaker_state = lambda: "closed"

    sys.modules.update({
        "packages.ai_layer.orchestrator": orch,
        "services.cache.l2_store": l2,
        "services.cache.warmer": warmer,
        "services.cache.mcp_client": mcp,
    })


def _load_app(monkeypatch, app_env: str, roles: str = "user,agent,admin,customer"):
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.setenv("API_TOKEN_ROLES", roles)
    monkeypatch.setenv("CHAT_RATE_LIMIT_MAX_REQUESTS", "1000")
    for key in ("KIOTEL_RAG_API_KEY", "DOC_CHAT_API_KEY", "CUSTOMER_MODULE_API_KEY", "MCP_BACKEND_API_KEY"):
        monkeypatch.setenv(key, "k" * 32)
    captured: list = []
    _install_stubs(captured)
    for mod in ("portals.kiotel_chatbot.main", "packages.shared.security", "packages.shared.service_auth"):
        sys.modules.pop(mod, None)
    import portals.kiotel_chatbot.main as main
    return TestClient(main.app, raise_server_exceptions=False), captured, main


@pytest.fixture
def api(monkeypatch):
    client, captured, _ = _load_app(monkeypatch, "production")
    return client, captured


def _chat(client, body, headers=AUTH):
    return client.post("/chat", json=body, headers=headers)


def _events(resp):
    return [line[6:] for line in resp.text.split("\n\n") if line.startswith("data: ")]


def test_requires_token(api):
    client, _ = api
    r = _chat(client, {"message": "hi"}, headers={})
    assert r.status_code == 401
    body = r.json()
    assert body["code"] == "unauthorized" and body["request_id"] == r.headers["X-Request-Id"]
    assert _chat(client, {"message": "hi"}, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_chat_streams_and_keeps_history(api):
    client, captured = api
    r = _chat(client, {"message": "hello", "metadata": {"user_role": "agent"}})
    assert r.status_code == 200
    events = _events(r)
    assert events[-1] == "[DONE]"
    sid = json.loads(events[0])["session_id"]
    assert captured[-1].user_role == "agent"

    r2 = _chat(client, {"message": "again", "session_id": sid, "metadata": {"user_role": "agent"}})
    assert "history=2" in r2.text


def test_session_bound_to_identity(api):
    client, _ = api
    r = _chat(client, {"message": "hello", "metadata": {"user_role": "agent", "device_id": "dev-1"}})
    sid = json.loads(_events(r)[0])["session_id"]
    # Same session id, different device or role -> 404, history not exposed.
    for meta in ({"user_role": "agent", "device_id": "dev-2"}, {"user_role": "admin", "device_id": "dev-1"}):
        r2 = _chat(client, {"message": "x", "session_id": sid, "metadata": meta})
        assert r2.status_code == 404 and r2.json()["code"] == "session_not_found"
    assert client.delete(f"/session/{sid}", params={"user_role": "admin", "device_id": "dev-1"}, headers=AUTH).status_code == 404
    assert client.delete(f"/session/{sid}", params={"user_role": "agent", "device_id": "dev-1"}, headers=AUTH).status_code == 200


@pytest.mark.parametrize("body", [
    {"message": "hi", "metadata": {"user_role": "guest"}},
    {"message": "hi", "metadata": {"user_role": "superadmin"}},
    {"message": "hi", "metadata": {"device_id": "bad id with spaces"}},
    {"message": "hi", "session_id": "../../x"},
    {"message": "x" * 4001},
    {"message": ""},
])
def test_rejects_bad_input(api, body):
    client, _ = api
    r = _chat(client, body)
    assert r.status_code == 422
    assert "bad id with spaces" not in r.text  # values never echoed


def test_role_outside_token_scope(monkeypatch):
    client, _, _ = _load_app(monkeypatch, "production", roles="user,agent")
    r = _chat(client, {"message": "hi", "metadata": {"user_role": "admin"}})
    assert r.status_code == 403 and r.json()["code"] == "role_not_allowed"
    assert client.get("/cache/stats", headers=AUTH).status_code == 403


def test_rate_limit(monkeypatch):
    client, _, main = _load_app(monkeypatch, "production")
    main._rate_limiter.max_requests = 2
    codes = [_chat(client, {"message": "hi"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_production_lockdown(api):
    client, _ = api
    for path in ("/", "/docs", "/openapi.json", "/debug/tools"):
        assert client.get(path, headers=AUTH).status_code == 404, path
    assert _chat(client, {"message": "hi"}).headers["X-Content-Type-Options"] == "nosniff"
    assert client.post("/chat/debug", json={"message": "hi"}, headers=AUTH).status_code == 404


def test_health_public_details_private(api):
    client, _ = api
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/health/details").status_code == 401
    assert client.get("/health/details", headers=AUTH).json()["status"] == "ok"


def test_dev_mode_serves_test_page(monkeypatch):
    client, _, _ = _load_app(monkeypatch, "dev")
    assert client.get("/").status_code == 200
    assert client.get("/debug/tools", headers=AUTH).status_code == 200


def test_production_requires_outbound_keys(monkeypatch):
    monkeypatch.delenv("DOC_CHAT_API_KEY", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("API_TOKEN", TOKEN)
    for mod in ("packages.shared.security", "packages.shared.service_auth"):
        sys.modules.pop(mod, None)
    from packages.shared.service_auth import require_outbound_keys
    with pytest.raises(RuntimeError):
        require_outbound_keys()
