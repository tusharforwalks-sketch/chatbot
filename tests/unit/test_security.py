"""packages/shared/security.py: token scopes, identity validation, session
ownership and bounded in-process state."""
import time

import pytest

from packages.shared import security
from packages.shared.security import (
    RequestValidationFailure,
    RoleNotAllowed,
    SessionOwnershipError,
    SessionStore,
    SlidingWindowRateLimiter,
    TokenScope,
    build_identity,
    validate_session_id,
)

STAFF = TokenScope("staff", frozenset({"user", "agent", "admin", "customer"}), "user")
LIMITED = TokenScope("staff", frozenset({"agent"}), "agent")


def test_load_tokens_requires_token(monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    with pytest.raises(RuntimeError):
        security.load_tokens()


def test_load_tokens_rejects_short_token(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "short")
    with pytest.raises(RuntimeError):
        security.load_tokens()


def test_load_tokens_rejects_unknown_role(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "x" * 40)
    monkeypatch.setenv("API_TOKEN_ROLES", "agent,guest")
    with pytest.raises(RuntimeError):
        security.load_tokens()


def test_resolve_token(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "t" * 40)
    monkeypatch.delenv("API_TOKEN_ROLES", raising=False)
    security.load_tokens()
    assert security.resolve_token("t" * 40).name == "staff"
    assert security.resolve_token("t" * 39) is None
    assert security.resolve_token("") is None
    assert security.resolve_token(None) is None


def test_identity_role_must_be_in_scope():
    assert build_identity(STAFF, {"user_role": "admin"}).user_role == "admin"
    with pytest.raises(RoleNotAllowed):
        build_identity(LIMITED, {"user_role": "admin"})


def test_identity_defaults_role():
    assert build_identity(STAFF, None).user_role == "user"


@pytest.mark.parametrize("meta", [
    {"user_role": "guest"},
    {"user_role": "superadmin"},
    {"user_role": 5},
    {"device_id": "a b"},
    {"device_id": "x" * 200},
    {"device_id": ["dev"]},
])
def test_identity_rejects_bad_metadata(meta):
    with pytest.raises(RequestValidationFailure):
        build_identity(STAFF, meta)


def test_identity_rejects_bad_frontend_version():
    with pytest.raises(RequestValidationFailure):
        build_identity(STAFF, {}, "v1; DROP")


def test_session_id_validation():
    assert validate_session_id(None) is None
    assert validate_session_id("0f8fad5b-d9cb-469f-a165-70867728950e")
    with pytest.raises(RequestValidationFailure):
        validate_session_id("../etc")


def test_owner_key_differs_by_role_and_device():
    a = build_identity(STAFF, {"user_role": "agent", "device_id": "d1"}).owner_key()
    b = build_identity(STAFF, {"user_role": "agent", "device_id": "d2"}).owner_key()
    c = build_identity(STAFF, {"user_role": "admin", "device_id": "d1"}).owner_key()
    assert len({a, b, c}) == 3


def test_session_store_ownership():
    store = SessionStore(max_sessions=10, ttl_seconds=60, max_messages=4)
    store.claim("s1", "owner-a")
    store.append("s1", "owner-a", 1, 2)
    assert store.history("s1", "owner-a") == [1, 2]
    with pytest.raises(SessionOwnershipError):
        store.history("s1", "owner-b")
    with pytest.raises(SessionOwnershipError):
        store.claim("s1", "owner-b")
    with pytest.raises(SessionOwnershipError):
        store.delete("s1", "owner-b")
    assert store.delete("s1", "owner-a") is True


def test_session_store_bounds():
    store = SessionStore(max_sessions=3, ttl_seconds=60, max_messages=4)
    for i in range(10):
        store.append(f"s{i}", "o", *range(10))
    assert len(store) == 3
    assert store.history("s9", "o") == [6, 7, 8, 9]


def test_session_store_ttl():
    store = SessionStore(max_sessions=10, ttl_seconds=0.05, max_messages=4)
    store.append("s1", "o", 1)
    time.sleep(0.1)
    assert store.history("s1", "o") == []
    # An expired session can be claimed by anyone.
    store.claim("s1", "other")


def test_rate_limiter():
    rl = SlidingWindowRateLimiter(max_requests=2, window_seconds=60, max_keys=5)
    assert rl.check("a") and rl.check("a")
    assert not rl.check("a")
    assert rl.check("b")
    for i in range(20):
        rl.check(f"k{i}")
    assert len(rl._buckets) <= 5
