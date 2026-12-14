"""Static cases for tool-level role gates that are pure local checks — no
server, no LLM, no network. customer_module's gate (services/customer_module/
tool.py's _ALLOWED_ROLES) runs before any HTTP call is made, so it's checked
the same way as guardrails.py: call the handler directly.

doc_chat's role gate (REQUIRED_USER_ROLE) is NOT here — that check happens
server-side inside the doc-chat-service process, not locally, so it can't be
exercised without a running doc_chat + a real device_id with documents. It's
better covered by that service's own test suite (which doesn't exist yet —
see services/workflow's "no automated test coverage" finding) than bolted
onto this repo's simulation.
"""

CUSTOMER_MODULE_ROLE_CASES = [
    {"name": "admin_allowed", "role": "admin", "expect_denied": False},
    {"name": "customer_allowed", "role": "customer", "expect_denied": False},
    {"name": "user_denied", "role": "user", "expect_denied": True},
    {"name": "agent_denied", "role": "agent", "expect_denied": True},
]

CUSTOMER_MODULE_DENIAL_MESSAGE = "Not authorized to use the customer_module tool."
