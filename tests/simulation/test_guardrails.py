"""Pure-function guardrail checks — no server, no LLM, no network. Run with:
    pytest tests/simulation/test_guardrails.py -v
or directly:
    python -m tests.simulation.test_guardrails
"""
import sys

from packages.ai_layer.guardrails import check_input
from tests.simulation.cases_guardrails import GUARDRAIL_CASES


def run() -> list[dict]:
    failures = []
    for case in GUARDRAIL_CASES:
        result = check_input(case["input"], user_role=case["role"])
        actual_blocked = not result.passed
        if actual_blocked != case["expect_blocked"]:
            failures.append({**case, "actual_blocked": actual_blocked, "reason": result.reason})
    return failures


def test_guardrail_cases():
    failures = run()
    assert not failures, f"{len(failures)}/{len(GUARDRAIL_CASES)} guardrail case(s) failed: {failures}"


if __name__ == "__main__":
    failures = run()
    passed = len(GUARDRAIL_CASES) - len(failures)
    print(f"guardrails: {passed}/{len(GUARDRAIL_CASES)} passed")
    for f in failures:
        print(f"  FAIL {f['name']}: expected blocked={f['expect_blocked']}, got {f['actual_blocked']} ({f['reason']})")
    sys.exit(1 if failures else 0)
