from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Property document lookups: this service holds no direct DB connection
    # of its own. property_document_contents lives in the shared
    # kiosk-dashboard production database, reached via mcp-backend-service's
    # get_property_documents MCP tool instead (see app/repository.py,
    # app/mcp_client.py) — mcp-backend-service is the only thing with a real
    # connection to it.
    mcp_backend_url: str = "http://localhost:8000/mcp"
    mcp_backend_api_key: str = ""
    mcp_backend_timeout: float = 15.0

    # LLM provider (OpenAI-compatible chat completions API)
    llm_provider: str = "meta"
    llm_base_url: str = "https://inference.do-ai.run/v1"
    llm_api_key: str = ""
    llm_model: str = "llama-4-maverick"
    llm_request_timeout: float = 120.0

    # Retrieval / prompt shaping
    max_chars_per_doc: int = 12000
    max_total_context_chars: int = 40000

    # App
    app_name: str = "doc-chat-service"
    app_env: str = "production"
    # Server-to-server service: no CORS unless explicitly configured.
    cors_allow_origins: str = ""
    log_level: str = "INFO"

    # Comma-separated roles that may query property documents; everything
    # else is rejected with 403 before any DB/LLM work happens. The caller
    # (kiotel_chatbot) derives the role from its own authenticated token.
    required_user_role: str = "agent,admin"

    # Inbound auth (X-API-Key) is configured with API_KEYS -- see
    # app/api_key_auth.py. Required outside APP_ENV=dev.

    @property
    def allowed_roles(self) -> frozenset:
        return frozenset(r.strip() for r in self.required_user_role.split(",") if r.strip())

    # Rate limiting (in-memory, per worker process — run with a single
    # uvicorn worker so limits are actually shared/consistent).
    rate_limit_per_minute: int = 30

    # Reject request bodies larger than this before touching the DB or LLM.
    max_request_body_bytes: int = 20_000


@lru_cache
def get_settings() -> Settings:
    return Settings()
