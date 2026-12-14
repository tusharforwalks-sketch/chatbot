"""Masks sensitive personal/financial columns in query results instead of
blocking the whole request outright — this replaces the previous behavior
in src/question_guard.py (now removed), which raised BlockedQuestionError
for a question that read as a bulk personal-data request.

Masking is driven by the ACTUAL column names a query returned, not by how
the question was phrased — more useful (the request still gets an answer)
and more robust than a phrasing-based check (a differently-worded question
that Vanna still generated a SELECT with an email column for is still
caught here, where the old keyword heuristic could be paraphrased around).

The one exemption: a single row whose only sensitive field is an
EXEMPTABLE one (email or phone) is left unmasked — that's the common,
legitimate "what's this customer's email/phone" case, where showing the
real value is the point. Every other sensitive field (SSN, card number,
bank account, tax ID, IBAN, password, DOB, address, passport) is masked
even when it's the only sensitive column in the row — there's no
legitimate single-field-lookup use case for a raw password hash or a full
SSN the way there is for an email address.

Row count alone also isn't a safe proxy for "this is a harmless
single-record lookup": a broad question like "tell me everything about
transaction X" can make Vanna generate a JOIN against a related/foreign
table (e.g. transactions -> guests via a guest_id foreign key) and return
exactly one row that nonetheless bundles several sensitive fields together
— email, phone, address, card number, all pulled in through the join.
That's a full personal-profile leak wearing a "single row" costume, so the
exemption above only applies when there's exactly ONE sensitive field
total, not just one row.

Deliberately NOT masked: zip/postal code. It's a weak identifier alone
(a 5-digit US zip covers thousands of people) and has real legitimate
aggregate/regional-analytics uses ("customers per zip code") that masking
would break outright for very little privacy benefit — a judgment call,
not an oversight.
"""
from typing import Callable, Optional


def _mask_email(value: str) -> str:
    if "@" not in value:
        return _mask_generic(value)
    local, _, domain = value.partition("@")
    if len(local) <= 1:
        return f"{'*' * len(local)}@{domain}"
    return f"{local[0]}{'*' * (len(local) - 1)}@{domain}"


def _mask_last4(value: str) -> str:
    digits = "".join(c for c in value if c.isdigit())
    if not digits:
        return _mask_generic(value)
    if len(digits) <= 4:
        return "*" * len(digits)
    return "*" * (len(digits) - 4) + digits[-4:]


def _mask_generic(value: str) -> str:
    return "[REDACTED]"


# "address" alone (or compounded with a clearly personal qualifier like
# home_address/billing_address/customer_address) is treated as sensitive by
# default -- the safer failure mode for an ambiguous column name is masking
# something harmless, not leaking something real. Only excluded when
# compounded with a known NON-personal/technical qualifier, so a device's
# network/installation address (plausible in this kiosk/device-management
# schema) isn't nonsensically redacted.
_TECHNICAL_ADDRESS_HINTS = (
    "ip", "mac", "device", "server", "network", "url", "endpoint",
    "host", "gateway", "dns", "wifi", "router",
)


def _is_sensitive_address(lower: str) -> bool:
    if "address" not in lower:
        return False
    return not any(hint in lower for hint in _TECHNICAL_ADDRESS_HINTS)


def _masker_for_column(column_name: str) -> Optional[tuple[Callable[[str], str], bool]]:
    """Returns (masker, exemptable) or None if the column isn't sensitive.

    exemptable=True means this field, alone with nothing else sensitive in
    the row, is fine to leave unmasked (email/phone — the common "what's
    their contact info" single-field lookup). Every other category has no
    legitimate raw-single-field use case and is masked even when it's the
    only sensitive column present — see the module docstring.
    """
    lower = column_name.lower()
    if "email" in lower:
        return _mask_email, True
    if "phone" in lower or "mobile" in lower or "cell_number" in lower or "cell_phone" in lower:
        return _mask_last4, True
    if "ssn" in lower or "social_security" in lower:
        return _mask_last4, False
    if "credit_card" in lower or "card_number" in lower or "cvv" in lower:
        return _mask_last4, False
    if "bank_account" in lower or "routing_number" in lower or "account_number" in lower or "iban" in lower:
        return _mask_last4, False
    if "tax_id" in lower:
        return _mask_last4, False
    if "password" in lower:
        return _mask_generic, False
    if "date_of_birth" in lower or lower == "dob" or "birth_date" in lower:
        return _mask_generic, False
    if _is_sensitive_address(lower):
        return _mask_generic, False
    if "passport" in lower or "national_id" in lower:
        return _mask_generic, False
    return None


def mask_sensitive_columns(rows: list[dict]) -> tuple[list[dict], list[str]]:
    """Returns (rows_to_use, masked_column_names).

    rows_to_use is the original list unchanged if there's nothing to mask
    (no sensitive-looking column present, or a single row with at most one
    such column), otherwise a new list of shallow-copied dicts with
    sensitive columns replaced by masked values. masked_column_names lets
    the caller log/flag which fields were masked without re-deriving it
    from the now-masked data.
    """
    if not rows:
        return rows, []

    # Union of every row's keys, not just rows[0]'s -- a heterogeneous
    # result set (e.g. a UNION-shaped query Vanna generated) can have a
    # sensitive column present in some rows but absent from the first one;
    # deriving the schema from row 0 alone would leave that column
    # unmasked everywhere it does appear.
    all_columns: set[str] = set()
    for row in rows:
        all_columns.update(row.keys())

    maskers: dict[str, Callable[[str], str]] = {}
    all_exemptable = True
    for column in all_columns:
        result = _masker_for_column(column)
        if result is not None:
            masker, exemptable = result
            maskers[column] = masker
            if not exemptable:
                all_exemptable = False

    if not maskers:
        return rows, []

    # The one exemption: a single row carrying exactly one sensitive field,
    # and that field is an exemptable one (email/phone), is a plain "what's
    # their contact info" lookup, not a profile leak -- see the module
    # docstring for why row count alone isn't used as the signal, and why
    # non-exemptable fields (SSN, card, bank, password, DOB, address,
    # passport) never qualify even when they're the only sensitive column.
    if len(rows) == 1 and len(maskers) <= 1 and all_exemptable:
        return rows, []

    masked_rows = []
    for row in rows:
        new_row = dict(row)
        for column, masker in maskers.items():
            value = new_row.get(column)
            if value is not None and value != "":
                new_row[column] = masker(str(value))
        masked_rows.append(new_row)

    return masked_rows, sorted(maskers.keys())
