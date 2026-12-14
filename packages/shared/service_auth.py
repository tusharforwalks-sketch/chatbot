"""Outbound service-to-service credentials.

Every internal backend (kiotel_rag, doc_chat, customer_module) requires an
X-API-Key. Each has its own
key so one can be rotated or revoked without touching the others
(src/required_list.md, item 3).
"""
import os

from packages.shared.security import IS_DEV

# env var holding the key -> human label (for error messages only)
OUTBOUND_KEYS = {
    "KIOTEL_RAG_API_KEY": "kiotel_rag",
    "DOC_CHAT_API_KEY": "doc_chat",
    "CUSTOMER_MODULE_API_KEY": "customer_module",
    "MCP_BACKEND_API_KEY": "mcp-backend-service",
}


def api_key_headers(env_name: str) -> dict:
    key = os.getenv(env_name, "")
    return {"X-API-Key": key} if key else {}


def require_outbound_keys() -> None:
    """Outside dev, refuse to start without a key for every backend -- a
    missing key would otherwise silently send unauthenticated requests."""
    if IS_DEV:
        return
    missing = [name for name in OUTBOUND_KEYS if not os.getenv(name)]
    if missing:
        raise RuntimeError(
            "Missing outbound service keys (required when APP_ENV is not dev): " + ", ".join(missing)
        )
