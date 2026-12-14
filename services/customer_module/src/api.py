"""QueryWeaver HTTP API.

Exposes the same guarded NL -> SQL -> Postgres pipeline used by the CLI
(src/main.py: ask()) as a REST endpoint.

Run directly:
    uvicorn src.api:app --host 0.0.0.0 --port 8000

Docs (Swagger UI) once running: http://localhost:8000/docs
"""
import logging
import os

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from src.api_key_auth import verify_api_key
from src.injection_rules import scan as scan_for_injection
from src.main import ask
from src.mcp_client import breaker_state

logger = logging.getLogger("customer_module.api")

_IS_DEV = os.getenv("APP_ENV", "production").strip().lower() in ("dev", "development", "local")

app = FastAPI(
    title="QueryWeaver API",
    description="Natural language -> SQL -> Postgres, with read-only guard rails.",
    version="1.0.0",
    docs_url="/docs" if _IS_DEV else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _IS_DEV else None,
)


def _check_api_key(x_api_key: str | None) -> None:
    if verify_api_key(x_api_key) is None:
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000, examples=["How many devices are currently licensed?"])
    execute: bool = Field(default=True, description="If false, only generate/validate SQL, don't run it.")


class AskResponse(BaseModel):
    question: str
    sql: str | None = None
    generated_sql: str | None = None
    rows: list[dict] | None = None
    error: str | None = None


@app.get("/health")
def health():
    """Reports "degraded" (still 200 — this is a liveness signal for
    monitoring, not a dependency probe) when the local mcp-backend-service
    circuit breaker is open, i.e. real requests have already been failing
    fast against it. This is a local, zero-cost state check, not a new
    network call — it only reflects failures already observed from real
    /ask traffic, so it can't catch a cold/never-yet-called outage, but it
    stops a container that's failing every real request from reporting
    healthy just because the process itself is up."""
    state = breaker_state()
    return {"status": "degraded" if state == "open" else "ok", "mcp_backend_circuit_breaker": state}


@app.post("/ask", response_model=AskResponse)
def ask_endpoint(payload: AskRequest, x_api_key: str | None = Header(default=None)):
    _check_api_key(x_api_key)
    if scan_for_injection(payload.question).flagged:
        raise HTTPException(status_code=400, detail="Question rejected by input policy")
    try:
        result = ask(payload.question, execute=payload.execute)
    except Exception as e:  # noqa: BLE001 - details go to the log, never to the caller
        logger.exception("ask failed")
        raise HTTPException(status_code=500, detail="Internal error") from e
    return result


if _IS_DEV:
    @app.get("/ask", response_model=AskResponse)
    def ask_endpoint_get(question: str, execute: bool = True, x_api_key: str | None = Header(default=None)):
        """Dev-only GET variant for quick manual testing (a GET puts the
        question in URLs and access logs, so it is not served in production)."""
        _check_api_key(x_api_key)
        try:
            result = ask(question[:2000], execute=execute)
        except Exception as e:  # noqa: BLE001
            logger.exception("ask failed")
            raise HTTPException(status_code=500, detail="Internal error") from e
        return result
