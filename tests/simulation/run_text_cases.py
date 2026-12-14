"""Runs routing cases against a running kiotel_chatbot. Needs
CHATBOT_URL (default matches docker-compose.yml's published port) and
API_TOKEN (must match the running instance's API_TOKEN env var) set.

    python -m tests.simulation.run_text_cases

For the deterministic, no-server checks (guardrails, role gates), run
test_guardrails.py / test_role_gates.py instead — those don't need any of
this and are faster/more reliable signal on their own.
"""
import os
import sys

from tests.simulation.cases_routing import ROUTING_CASES
from tests.simulation.chatbot_client import ChatbotClient

CHATBOT_URL = os.getenv("CHATBOT_URL", "http://localhost:8010")
API_TOKEN = os.getenv("API_TOKEN", "")


def run_routing_cases(client: ChatbotClient) -> list[dict]:
    failures = []
    for case in ROUTING_CASES:
        debug = client.chat_debug(
            case["input"],
            user_role=case["role"],
            device_id=case.get("device_id"),
        )
        selected = debug.get("tool_route", {}).get("selected_tools", [])
        if not any(tool in selected for tool in case["expect_any_of"]):
            failures.append({**case, "actual_selected_tools": selected, "debug": debug})
    return failures


def main() -> int:
    if not API_TOKEN:
        print("API_TOKEN is not set — export it to match the running instance's env var.")
        return 1

    client = ChatbotClient(CHATBOT_URL, API_TOKEN)

    print(f"Target: {CHATBOT_URL}")
    print(client.health())
    print(f"Registered tools: {client.list_tools()}")
    print()

    routing_failures = run_routing_cases(client)
    print(f"routing: {len(ROUTING_CASES) - len(routing_failures)}/{len(ROUTING_CASES)} passed")
    for f in routing_failures:
        print(f"  FAIL {f['name']}: expected one of {f['expect_any_of']}, got {f['actual_selected_tools']}")

    return 1 if routing_failures else 0


if __name__ == "__main__":
    sys.exit(main())
