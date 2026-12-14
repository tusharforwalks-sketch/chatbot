import sys
sys.path.insert(0, "/app")

import threading
from collections import OrderedDict
from typing import Optional

from langgraph.checkpoint.memory import MemorySaver

# Per-session exact-match answer cache. Bounded (LRU over sessions, and a cap
# per session) so it can't grow without limit.
_MAX_SESSIONS = 10_000
_MAX_ENTRIES_PER_SESSION = 50

_store: "OrderedDict[str, OrderedDict[str, dict]]" = OrderedDict()
_lock = threading.Lock()
_checkpointer = MemorySaver()


def get_checkpointer() -> MemorySaver:
    return _checkpointer


def get(session_id: str, portal_id: str, query: str) -> Optional[dict]:
    with _lock:
        session = _store.get(f"{portal_id}:{session_id}")
        return session.get(query.strip().lower()) if session else None


def set(session_id: str, portal_id: str, query: str, answer: str, intent: str) -> None:
    key = f"{portal_id}:{session_id}"
    with _lock:
        session = _store.get(key)
        if session is None:
            session = OrderedDict()
            _store[key] = session
        _store.move_to_end(key)
        session[query.strip().lower()] = {"answer": answer, "intent": intent}
        session.move_to_end(query.strip().lower())
        while len(session) > _MAX_ENTRIES_PER_SESSION:
            session.popitem(last=False)
        while len(_store) > _MAX_SESSIONS:
            _store.popitem(last=False)


def summary(session_id: str, portal_id: str) -> str:
    with _lock:
        session = _store.get(f"{portal_id}:{session_id}")
        pairs = list(session.items())[-5:] if session else []
    return "\n".join(f"Q: {q}\nA: {v['answer'][:120]}" for q, v in pairs)


def clear(session_id: str, portal_id: str) -> None:
    with _lock:
        _store.pop(f"{portal_id}:{session_id}", None)