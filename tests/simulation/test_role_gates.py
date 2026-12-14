"""Pure-function role-gate checks — no server, no LLM, no network. Run with:
    pytest tests/simulation/test_role_gates.py -v
or directly:
    python -m tests.simulation.test_role_gates
"""
import sys

from services.customer_module.tool import handle_customer_module
from tests.simulation.cases_role_gates import CUSTOMER_MODULE_DENIAL_MESSAGE, CUSTOMER_MODULE_ROLE_CASES


def run() -> list[dict]:
    failures = []
    for case in CUSTOMER_MODULE_ROLE_CASES:
        result = handle_customer_module({"question": "how many devices are licensed", "user_role": case["role"]})
        actually_denied = result.get("error") == CUSTOMER_MODULE_DENIAL_MESSAGE
        if actually_denied != case["expect_denied"]:
            failures.append({**case, "actual_result": result})
    return failures


def test_customer_module_role_gate():
    failures = run()
    assert not failures, f"{len(failures)}/{len(CUSTOMER_MODULE_ROLE_CASES)} role-gate case(s) failed: {failures}"


if __name__ == "__main__":
    failures = run()
    passed = len(CUSTOMER_MODULE_ROLE_CASES) - len(failures)
    print(f"role gates: {passed}/{len(CUSTOMER_MODULE_ROLE_CASES)} passed")
    for f in failures:
        print(f"  FAIL {f['name']}: expected denied={f['expect_denied']}, got {f['actual_result']}")
    sys.exit(1 if failures else 0)
