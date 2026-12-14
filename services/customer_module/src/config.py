"""Environment configuration for QueryWeaver."""
import os
from dataclasses import dataclass

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


@dataclass(frozen=True)
class Settings:
    default_row_limit: int = int(os.getenv("DEFAULT_ROW_LIMIT", "5"))

    # This service holds no direct connection or credentials for the real
    # Kiotel business DB, nor for vanna_ddl/vanna_documentation/vanna_sql.
    # Generated SQL (src/db.py) and Vanna training-data reads/writes
    # (src/hybrid_vectorstore.py) go through mcp-backend-service's MCP
    # tools instead (see src/mcp_client.py) — mcp-backend-service is the
    # only thing with a real connection to that database, re-validating
    # generated SQL with its own copy of SQL Guard before running it.
    mcp_backend_url: str = os.getenv("MCP_BACKEND_URL", "http://localhost:8000/mcp")
    mcp_backend_api_key: str = os.getenv("MCP_BACKEND_API_KEY", "")
    mcp_backend_timeout: float = float(os.getenv("MCP_BACKEND_TIMEOUT", "30.0"))

    llm_provider: str = os.getenv("LLM_PROVIDER", "meta")
    llm_base_url: str = os.getenv("LLM_BASE_URL", "")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "llama-4-maverick")

    # Hybrid (lexical + semantic) retrieval store, backing Vanna's training
    # data: pgvector + Postgres full-text search, combined via reciprocal
    # rank fusion, computed inside mcp-backend-service's vanna_hybrid_search
    # tool (see src/hybrid_vectorstore.py).
    embedding_model: str = os.getenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    retrieval_top_k: int = int(os.getenv("RETRIEVAL_TOP_K", "6"))

    summary_word_threshold: int = int(os.getenv("SUMMARY_WORD_THRESHOLD", "15"))
    summary_max_tokens: int = int(os.getenv("SUMMARY_MAX_TOKENS", "200"))


settings = Settings()
