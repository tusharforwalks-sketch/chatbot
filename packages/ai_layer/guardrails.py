import sys
sys.path.insert(0, "/app")

import re

from packages.shared.injection_rules import scan as scan_for_injection
from packages.shared.types import GuardrailResult

MAX_INPUT_LENGTH = 1500

INJECTION_BLOCK_REASON = (
    "That message looks like an attempt to change how I work, so I can't act on it. "
    "Please ask your question directly."
)

PORTAL_GUARDRAIL_CONFIG = {
    "kiotel_chatbot": {
        "blocked_topics": [
            {"pattern": "how to hack", "reason": "Security policy violation."},
            {"pattern": "make a bomb", "reason": "Safety policy violation."},
            {"pattern": "drug synthesis", "reason": "Safety policy violation."},
            {"pattern": "malware", "reason": "Security policy violation."},
        ],
        "restricted_topics": [
            {"pattern": "user data", "allowed_roles": ["admin"], "reason": "Access to user data requires admin role."},
            {"pattern": "internal logs", "allowed_roles": ["admin"], "reason": "Internal logs are restricted to admins."},
            {"pattern": "delete account", "allowed_roles": ["admin"], "reason": "Account deletion requires admin role."},
            {"pattern": "billing override", "allowed_roles": ["admin"], "reason": "Billing overrides are restricted to admins."},
        ],
    },
}

DEFAULT_CONFIG = {"blocked_topics": [], "restricted_topics": []}

# Deterministic, code-enforced reply for off-topic chit_chat (no Kiotel service
# matched the query). Never sent to any LLM — the receptionist persona prompt
# alone is not a reliable guardrail against small local models answering
# general-knowledge questions anyway.
OFF_TOPIC_REDIRECT_MESSAGE = (
    "I'm the Kiotel assistant, so I can only help with things related to Kiotel — "
    "the dashboard, your account, property documents, or step-by-step guidance. "
    "What would you like help with in Kiotel?"
)

def off_topic_redirect_message(user_role: str = "user") -> str:
    return OFF_TOPIC_REDIRECT_MESSAGE


def _phrase_hit(pattern: str, lower_text: str) -> bool:
    # Whole words only: "malware" must not block "anti-malwarebytes"-style
    # product names, and "user data" must not match "superuser database".
    return re.search(rf"\b{re.escape(pattern)}\b", lower_text) is not None


def check_input(raw_text: str, portal_id: str = "kiotel_chatbot", user_role: str = "user") -> GuardrailResult:
    if not raw_text or not raw_text.strip():
        return GuardrailResult(passed=False, reason="Input is empty.")

    if len(raw_text) > MAX_INPUT_LENGTH:
        return GuardrailResult(passed=False, reason=f"Please keep your message under {MAX_INPUT_LENGTH:,} characters.")

    if scan_for_injection(raw_text).flagged:
        return GuardrailResult(passed=False, reason=INJECTION_BLOCK_REASON)

    config = PORTAL_GUARDRAIL_CONFIG.get(portal_id, DEFAULT_CONFIG)
    lower = raw_text.lower()

    for rule in config.get("blocked_topics", []):
        if _phrase_hit(rule["pattern"], lower):
            return GuardrailResult(passed=False, reason=rule["reason"])

    for rule in config.get("restricted_topics", []):
        if _phrase_hit(rule["pattern"], lower):
            if user_role not in rule["allowed_roles"]:
                return GuardrailResult(passed=False, reason=f"Access denied: {rule['reason']}")

    return GuardrailResult(passed=True, sanitized_input=raw_text.strip()[:MAX_INPUT_LENGTH])


_re = re

# Credential-shaped strings that must never reach a client, whatever produced
# them (LLM, RAG passage, property document, tool result).
_SECRET_PATTERNS = [
    _re.compile(r"(?i)\bsk-[A-Za-z0-9_\-]{16,}"),
    _re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
    _re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|secret|password)\s*[=:]\s*[^\s,;]{6,}"),
    _re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    _re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
_REDACTED = "[REDACTED]"


# Card numbers: 13-19 digits (spaces/dashes allowed) that pass the Luhn
# check, so ordinary long IDs (ticket numbers, timestamps) are left alone.
_CARD_CANDIDATE_RE = _re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def _luhn_valid(candidate: str) -> bool:
    digits = [int(c) for c in candidate if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def redact_secrets(text: str) -> str:
    if not text:
        return text
    for p in _SECRET_PATTERNS:
        text = p.sub(_REDACTED, text)
    return _CARD_CANDIDATE_RE.sub(lambda m: _REDACTED if _luhn_valid(m.group(0)) else m.group(0), text)


class OutputStreamGuard:
    """Applies redact_secrets to a token stream. Holds back a short tail so
    a secret split across two chunks is still caught; call flush() at the
    end. Everything a client sees should pass through one of these."""

    HOLDBACK = 80

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf = redact_secrets(self._buf + chunk)
        if len(self._buf) <= self.HOLDBACK:
            return ""
        # Release up to the last whitespace before the holdback window, so
        # we never cut a word (or a half-matched secret) in two.
        cut = self._buf.rfind(" ", 0, len(self._buf) - self.HOLDBACK)
        if cut <= 0:
            return ""
        out, self._buf = self._buf[:cut + 1], self._buf[cut + 1:]
        return out

    def flush(self) -> str:
        out, self._buf = redact_secrets(self._buf), ""
        return out


def check_output(response_text: str) -> GuardrailResult:
    if not response_text or not response_text.strip():
        return GuardrailResult(passed=False, reason="Empty response from AI.")

    SENSITIVE_LEAKS = ["google_api_key", "bearer token", "api_key=", _REDACTED.lower()]
    lower = response_text.lower()
    for leak in SENSITIVE_LEAKS:
        if leak in lower:
            return GuardrailResult(passed=False, reason="Potential sensitive data in response.")
    if redact_secrets(response_text) != response_text:
        return GuardrailResult(passed=False, reason="Potential sensitive data in response.")

    return GuardrailResult(passed=True, sanitized_input=response_text)