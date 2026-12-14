"""Request-level security primitives for the kiotel_chatbot app.

Everything here is in-process and dependency-free on purpose (no Redis, no
DB): this repo runs as a single kiotel_chatbot replica. If it is ever scaled
to several replicas, SessionStore and SlidingWindowRateLimiter are the two
classes to move to a shared store (see ARCHITECTURE.md, "Scaling limits").

Trust model
-----------
A caller proves *who it is* with the bearer API_TOKEN, held by the Kiotel
dashboard backend (server-to-server). The token -- not the request body --
decides which roles may be used (API_TOKEN_ROLES). `metadata.user_role` is
only a selection inside that scope, and anything outside it is rejected.
The dashboard backend is trusted to authenticate its own users before it
chooses agent/admin; the token must therefore never be shipped to a browser.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

APP_ENV = os.getenv("APP_ENV", "production").strip().lower()
IS_DEV = APP_ENV in ("dev", "development", "local")

KNOWN_ROLES = frozenset({"user", "agent", "admin", "customer"})

ROLE_PATTERN = re.compile(r"^[a-z_]{1,32}$")
DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9\-_]{8,128}$")
FRONTEND_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9._\-]{1,32}$")


def _parse_roles(raw: str) -> frozenset[str]:
    roles = {r.strip().lower() for r in (raw or "").split(",") if r.strip()}
    unknown = roles - KNOWN_ROLES
    if unknown:
        raise RuntimeError(f"Unknown role(s) in token role config: {sorted(unknown)}")
    return frozenset(roles)


# ---------------------------------------------------------------------------
# Token -> scope
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TokenScope:
    name: str                    # label only ("staff") -- never the token itself
    roles: frozenset[str]
    default_role: str

    def fingerprint(self) -> str:
        return self.name


@dataclass
class _TokenEntry:
    token: str
    scope: TokenScope


_TOKENS: list[_TokenEntry] = []


def load_tokens() -> None:
    """Read the token from the environment. Fails fast (RuntimeError) when
    the configuration is unsafe, so a misconfigured container never starts."""
    _TOKENS.clear()

    staff_token = os.getenv("API_TOKEN", "")
    staff_roles = _parse_roles(os.getenv("API_TOKEN_ROLES", "user,agent,admin,customer"))

    if not staff_token:
        raise RuntimeError("API_TOKEN is not set")
    min_len = 16 if IS_DEV else 32
    if len(staff_token) < min_len:
        raise RuntimeError(f"API_TOKEN must be at least {min_len} characters")
    if not staff_roles:
        raise RuntimeError("API_TOKEN_ROLES must list at least one role")

    _TOKENS.append(_TokenEntry(
        staff_token,
        TokenScope("staff", staff_roles, "user" if "user" in staff_roles else sorted(staff_roles)[0]),
    ))


def resolve_token(presented: Optional[str]) -> Optional[TokenScope]:
    """Constant-time match of a presented token against every configured
    token (every comparison runs, so timing does not reveal which matched)."""
    if not presented:
        return None
    match: Optional[TokenScope] = None
    for entry in _TOKENS:
        if secrets.compare_digest(presented.encode(), entry.token.encode()):
            match = entry.scope
    return match


class RequestValidationFailure(ValueError):
    """A field failed validation. `field` is safe to return to the client;
    the submitted value is never echoed back."""

    def __init__(self, field_name: str, reason: str):
        super().__init__(f"{field_name}: {reason}")
        self.field = field_name
        self.reason = reason


class RoleNotAllowed(PermissionError):
    pass


@dataclass(frozen=True)
class RequestIdentity:
    scope: TokenScope
    user_role: str
    device_id: str
    frontend_version: str = "v1"

    def owner_key(self) -> str:
        """Who owns a session: token scope + role + device. A session opened
        for device A can't be read for device B, nor by a different role."""
        raw = f"{self.scope.fingerprint()}|{self.user_role}|{self.device_id}"
        return hashlib.sha256(raw.encode()).hexdigest()


def _as_str(value, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise RequestValidationFailure(field_name, "must be a string")
    return value.strip()


def build_identity(scope: TokenScope, metadata: Optional[dict], frontend_version: Optional[str] = None) -> RequestIdentity:
    meta = metadata or {}
    if not isinstance(meta, dict):
        raise RequestValidationFailure("metadata", "must be an object")

    role = _as_str(meta.get("user_role"), "metadata.user_role").lower() or scope.default_role
    if not ROLE_PATTERN.match(role) or role not in KNOWN_ROLES:
        raise RequestValidationFailure("metadata.user_role", "unknown role")
    if role not in scope.roles:
        raise RoleNotAllowed(f"role '{role}' is not allowed for this token")

    device_id = _as_str(meta.get("device_id"), "metadata.device_id")
    if device_id and not DEVICE_ID_PATTERN.match(device_id):
        raise RequestValidationFailure("metadata.device_id", "invalid format")

    fv = _as_str(frontend_version, "frontend_version") or "v1"
    if not FRONTEND_VERSION_PATTERN.match(fv):
        raise RequestValidationFailure("frontend_version", "invalid format")

    return RequestIdentity(scope=scope, user_role=role, device_id=device_id, frontend_version=fv)


def validate_session_id(session_id: Optional[str]) -> Optional[str]:
    if session_id is None or session_id == "":
        return None
    if not isinstance(session_id, str) or not SESSION_ID_PATTERN.match(session_id):
        raise RequestValidationFailure("session_id", "invalid format")
    return session_id


# ---------------------------------------------------------------------------
# Session store: bounded, TTL'd, owner-bound
# ---------------------------------------------------------------------------

class SessionOwnershipError(PermissionError):
    pass


@dataclass
class _Session:
    owner: str
    messages: list = field(default_factory=list)
    touched: float = field(default_factory=time.monotonic)


class SessionStore:
    """Replaces the old unbounded module-level `_sessions` dict.

    - LRU-bounded (SESSION_MAX_COUNT) and idle-expired (SESSION_TTL_SECONDS),
      so a flood of new session ids can't exhaust memory.
    - Each session is bound to the identity that created it; any other
      identity gets SessionOwnershipError (surfaced as 404, so session ids
      can't be probed).
    """

    def __init__(self, max_sessions: int, ttl_seconds: float, max_messages: int):
        self.max_sessions = max_sessions
        self.ttl = ttl_seconds
        self.max_messages = max_messages
        self._data: "OrderedDict[str, _Session]" = OrderedDict()
        self._lock = threading.Lock()

    def _expired(self, s: _Session, now: float) -> bool:
        return now - s.touched > self.ttl

    def _evict(self, now: float) -> None:
        # Oldest first; stop at the first live one (OrderedDict is touch-ordered).
        while self._data:
            key, s = next(iter(self._data.items()))
            if self._expired(s, now) or len(self._data) > self.max_sessions:
                self._data.pop(key)
            else:
                break

    def history(self, session_id: str, owner: str) -> list:
        now = time.monotonic()
        with self._lock:
            s = self._data.get(session_id)
            if s is None or self._expired(s, now):
                self._data.pop(session_id, None)
                return []
            if not secrets.compare_digest(s.owner, owner):
                raise SessionOwnershipError(session_id)
            s.touched = now
            self._data.move_to_end(session_id)
            return list(s.messages)

    def claim(self, session_id: str, owner: str) -> None:
        """Create the session for `owner` if it doesn't exist yet; raises if
        it exists and belongs to someone else."""
        now = time.monotonic()
        with self._lock:
            s = self._data.get(session_id)
            if s is not None and not self._expired(s, now):
                if not secrets.compare_digest(s.owner, owner):
                    raise SessionOwnershipError(session_id)
                s.touched = now
                self._data.move_to_end(session_id)
                return
            self._data[session_id] = _Session(owner=owner, touched=now)
            self._data.move_to_end(session_id)
            self._evict(now)

    def append(self, session_id: str, owner: str, *messages) -> None:
        now = time.monotonic()
        with self._lock:
            s = self._data.get(session_id)
            if s is None or self._expired(s, now):
                s = _Session(owner=owner, touched=now)
                self._data[session_id] = s
            elif not secrets.compare_digest(s.owner, owner):
                raise SessionOwnershipError(session_id)
            s.messages.extend(messages)
            s.messages = s.messages[-self.max_messages:]
            s.touched = now
            self._data.move_to_end(session_id)
            self._evict(now)

    def delete(self, session_id: str, owner: str) -> bool:
        with self._lock:
            s = self._data.get(session_id)
            if s is None:
                return False
            if not secrets.compare_digest(s.owner, owner):
                raise SessionOwnershipError(session_id)
            self._data.pop(session_id, None)
            return True

    def __len__(self) -> int:
        return len(self._data)


# ---------------------------------------------------------------------------
# Rate limiter: sliding window, bounded key space
# ---------------------------------------------------------------------------

class SlidingWindowRateLimiter:
    """Same semantics as the old `_check_rate_limit`, but the per-key bucket
    dict can no longer grow without bound (idle keys are pruned)."""

    def __init__(self, max_requests: int, window_seconds: float, max_keys: int = 50_000):
        self.max_requests = max_requests
        self.window = window_seconds
        self.max_keys = max_keys
        self._buckets: "OrderedDict[str, deque]" = OrderedDict()
        self._lock = threading.Lock()

    def check(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket
            self._buckets.move_to_end(key)
            while bucket and now - bucket[0] > self.window:
                bucket.popleft()
            allowed = len(bucket) < self.max_requests
            if allowed:
                bucket.append(now)
            # Prune idle keys from the cold end.
            while len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)
            return allowed
