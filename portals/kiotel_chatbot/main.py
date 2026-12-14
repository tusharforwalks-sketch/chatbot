import sys
sys.path.insert(0, "/app")

import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from packages.shared import security
from packages.shared.security import (
    IS_DEV,
    RequestIdentity,
    RequestValidationFailure,
    RoleNotAllowed,
    SessionOwnershipError,
    SessionStore,
    SlidingWindowRateLimiter,
    TokenScope,
    build_identity,
    validate_session_id,
)
from packages.shared.pii_masker import install_pii_log_filter
from packages.shared.service_auth import require_outbound_keys
from packages.shared.types import ChatMessage, MessageRole, OrchestratorState

# Fail fast on unsafe configuration -- before any heavy import or model load.
security.load_tokens()
require_outbound_keys()

from packages.ai_layer import gateway
from packages.ai_layer.orchestrator import (
    _cache_portal_id,
    close_http_client as _close_orchestrator_http_client,
    run_orchestrator,
    run_orchestrator_stream,
)
from services.cache import mcp_client as l2_mcp_client
from services.cache.l2_store import invalidate_version, stats as l2_stats
from services.cache.warmer import warm

install_pii_log_filter()  # gateway import ran logging.basicConfig()
from services.customer_module.tool import close_http_client as _close_customer_module_tool_http_client
from services.kiotel_dashboard_step_guide.tool import close_http_client as _close_rag_tool_http_client
from services.workflow.tool import close_http_client as _close_doc_chat_tool_http_client

logger = logging.getLogger(__name__)

PORTAL_ID = "kiotel_chatbot"
MAX_MESSAGE_CHARS = 4000

# ---------------------------------------------------------------------------
# In-process state (single replica -- see ARCHITECTURE.md "Scaling limits")
# ---------------------------------------------------------------------------

_sessions = SessionStore(
    max_sessions=int(os.getenv("SESSION_MAX_COUNT", "10000")),
    ttl_seconds=float(os.getenv("SESSION_TTL_SECONDS", "3600")),
    max_messages=30,  # 15 turns; context_manager trims further at LLM time
)
_rate_limiter = SlidingWindowRateLimiter(
    max_requests=int(os.getenv("CHAT_RATE_LIMIT_MAX_REQUESTS", "20")),
    window_seconds=float(os.getenv("CHAT_RATE_LIMIT_WINDOW_SECONDS", "60")),
)

# ---------------------------------------------------------------------------
# Errors: one JSON shape everywhere -> {"detail", "code", "request_id"}
# ---------------------------------------------------------------------------

_request_id: ContextVar[str] = ContextVar("request_id", default="-")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9\-]{8,64}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str, headers: Optional[dict] = None):
        self.status = status
        self.code = code
        self.detail = detail
        self.headers = headers or {}


def _error_response(status: int, code: str, detail, headers: Optional[dict] = None) -> JSONResponse:
    rid = _request_id.get()
    return JSONResponse(
        status_code=status,
        content={"detail": detail, "code": code, "request_id": rid},
        headers={**(headers or {}), "X-Request-Id": rid},
    )


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

_bearer = HTTPBearer(auto_error=False)


def require_token(credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer)) -> TokenScope:
    scope = security.resolve_token(credentials.credentials if credentials else None)
    if scope is None:
        raise ApiError(401, "unauthorized", "Invalid or missing token", {"WWW-Authenticate": "Bearer"})
    return scope


def _identity(scope: TokenScope, metadata: Optional[dict], frontend_version: Optional[str] = None) -> RequestIdentity:
    try:
        return build_identity(scope, metadata, frontend_version)
    except RequestValidationFailure as e:
        raise ApiError(422, "validation_error", [{"field": e.field, "reason": e.reason}])
    except RoleNotAllowed:
        raise ApiError(403, "role_not_allowed", "This token may not use the requested role.")


def _session_id(raw: Optional[str]) -> Optional[str]:
    try:
        return validate_session_id(raw)
    except RequestValidationFailure as e:
        raise ApiError(422, "validation_error", [{"field": e.field, "reason": e.reason}])


def _client_ip(request: Request) -> str:
    # request.client is the real peer, or the X-Forwarded-For client when
    # uvicorn runs with --proxy-headers and the proxy is in FORWARDED_ALLOW_IPS
    # (see Dockerfile). Never parse X-Forwarded-For here: any caller can set it.
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # uvicorn attaches its handlers before startup, so install here too.
    install_pii_log_filter()
    yield
    await l2_mcp_client.close()
    await _close_orchestrator_http_client()
    _close_rag_tool_http_client()
    _close_customer_module_tool_http_client()
    _close_doc_chat_tool_http_client()


app = FastAPI(
    title="Kiotel Chatbot",
    version="2.0.0",
    lifespan=lifespan,
    # API docs and the schema are dev-only.
    docs_url="/docs" if IS_DEV else None,
    redoc_url=None,
    openapi_url="/openapi.json" if IS_DEV else None,
)

_DEFAULT_CORS = "https://kdashboard.porygonlabs.dev,https://kioteldashboard.kiotel.co"
_cors_origins = [
    o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", _DEFAULT_CORS).split(",") if o.strip()
]
if IS_DEV:
    _cors_origins.append("http://localhost:3000")
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        # Bearer tokens, no cookies: credentials mode is not needed.
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-Id"],
        expose_headers=["X-Request-Id"],
    )


@app.middleware("http")
async def request_context(request: Request, call_next):
    incoming = request.headers.get("x-request-id", "")
    rid = incoming if _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex
    token = _request_id.set(rid)
    try:
        response = await call_next(request)
    finally:
        _request_id.reset(token)
    response.headers["X-Request-Id"] = rid
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(ApiError)
async def _api_error_handler(request: Request, exc: ApiError):
    return _error_response(exc.status, exc.code, exc.detail, exc.headers)


@app.exception_handler(RequestValidationError)
async def _validation_handler(request: Request, exc: RequestValidationError):
    # Field locations and reasons only -- never echo submitted values back.
    fields = [
        {"field": ".".join(str(p) for p in e.get("loc", ()) if p != "body"), "reason": e.get("msg", "invalid")}
        for e in exc.errors()
    ]
    return _error_response(422, "validation_error", fields)


@app.exception_handler(StarletteHTTPException)
async def _http_error_handler(request: Request, exc: StarletteHTTPException):
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
    return _error_response(exc.status_code, code, exc.detail if isinstance(exc.detail, str) else "Error")


@app.exception_handler(Exception)
async def _unhandled_handler(request: Request, exc: Exception):
    logger.exception("unhandled error path=%s request_id=%s", request.url.path, _request_id.get())
    return _error_response(500, "internal_error", "An internal error occurred.")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_CHARS)
    session_id: Optional[str] = Field(default=None, max_length=128)
    frontend_version: Optional[str] = Field(default="v1", max_length=32)
    # {"user_role": "agent", "device_id": "kiosk-123"} -- user_role must be
    # within the token's allowed roles; device_id scopes property documents.
    metadata: Optional[dict] = None


class WarmRequest(BaseModel):
    old_version: str = Field(..., pattern=r"^[A-Za-z0-9._\-]{1,32}$")
    new_version: str = Field(..., pattern=r"^[A-Za-z0-9._\-]{1,32}$")
    top_k: int = Field(default=50, ge=1, le=500)


_VERSION_RE = re.compile(r"^[A-Za-z0-9._\-]{1,32}$")


def _require_admin(identity: RequestIdentity) -> None:
    if identity.user_role != "admin":
        raise ApiError(403, "forbidden", "Admin role required.")


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------

def _sse(payload: dict | str) -> str:
    return f"data: {payload if isinstance(payload, str) else json.dumps(payload)}\n\n"


@app.post("/chat")
async def chat(req: ChatRequest, request: Request, scope: TokenScope = Depends(require_token)):
    message = req.message.strip()
    if not message:
        raise ApiError(400, "empty_message", "Message cannot be empty.")

    if not _rate_limiter.check(_client_ip(request)):
        raise ApiError(429, "rate_limited", "Too many requests.", {"Retry-After": "60"})

    identity = _identity(scope, req.metadata, req.frontend_version)
    owner = identity.owner_key()
    session_id = _session_id(req.session_id) or str(uuid.uuid4())
    try:
        _sessions.claim(session_id, owner)
        history = _sessions.history(session_id, owner)
    except SessionOwnershipError:
        # 404, not 403: don't confirm that someone else's session id exists.
        raise ApiError(404, "session_not_found", "Session not found.")

    state = OrchestratorState(
        messages=history,
        current_input=message,
        portal_id=PORTAL_ID,
        session_id=session_id,
        user_role=identity.user_role,
        device_id=identity.device_id,
        frontend_version=identity.frontend_version,
    )

    async def generate():
        guardrail_blocked = False
        parts: list[str] = []
        try:
            async for event in run_orchestrator_stream(state):
                yield _sse(event)
                parsed = json.loads(event)
                if parsed.get("type") == "metadata":
                    guardrail_blocked = bool(parsed.get("guardrail_blocked"))
                elif parsed.get("type") == "chunk":
                    parts.append(parsed.get("text", ""))
        except Exception:
            logger.exception("chat stream failed request_id=%s", _request_id.get())
            yield _sse({"type": "error", "code": "internal_error", "message": "The assistant is temporarily unavailable."})
            yield _sse("[DONE]")
            return
        yield _sse("[DONE]")

        if parts and not guardrail_blocked:
            try:
                _sessions.append(
                    session_id, owner,
                    ChatMessage(role=MessageRole.USER, content=message, portal_id=PORTAL_ID, session_id=session_id),
                    ChatMessage(role=MessageRole.ASSISTANT, content="".join(parts), portal_id=PORTAL_ID, session_id=session_id),
                )
            except SessionOwnershipError:
                logger.warning("session %s changed owner mid-turn; turn not saved", session_id)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )


@app.delete("/session/{session_id}")
async def clear_session(
    session_id: str,
    user_role: Optional[str] = None,
    device_id: Optional[str] = None,
    scope: TokenScope = Depends(require_token),
):
    """The same user_role/device_id used to create the session must be sent
    (query parameters), since a session belongs to that identity."""
    identity = _identity(scope, {"user_role": user_role, "device_id": device_id})
    sid = _session_id(session_id)
    try:
        _sessions.delete(sid, identity.owner_key())
    except SessionOwnershipError:
        raise ApiError(404, "session_not_found", "Session not found.")
    return {"status": "cleared", "session_id": sid}


# ---------------------------------------------------------------------------
# Cache administration (admin role only)
# ---------------------------------------------------------------------------

def _cache_partitions(scope: TokenScope) -> list[str]:
    # The answer cache is partitioned per role (see orchestrator._cache_portal_id).
    return [_cache_portal_id(PORTAL_ID, role) for role in sorted(scope.roles)]


@app.get("/cache/stats")
async def get_cache_stats(frontend_version: str = "v1", scope: TokenScope = Depends(require_token)):
    _require_admin(_identity(scope, {"user_role": "admin"}))
    if not _VERSION_RE.match(frontend_version):
        raise ApiError(422, "validation_error", [{"field": "frontend_version", "reason": "invalid format"}])
    return {p: await l2_stats(p, frontend_version) for p in _cache_partitions(scope)}


@app.post("/cache/warm")
async def warm_cache(req: WarmRequest, scope: TokenScope = Depends(require_token)):
    _require_admin(_identity(scope, {"user_role": "admin"}))
    return {p: await warm(p, req.old_version, req.new_version, req.top_k) for p in _cache_partitions(scope)}


@app.delete("/cache/version/{version}")
async def drop_version(version: str, scope: TokenScope = Depends(require_token)):
    _require_admin(_identity(scope, {"user_role": "admin"}))
    if not _VERSION_RE.match(version):
        raise ApiError(422, "validation_error", [{"field": "version", "reason": "invalid format"}])
    deleted = 0
    for p in _cache_partitions(scope):
        deleted += await invalidate_version(p, version)
    return {"deleted": deleted, "version": version}


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    """Public liveness probe only -- no internals."""
    return {"status": "ok"}


@app.get("/health/details")
async def health_details(scope: TokenScope = Depends(require_token)):
    """Reports "degraded" when a local circuit breaker is open (real requests
    are already failing fast against that dependency). Local state only, no
    new network calls."""
    llm_breakers = gateway.breaker_states()
    cache_mcp_state = l2_mcp_client.breaker_state()
    degraded = cache_mcp_state == "open" or any(s == "open" for s in llm_breakers.values())
    return {
        "status": "degraded" if degraded else "ok",
        "portal": PORTAL_ID,
        "llm_circuit_breakers": llm_breakers,
        "cache_mcp_backend_circuit_breaker": cache_mcp_state,
        "active_sessions": len(_sessions),
    }


# ---------------------------------------------------------------------------
# Dev-only: test page and debug routes (never served in production)
# ---------------------------------------------------------------------------

if IS_DEV:
    _static_path = os.path.join(os.path.dirname(__file__), "static")
    app.mount("/static", StaticFiles(directory=_static_path), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def root():
        with open(os.path.join(_static_path, "index.html"), encoding="utf-8") as f:
            return HTMLResponse(content=f.read())

    @app.get("/debug/tools")
    async def debug_tools(scope: TokenScope = Depends(require_token)):
        from packages.ai_layer.tool_registry import registry
        return {"tools": [t.name for t in registry.all_tools(PORTAL_ID)]}

    @app.post("/chat/debug")
    async def chat_debug(req: ChatRequest, scope: TokenScope = Depends(require_token)):
        identity = _identity(scope, req.metadata, req.frontend_version)
        state = OrchestratorState(
            messages=[],
            current_input=req.message.strip(),
            portal_id=PORTAL_ID,
            session_id=_session_id(req.session_id) or str(uuid.uuid4()),
            user_role=identity.user_role,
            device_id=identity.device_id,
            frontend_version=identity.frontend_version,
        )
        result = await run_orchestrator(state)
        return {
            "response": result.final_response.content if result.final_response else None,
            "errors": result.metadata.get("errors", []),
            "tool_route": result.metadata.get("tool_route", {}),
            "tool_results": result.metadata.get("tool_results", {}),
        }
