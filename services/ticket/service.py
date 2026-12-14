import sys
sys.path.insert(0, "/app")

# Local ticket store (append-only JSONL). Not wired to a real ticketing
# system yet -- swapping that in is a change to this file only.

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone

from packages.shared.pii_masker import mask_pii

logger = logging.getLogger(__name__)

TICKETS_FILE = os.getenv("TICKETS_FILE", "/app/logs/tickets.jsonl")

_PRIORITIES = {"low", "normal", "high", "urgent"}
_TICKET_ID_RE = re.compile(r"^(TKT|ESC)-[0-9A-F]{8}$")
_MAX_SUBJECT = 200
_MAX_DESCRIPTION = 4000

# Writes are synchronous under a lock (they used to go through a background
# queue that swallowed every error, so a full disk silently lost tickets and
# the caller was still told the ticket existed).
_write_lock = threading.Lock()


def _clean(text, limit: int) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    return mask_pii(text.strip())[:limit]


def _write(ticket: dict) -> None:
    with _write_lock:
        os.makedirs(os.path.dirname(TICKETS_FILE) or ".", exist_ok=True)
        with open(TICKETS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(ticket) + "\n")


def create_ticket(subject: str, description: str, priority: str = "normal", user_email: str = "",
                  prefix: str = "TKT", extra: dict | None = None) -> dict:
    priority = priority if priority in _PRIORITIES else "normal"
    ticket = {
        "ticket_id": f"{prefix}-{uuid.uuid4().hex[:8].upper()}",
        "subject": _clean(subject or "Support Request", _MAX_SUBJECT),
        "description": _clean(description, _MAX_DESCRIPTION),
        "priority": priority,
        # Contact detail kept as given (it is the point of the field); every
        # free-text field above is PII-masked.
        "user_email": (user_email or "")[:254] if isinstance(user_email, str) else "",
        "status": "open",
        "created_at": datetime.now(timezone.utc).isoformat(),
        **(extra or {}),
    }
    try:
        _write(ticket)
    except OSError:
        logger.exception("ticket write failed")
        return {"found": False, "error": "Ticket could not be saved."}
    return {"found": True, **ticket}


def get_ticket(ticket_id: str) -> dict:
    ticket_id = (ticket_id or "").strip().upper()
    if not _TICKET_ID_RE.match(ticket_id):
        return {"found": False, "error": "Invalid ticket id."}
    if not os.path.exists(TICKETS_FILE):
        return {"found": False}
    with open(TICKETS_FILE, encoding="utf-8") as f:
        for line in f:
            try:
                t = json.loads(line)
            except ValueError:
                continue
            if t.get("ticket_id") == ticket_id:
                return {"found": True, **t}
    return {"found": False}
