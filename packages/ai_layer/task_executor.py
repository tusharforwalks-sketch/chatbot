import sys
sys.path.insert(0, "/app")

import logging

from packages.shared.types import EscalationResult, OrchestratorState
from services.ticket.service import create_ticket

logger = logging.getLogger(__name__)


def trigger_escalation(state: OrchestratorState, reason: str) -> EscalationResult:
    """Escalations used to mint an `ESC-…` id that was never stored anywhere,
    so the user was promised a ticket nobody could ever see. The ticket is
    now persisted through the ticket service; if that fails, no id is
    promised (ticket_id=None) and the reply says so."""
    ticket = create_ticket(
        subject=f"Chatbot escalation: {reason}",
        description=state.sanitized_input or state.current_input,
        priority="urgent" if reason in ("urgent", "legal") else "high",
        prefix="ESC",
        extra={
            "source": "chatbot_escalation",
            "portal_id": state.portal_id,
            "session_id": state.session_id,
            "user_role": state.user_role,
            "device_id": state.device_id,
        },
    )
    if not ticket.get("found"):
        logger.error("escalation ticket could not be persisted (session=%s)", state.session_id)
        return EscalationResult(triggered=True, reason=reason, ticket_id=None)
    return EscalationResult(triggered=True, reason=reason, ticket_id=ticket["ticket_id"])
