import sys
sys.path.insert(0, "/app")

# Legacy helper. Routing itself lives in orchestrator.node_tool_router
# (gateway.call_llm_for_classify_and_route). The old `route()` function here
# called the async `safe_invoke` synchronously and could never have worked,
# so it was removed; execute_tools is kept for scripts/tests and now applies
# the same role check as every other tool call site.

import logging

from packages.ai_layer.tool_registry import registry

logger = logging.getLogger(__name__)


def execute_tools(selected_tools: list[str], inputs: dict, user_role: str, portal_id: str = "kiotel_chatbot") -> dict:
    results = {}
    for tool_name in selected_tools:
        if not registry.allowed(tool_name, user_role, portal_id):
            results[tool_name] = {"found": False, "error": "Tool unavailable."}
            continue
        tool = registry.get(tool_name)
        try:
            results[tool_name] = tool.handler(inputs.get(tool_name, {}))
        except Exception:
            logger.exception("tool %s failed", tool_name)
            results[tool_name] = {"found": False, "error": "Tool failed."}
    return results
