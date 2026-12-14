import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import orjson
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app import mcp_client
from app.injection_rules import scan as scan_for_injection
from app.api_key_auth import verify_api_key
from app.config import get_settings
from app.llm_client import build_messages, stream_llm_chat
from app.middleware import BodySizeLimitMiddleware, RequestContextMiddleware, RequestIdFilter
from app.repository import get_property_rules_for_device
from app.schemas import ChatRequest

settings = get_settings()

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s level=%(levelname)s logger=%(name)s request_id=%(request_id)s %(message)s",
)
for handler in logging.getLogger().handlers:
    handler.addFilter(RequestIdFilter())
logger = logging.getLogger("doc-chat-service")


def _rate_limit_key(request: Request) -> str:
    """Key by device_id when the request body carries one, so the
    configured per-minute limit is enforced per device/kiosk instead of
    globally across every one of them. This service is only ever called
    from inside the Docker network by kiotel_chatbot (per docker-compose.yml
    — "no published host port... reached only internally"), so
    get_remote_address always sees that one proxying container's IP for
    every real end user, making the "N/minute" limit a single ceiling
    shared by the entire system rather than per-device abuse protection.

    By the time slowapi's rate-limit check runs, FastAPI has already
    resolved the `chat_request: ChatRequest` parameter for this same
    request, which requires having read+cached the body onto
    `request._body` (a stable, long-standing Starlette internal) — so this
    reads that cache rather than re-reading the stream. Falls back to
    get_remote_address if the body isn't available/parseable for any
    reason, which just reverts to the previous (already-existing, not a
    regression) global-ceiling behavior.
    """
    try:
        body = getattr(request, "_body", None)
        if body:
            device_id = json.loads(body).get("device_id")
            if device_id:
                return f"device:{device_id}"
    except Exception:
        pass
    return get_remote_address(request)


limiter = Limiter(key_func=_rate_limit_key, default_limits=[f"{settings.rate_limit_per_minute}/minute"])


def _check_api_key(x_api_key: str | None) -> None:
    if verify_api_key(x_api_key) is None:
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http_client = httpx.AsyncClient()
    yield
    await app.state.http_client.aclose()
    await mcp_client.close()


_IS_DEV = settings.app_env.strip().lower() in ("dev", "development", "local")

app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    docs_url="/docs" if _IS_DEV else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _IS_DEV else None,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

_cors = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
if _cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors,
        allow_methods=["POST"],
        allow_headers=["Content-Type", "X-API-Key"],
    )
app.add_middleware(RequestContextMiddleware)
app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    # Field names and reasons only -- never echo submitted values back.
    errors = [{"loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]
    logger.warning("validation_error path=%s errors=%s", request.url.path, errors)
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(httpx.HTTPError)
async def upstream_error_handler(request: Request, exc: httpx.HTTPError):
    logger.exception("upstream_service_error path=%s", request.url.path)
    return JSONResponse(status_code=503, content={"detail": "Property document service temporarily unavailable"})


def sse_event(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {orjson.dumps(data).decode()}\n\n".encode()


@app.get("/health")
async def health():
    """Reports "degraded" (still 200 — a liveness signal for monitoring, not
    a dependency probe) when the local mcp-backend-service circuit breaker
    is open, i.e. real requests have already been failing fast against it.
    Local, zero-cost state check, not a new network call — only reflects
    failures already observed from real /chat traffic."""
    state = mcp_client.breaker_state()
    return {
        "status": "degraded" if state == "open" else "ok",
        "model": settings.llm_model,
        "mcp_backend_circuit_breaker": state,
    }


@app.post("/chat")
@limiter.limit(f"{settings.rate_limit_per_minute}/minute")
async def chat(
    request: Request,
    chat_request: ChatRequest,
    x_api_key: str | None = Header(default=None),
):
    _check_api_key(x_api_key)

    if chat_request.user_role not in settings.allowed_roles:
        logger.warning(
            "role_denied device_id=%s user_role=%s", chat_request.device_id, chat_request.user_role
        )
        raise HTTPException(status_code=403, detail="user_role not allowed")

    if scan_for_injection(chat_request.query).flagged:
        raise HTTPException(status_code=400, detail="Query rejected by input policy")

    contents = await get_property_rules_for_device(
        settings=settings,
        device_id=chat_request.device_id,
    )

    if not contents:
        raise HTTPException(
            status_code=404,
            detail="No property documents found for this device",
        )

    messages = build_messages(
        query=chat_request.query,
        contents=contents,
        settings=settings,
    )

    content_ids = [c.id for c in contents]

    async def event_stream() -> AsyncGenerator[bytes, None]:
        yield sse_event("start", {"docs": content_ids, "model": settings.llm_model})
        try:
            async for token in stream_llm_chat(app.state.http_client, settings, messages):
                yield sse_event("token", {"content": token})
        except (httpx.HTTPError, RuntimeError) as exc:
            logger.exception("llm_streaming_failed device_id=%s", chat_request.device_id)
            yield sse_event("error", {"detail": "generation failed"})
            return
        yield sse_event("done", {})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
