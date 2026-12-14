"""app/api_key_auth.py: per-consumer keys, fail-closed outside dev."""
import importlib

import pytest


def _reload(monkeypatch, **env):
    for k in ("API_KEYS", "API_KEY", "APP_ENV"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import app.api_key_auth as mod
    return importlib.reload(mod)


def test_production_requires_keys(monkeypatch):
    with pytest.raises(RuntimeError):
        _reload(monkeypatch, APP_ENV="production")


def test_production_rejects_short_keys(monkeypatch):
    with pytest.raises(RuntimeError):
        _reload(monkeypatch, APP_ENV="production", API_KEYS="chatbot:short")


def test_labelled_keys(monkeypatch):
    a, b = "a" * 32, "b" * 32
    mod = _reload(monkeypatch, APP_ENV="production", API_KEYS=f"chatbot:{a},pms:{b}")
    assert mod.verify_api_key(a) == "chatbot"
    assert mod.verify_api_key(b) == "pms"
    assert mod.verify_api_key("c" * 32) is None
    assert mod.verify_api_key(None) is None


def test_dev_without_keys_is_open(monkeypatch):
    mod = _reload(monkeypatch, APP_ENV="dev")
    assert mod.verify_api_key(None) == "dev"
    _reload(monkeypatch, APP_ENV="dev")  # leave module in dev state for other tests
