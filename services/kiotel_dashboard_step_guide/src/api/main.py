import time
from contextlib import asynccontextmanager
from typing import List, Optional
import json

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from configs.settings import get_settings
from configs.logging_config import get_logger
import os

from src import mcp_client
from src.api_key_auth import verify_api_key
from src.generation.rag_chain import RAGChain, ChatMessage

logger = get_logger(__name__)
_rag_chain: Optional[RAGChain] = None


_IS_DEV = os.getenv("APP_ENV", "production").strip().lower() in ("dev", "development", "local")


def _check_api_key(x_api_key: Optional[str]) -> None:
    if verify_api_key(x_api_key) is None:
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _rag_chain
    logger.info("initializing_rag_chain")
    _rag_chain = RAGChain()
    try:
        logger.info("warming_up_rag")
        _rag_chain.query("warmup")
        logger.info("rag_warmup_complete")
    except Exception as e:
        logger.warning("rag_warmup_failed", error=str(e))
    yield
    await mcp_client.close()
    logger.info("shutting_down")


app = FastAPI(
    title="Kiotel RAG API",
    version="1.0.0",
    description="Production RAG pipeline for Kiotel dashboard documentation",
    lifespan=lifespan,
    # Interactive API docs only in dev.
    docs_url="/docs" if _IS_DEV else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _IS_DEV else None,
)

# Server-to-server service: CORS only if explicitly configured.
_cors = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()]
if _cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors,
        allow_methods=["POST"],
        allow_headers=["Content-Type", "X-API-Key"],
    )


class MessageIn(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=8000)


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    chat_history: Optional[List[MessageIn]] = Field(default=None, max_length=20)


class HealthResponse(BaseModel):
    status: str
    index_count: int
    model: str


@app.get("/health", response_model=HealthResponse)
async def health():
    settings = get_settings()
    from src.retrieval.vector_store import VectorStore
    try:
        vs = VectorStore()
        count = await vs.count()
        db_status = "ok"
    except Exception as e:
        logger.error("health_db_error", error=str(e))
        count = -1
        db_status = "degraded"
    return HealthResponse(
        status=db_status,
        index_count=count,
        model=settings.llm_model,
    )


@app.post("/query")
async def query(req: QueryRequest, x_api_key: Optional[str] = Header(default=None)):
    _check_api_key(x_api_key)

    if _rag_chain is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="RAG chain not ready")

    history = None
    if req.chat_history:
        history = [ChatMessage(role=m.role, content=m.content) for m in req.chat_history]

    async def generate():
        async for event in _rag_chain.query(req.question, chat_history=history):
            yield f"data: {event}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("unhandled_exception", error=str(exc), path=request.url.path)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "An internal error occurred."},
    )