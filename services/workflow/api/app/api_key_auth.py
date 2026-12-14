"""Service-to-service API-key check (X-API-Key header).

API_KEYS holds one key per consumer, so each caller (kiotel_chatbot, a
future PMS integration, ...) can be rotated or revoked on its own:

    API_KEYS=chatbot:<key>,pms:<key>      labelled
    API_KEYS=<key>                        single unlabelled key

The legacy single API_KEY variable is still read. Outside APP_ENV=dev the
service refuses to start without at least one key, so it can never run
open by accident. This file is copied verbatim into each backend service
(they build as separate images); keep the copies identical.
"""
import hmac
import logging
import os
from typing import Optional

logger = logging.getLogger("api_key_auth")

_MIN_KEY_LENGTH = 32


def _is_dev() -> bool:
    return os.getenv("APP_ENV", "production").strip().lower() in ("dev", "development", "local")


def _load() -> dict:
    keys: dict[str, str] = {}
    raw = os.getenv("API_KEYS", "")
    for i, item in enumerate(p.strip() for p in raw.split(",") if p.strip()):
        label, sep, key = item.partition(":")
        if not sep:
            label, key = f"consumer{i + 1}", item
        keys[key.strip()] = label.strip() or f"consumer{i + 1}"
    legacy = os.getenv("API_KEY", "").strip()
    if legacy:
        keys.setdefault(legacy, "default")
    keys.pop("", None)

    if not _is_dev():
        if not keys:
            raise RuntimeError("API_KEYS is not set (required when APP_ENV is not dev)")
        short = [label for key, label in keys.items() if len(key) < _MIN_KEY_LENGTH]
        if short:
            raise RuntimeError(f"API keys must be at least {_MIN_KEY_LENGTH} characters: {short}")
    return keys


_KEYS = _load()


def verify_api_key(presented: Optional[str]) -> Optional[str]:
    """Return the consumer label for a valid key, else None. With no keys
    configured (dev only) every caller is accepted as "dev"."""
    if not _KEYS:
        return "dev"
    if not presented:
        return None
    match = None
    for key, label in _KEYS.items():
        if hmac.compare_digest(presented.encode(), key.encode()):
            match = label
    return match
