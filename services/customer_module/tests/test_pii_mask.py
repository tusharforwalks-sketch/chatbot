from src.pii_mask import mask_sensitive_columns


def test_single_row_with_one_sensitive_field_not_masked():
    rows = [{"id": 1, "email": "john@example.com"}]
    masked, cols = mask_sensitive_columns(rows)
    assert masked == rows
    assert cols == []


def test_single_row_solo_phone_not_masked():
    rows = [{"id": 1, "phone_number": "555-123-4567"}]
    masked, cols = mask_sensitive_columns(rows)
    assert masked == rows
    assert cols == []


def test_single_row_solo_ssn_still_masked():
    # SSN has no legitimate raw-single-field lookup use case the way
    # email/phone do -- must be masked even as the only sensitive column.
    rows = [{"id": 1, "ssn": "123-45-6789"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["ssn"]
    assert masked[0]["ssn"].endswith("6789")
    assert "123" not in masked[0]["ssn"]


def test_single_row_solo_password_still_masked():
    rows = [{"id": 1, "password_hash": "abc123"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["password_hash"]
    assert masked[0]["password_hash"] == "[REDACTED]"


def test_single_row_solo_card_number_still_masked():
    rows = [{"id": 1, "card_number": "4111111111111234"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["card_number"]
    assert masked[0]["card_number"].endswith("1234")


def test_single_row_with_multiple_sensitive_fields_is_masked():
    # "Tell me everything about transaction X" can make Vanna JOIN in a
    # related guest's contact/payment details via a foreign key and return
    # exactly one row -- bundling several sensitive fields together in one
    # row is a full profile leak wearing a "single record" costume, and
    # must NOT be covered by the single-row exemption below.
    rows = [{
        "transaction_id": "T-100",
        "amount": 250.00,
        "guest_email": "guest@example.com",
        "guest_phone": "555-000-1234",
        "card_number": "4111111111111234",
    }]
    masked, cols = mask_sensitive_columns(rows)
    assert set(cols) == {"guest_email", "guest_phone", "card_number"}
    assert masked[0]["guest_email"] == "g****@example.com"
    assert masked[0]["guest_phone"].endswith("1234")
    assert masked[0]["card_number"].endswith("1234")
    assert masked[0]["transaction_id"] == "T-100"  # non-sensitive, untouched
    assert masked[0]["amount"] == 250.00


def test_empty_rows():
    masked, cols = mask_sensitive_columns([])
    assert masked == []
    assert cols == []


def test_masks_email_across_multiple_rows():
    rows = [
        {"id": 1, "email": "john@example.com"},
        {"id": 2, "email": "jane@example.com"},
    ]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["email"]
    assert masked[0]["email"] == "j***@example.com"
    assert masked[1]["email"] == "j***@example.com"
    assert masked[0]["id"] == 1  # non-sensitive column untouched


def test_masks_phone_last_4_digits_visible():
    rows = [{"phone_number": "555-123-4567"}, {"phone_number": "555-987-6543"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["phone_number"]
    assert masked[0]["phone_number"].endswith("4567")
    assert "555" not in masked[0]["phone_number"]


def test_masks_credit_card_last_4_visible():
    rows = [{"card_number": "4111111111111234"}, {"card_number": "4222222222225678"}]
    masked, cols = mask_sensitive_columns(rows)
    assert masked[0]["card_number"] == "*" * 12 + "1234"


def test_fully_redacts_password_and_dob():
    rows = [
        {"password_hash": "abc123", "date_of_birth": "1990-01-01"},
        {"password_hash": "def456", "date_of_birth": "1985-05-05"},
    ]
    masked, cols = mask_sensitive_columns(rows)
    assert set(cols) == {"password_hash", "date_of_birth"}
    assert masked[0]["password_hash"] == "[REDACTED]"
    assert masked[0]["date_of_birth"] == "[REDACTED]"


def test_does_not_mask_unrelated_columns():
    rows = [{"device_id": "D1", "license_count": 5}, {"device_id": "D2", "license_count": 3}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == []
    assert masked == rows


def test_ip_address_not_treated_as_sensitive_address():
    rows = [{"ip_address": "10.0.0.1"}, {"ip_address": "10.0.0.2"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == []
    assert masked == rows


def test_technical_address_variants_not_masked():
    # Realistic in this kiosk/device-management schema -- must not be
    # confused with a personal mailing/home address.
    rows = [
        {"device_address": "kiosk-lobby-1", "server_address": "10.0.0.5", "network_address": "10.0.0.0/24"},
        {"device_address": "kiosk-lobby-2", "server_address": "10.0.0.6", "network_address": "10.0.0.0/24"},
    ]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == []
    assert masked == rows


def test_personal_address_variants_are_masked():
    rows = [
        {"customer_address": "123 Main St"},
        {"customer_address": "456 Oak Ave"},
    ]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["customer_address"]
    assert masked[0]["customer_address"] == "[REDACTED]"


def test_masks_sensitive_column_present_only_in_a_later_row():
    # Heterogeneous/UNION-shaped result -- row 0 has no "email" key at all,
    # but a later row does. The schema must be derived from ALL rows, not
    # just row 0, or this would ship unmasked.
    rows = [
        {"device_id": "D1"},
        {"device_id": "D2", "email": "leaked@example.com"},
    ]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["email"]
    assert masked[1]["email"] == "l*****@example.com"


def test_masks_mobile_tax_id_and_iban():
    rows = [
        {"mobile": "555-000-1111", "tax_id": "12-3456789", "iban": "GB29NWBK60161331926819"},
        {"mobile": "555-000-2222", "tax_id": "98-7654321", "iban": "GB29NWBK60161331926820"},
    ]
    masked, cols = mask_sensitive_columns(rows)
    assert set(cols) == {"mobile", "tax_id", "iban"}
    assert masked[0]["mobile"].endswith("1111")
    assert masked[0]["tax_id"].endswith("6789")
    assert masked[0]["iban"].endswith("6819")


def test_masks_generic_bank_account_number():
    rows = [{"account_number": "000123456789"}, {"account_number": "000987654321"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == ["account_number"]
    assert masked[0]["account_number"] == "*" * 8 + "6789"


def test_zip_code_deliberately_not_masked():
    rows = [{"zip_code": "94105"}, {"zip_code": "10001"}]
    masked, cols = mask_sensitive_columns(rows)
    assert cols == []
    assert masked == rows


def test_null_and_empty_values_left_as_is():
    rows = [{"email": None}, {"email": ""}, {"email": "a@example.com"}]
    masked, cols = mask_sensitive_columns(rows)
    assert masked[0]["email"] is None
    assert masked[1]["email"] == ""
    assert masked[2]["email"] == "*@example.com"


def test_original_rows_not_mutated():
    original = [{"email": "john@example.com"}, {"email": "jane@example.com"}]
    snapshot = [dict(r) for r in original]
    mask_sensitive_columns(original)
    assert original == snapshot
