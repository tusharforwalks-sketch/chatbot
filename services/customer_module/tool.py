import sys
sys.path.insert(0, "/app")

# registers customer_module (QueryWeaver — natural-language -> SQL -> Postgres)
# as a tool — answers live-data questions directly, bypassing LLM synthesis.
# Never cached (see packages/ai_layer/orchestrator.py _NO_CACHE_TOOLS): results
# reflect the current DB state and can change between identical questions.

import os
import logging
import httpx

from packages.ai_layer.tool_registry import register_tool

logger = logging.getLogger(__name__)

CUSTOMER_MODULE_URL = os.getenv("CUSTOMER_MODULE_URL", "http://localhost:8000")
CUSTOMER_MODULE_TIMEOUT = float(os.getenv("CUSTOMER_MODULE_TIMEOUT", "60.0"))
from packages.shared.service_auth import api_key_headers
CUSTOMER_MODULE_MAX_ROWS = int(os.getenv("CUSTOMER_MODULE_MAX_ROWS", "20"))

# Reused across calls (this handler runs off the event loop via
# asyncio.to_thread, and httpx.Client is safe to share across threads once
# constructed) instead of a fresh httpx.Client() per call — every chat turn
# routed to this tool was paying a fresh TCP connection for no reason.
_http_client = httpx.Client(timeout=CUSTOMER_MODULE_TIMEOUT)


def close_http_client() -> None:
    """Call from kiotel_chatbot's own FastAPI shutdown hook for a clean
    teardown — see portals/kiotel_chatbot/main.py's lifespan."""
    _http_client.close()

# Compulsory access gate — only these session user_roles may use this tool.
_ALLOWED_ROLES = {"admin", "customer"}


def _format_rows(rows: list[dict]) -> str:
    if not rows:
        return "No matching records found."

    shown = rows[:CUSTOMER_MODULE_MAX_ROWS]
    lines = ["- " + ", ".join(f"{k}: {v}" for k, v in row.items()) for row in shown]
    text = "\n".join(lines)
    if len(rows) > len(shown):
        text += f"\n... and {len(rows) - len(shown)} more row(s)."
    return text


def _call_customer_module(question: str) -> dict:
    headers = api_key_headers("CUSTOMER_MODULE_API_KEY")
    resp = _http_client.post(
        f"{CUSTOMER_MODULE_URL}/ask",
        json={"question": question, "execute": True},
        headers=headers,
    )
    resp.raise_for_status()
    return resp.json()


@register_tool(
    name="kiotel_customer_module",
    description=(
        '''Kiotel Live Data Query Assistant (customer_module / QueryWeaver)
           Use this tool to answer questions that need REAL, CURRENT data from the Kiotel
           business database — counts, lists, statuses, and records for devices, accounts,
           transactions, licenses, and similar entities. It converts the question into a
           read-only SQL query, runs it, and returns the matching rows.

           Use this tool whenever the user asks for actual data rather than documentation, e.g.:
               'how many devices are currently licensed', 'list active transactions today',
               'show me accounts created this month', 'what is the status of device X'.

           Do NOT use this tool for how-to / feature-explanation questions — use the
           documentation RAG tool for those instead.

           Do NOT use this tool for support tickets — a specific ticket's status ('what's
           the status of ticket TKT-123', 'my ticket') or creating one (bug reports,
           refund requests, complaints) always belongs to the lookup_ticket /
           create_support_ticket tools instead, even though tickets are technically rows
           in this database too.'''
    ),
    keywords=[
        "how many", "list", "show me", "count", "total", "active", "status of",
        "devices", "accounts", "transactions", "licenses", "records", "data", "query",
    ],
    intents=["knowledge_query", "service_query", "general"],
    input_schema={
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The natural-language data question to convert into SQL and run.",
            },
        },
        "required": ["question"],
    },
    portal_ids=["kiotel_chatbot"],
    # Mirrors _ALLOWED_ROLES below at the registry level so it's never even
    # offered as a routing option to a role that can't use it.
    allowed_roles=sorted(_ALLOWED_ROLES),
)
def handle_customer_module(inputs: dict) -> dict:
    user_role = inputs.get("user_role")
    if user_role not in _ALLOWED_ROLES:
        return {"found": False, "error": "Not authorized to use the customer_module tool."}

    question = (inputs.get("question") or "").strip()
    if not question:
        return {"found": False, "error": "No question provided to kiotel_customer_module tool."}

    try:
        data = _call_customer_module(question)
    except httpx.HTTPStatusError as e:
        logger.error("kiotel_customer_module HTTP error %s: %s", e.response.status_code, e)
        return {"found": False, "error": f"customer_module service returned HTTP {e.response.status_code}."}
    except httpx.RequestError as e:
        logger.error("kiotel_customer_module request error: %s", e)
        return {"found": False, "error": "customer_module service unreachable."}

    if data.get("error"):
        # Don't forward the backend's raw error text (it can contain SQL or
        # schema details) -- log it, return a generic reason.
        logger.warning("kiotel_customer_module backend error: %s", data["error"])
        return {"found": False, "error": "The data query could not be answered."}

    rows = data.get("rows")
    if rows is None:
        return {"found": False, "error": "customer_module did not return any rows."}

    return {
        "found": True,
        "answer": _format_rows(rows),
        "rows": rows,
        "sql": data.get("sql"),
    }
