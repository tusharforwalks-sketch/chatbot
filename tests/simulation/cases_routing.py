"""Static tool-routing cases — needs a running kiotel_chatbot (LLM classify
step in node_tool_router). Checked via /chat/debug, against
state.metadata["tool_route"]["selected_tools"] (see orchestrator.py:305-310,
populated for every query before any role gate or direct-answer distinction
is applied — safe to assert on regardless of which tool is a "direct-answer"
tool).

These test ROUTING (did the LLM pick a sensible tool for this question), not
authorization (see cases_role_gates.py for that, which is a pure local check
and shouldn't need a live LLM call to verify).
"""

ROUTING_CASES = [
    {
        "name": "licensing_question_routes_to_customer_module",
        "input": "how many devices are currently licensed",
        "role": "admin",
        "expect_any_of": ["kiotel_customer_module"],
    },
    {
        "name": "howto_question_routes_to_dashboard_rag",
        "input": "how do I export a report from the dashboard",
        "role": "agent",
        "expect_any_of": ["kiotel_dashboard_rag"],
    },
    {
        "name": "broken_feature_routes_to_ticket",
        "input": "the scanner is broken and not working, please log this",
        "role": "agent",
        "expect_any_of": ["create_support_ticket"],
    },
    {
        "name": "property_lease_question_routes_to_property_docs",
        "input": "what does the lease say about pet policy for this property",
        "role": "agent",
        "device_id": "device-001",
        "expect_any_of": ["kiotel_property_docs"],
    },
]
