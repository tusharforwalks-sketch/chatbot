import sys
sys.path.insert(0, "/app")

# Semantic response cache — no direct DB connection of its own. Calls
# mcp-backend-service's cache_* MCP tools instead of a REST API
# (dashboard-gateway-api, which mcp-backend-service replaced — see
# services/cache/mcp_client.py). Embedding stays local — it's a small ONNX
# model, no network call needed for that part.
#
# Async end to end: the only caller (packages/ai_layer/orchestrator.py) is
# already an async pipeline, and used to bounce these calls through
# asyncio.to_thread(...) purely to avoid blocking on the old synchronous
# httpx.Client() calls — that's gone now, so the MCP calls below are awaited
# directly. _embed() is still CPU-bound local ONNX inference though, so
# get()/set() still dispatch that one call through asyncio.to_thread — this
# process runs a single uvicorn worker/event loop, so calling the model
# in-line here would freeze every other concurrent request (including
# /health) for the duration of each embedding
# call, on nearly every chat turn.

import asyncio
import hashlib
import logging

from fastembed import TextEmbedding

from services.cache.mcp_client import call_tool

logger = logging.getLogger(__name__)


def init_db() -> None:
    """No-op: schema (if any) is owned by mcp-backend-service."""
    pass


SIMILARITY_THRESHOLD = 0.82
NON_CACHEABLE = {"escalation", "unknown", "greeting"}

_model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")

_embed_cache: dict[str, list[float]] = {}
_EMBED_CACHE_MAX = 512


def _hash(query: str) -> str:
    return hashlib.md5(query.strip().lower().encode()).hexdigest()


def _embed(text: str) -> list[float]:
    if text in _embed_cache:
        return _embed_cache[text]
    result = list(list(_model.embed([text]))[0])
    if len(_embed_cache) >= _EMBED_CACHE_MAX:
        _embed_cache.pop(next(iter(_embed_cache)))
    _embed_cache[text] = result
    return result


async def get(query: str, portal_id: str, frontend_version: str, intent: str) -> dict | None:
    if intent in NON_CACHEABLE:
        return None
    try:
        vec = await asyncio.to_thread(_embed, query)
        data = await call_tool(
            "cache_lookup",
            {"portal_id": portal_id, "frontend_version": frontend_version, "embedding": vec},
        )
        if data is None:
            return None
        if float(data.get("score", 0.0)) >= SIMILARITY_THRESHOLD:
            return {"answer": data["answer"], "intent": data["intent"], "score": float(data["score"])}
    except Exception:
        logger.error("l2_store.get failed", exc_info=True)
    return None


async def set(query: str, answer: str, portal_id: str, frontend_version: str, intent: str) -> None:
    if intent in NON_CACHEABLE:
        return
    try:
        vec = await asyncio.to_thread(_embed, query)
        await call_tool(
            "cache_upsert",
            {
                "portal_id": portal_id,
                "frontend_version": frontend_version,
                "query": query.strip(),
                "query_hash": _hash(query),
                "answer": answer,
                "intent": intent,
                "embedding": vec,
            },
        )
    except Exception:
        logger.error("l2_store.set failed", exc_info=True)


async def invalidate_version(portal_id: str, old_version: str) -> int:
    try:
        data = await call_tool("cache_invalidate_version", {"portal_id": portal_id, "old_version": old_version})
        return data.get("deleted", 0)
    except Exception:
        logger.error("l2_store.invalidate_version failed", exc_info=True)
        return 0


async def top_queries(portal_id: str, frontend_version: str, limit: int = 50) -> list[dict]:
    try:
        data = await call_tool(
            "cache_top_queries",
            {"portal_id": portal_id, "frontend_version": frontend_version, "limit": limit},
        )
        return data.get("queries", [])
    except Exception:
        logger.error("l2_store.top_queries failed", exc_info=True)
        return []


async def stats(portal_id: str, frontend_version: str) -> dict:
    try:
        return await call_tool("cache_stats", {"portal_id": portal_id, "frontend_version": frontend_version})
    except Exception:
        logger.error("l2_store.stats failed", exc_info=True)
        return {"error": "cache service unavailable"}
