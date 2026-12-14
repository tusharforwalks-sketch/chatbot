import sys
sys.path.insert(0, "/app")

import logging
import re

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_RE = re.compile(r"(?<!\d)(\+?\d{1,3}[\s.-]?)?(\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?!\d)")
CREDIT_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]*?){13,19}(?!\d)")
SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")
IP_RE = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
API_KEY_RE = re.compile(r"(?i)(sk-[a-zA-Z0-9]{10,}|bearer\s+[a-zA-Z0-9._-]{10,}|api[_-]?key\s*[=:]\s*\S+)")
LONG_DIGIT_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")

PASSWORD_RE = re.compile(r"(?i)(?:password|passwd|pwd|secret)\s*[:=]\s*\S+")
URL_SECRET_RE = re.compile(r"(?i)([?&](?:token|access_token|api_key|key)=)[^&\s]+")

MASK_PATTERNS = [
    (EMAIL_RE, "[EMAIL_REDACTED]"),
    (URL_SECRET_RE, r"\1[REDACTED]"),
    (API_KEY_RE, "[CREDENTIAL_REDACTED]"),
    (PASSWORD_RE, "[CREDENTIAL_REDACTED]"),
    (SSN_RE, "[SSN_REDACTED]"),
    (CREDIT_CARD_RE, "[CARD_REDACTED]"),
    (PHONE_RE, "[PHONE_REDACTED]"),
    (IP_RE, "[IP_REDACTED]"),
    (LONG_DIGIT_RE, "[ID_REDACTED]"),
]


def mask_pii(text: str) -> str:
    if not text:
        return text
    masked = text
    for pattern, placeholder in MASK_PATTERNS:
        masked = pattern.sub(placeholder, masked)
    return masked


def mask_fields(record: dict, fields: list[str]) -> dict:
    masked_record = dict(record)
    for field in fields:
        if field in masked_record and isinstance(masked_record[field], str):
            masked_record[field] = mask_pii(masked_record[field])
    return masked_record


class PIIMaskingLogFilter(logging.Filter):
    """Masks PII and credentials in every log record (message, args,
    traceback). Logs leave the container (docker logs, shipping), so they
    must not carry guests' emails, phones or card numbers."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            record.args = tuple(mask_pii(a) if isinstance(a, str) else a for a in record.args)
            return True
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = mask_pii(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = mask_pii(record.exc_text)
        if record.stack_info:
            record.stack_info = mask_pii(record.stack_info)
        return True


def install_pii_log_filter() -> None:
    """Attach to every handler of the root and uvicorn loggers. A filter on
    a logger object would miss records propagating from child loggers, so it
    goes on the handlers. Call after logging.basicConfig()."""
    pii_filter = PIIMaskingLogFilter()
    handlers = list(logging.getLogger().handlers)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        handlers.extend(logging.getLogger(name).handlers)
    for handler in handlers:
        if not any(isinstance(f, PIIMaskingLogFilter) for f in handler.filters):
            handler.addFilter(pii_filter)
