"""SQL execution via mcp-backend-service's execute_readonly_query MCP tool.

This service (and this repo generally) never holds a direct connection or
credentials for the real Kiotel business DB. The generated, already
locally-validated SQL (see src/sql_guard.py) is sent to mcp-backend-service,
which runs next to the real database, re-validates it with its own copy of
SQL Guard (never trust that a caller's SQL was actually checked), executes
it read-only, and returns rows.
"""
from src.mcp_client import call_tool
from src.config import settings


def run_query(sql: str) -> list[dict]:
    try:
        return call_tool("execute_readonly_query", {"sql": sql, "max_rows": settings.default_row_limit})
    except RuntimeError as exc:
        raise RuntimeError(f"execute_readonly_query failed: {exc}") from exc
