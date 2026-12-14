"""Credential redaction on streamed output (packages/ai_layer/guardrails.py)."""
from packages.ai_layer.guardrails import OutputStreamGuard, check_output, redact_secrets

SECRET = "sk-" + "A" * 30


def _stream(chunks):
    g = OutputStreamGuard()
    return "".join(g.feed(c) for c in chunks) + g.flush()


def test_redacts_whole_secret():
    out = _stream(["here is the key ", SECRET, " ok"])
    assert SECRET not in out and "[REDACTED]" in out


def test_redacts_secret_split_across_chunks():
    out = _stream(["token: ", SECRET[:10], SECRET[10:], " done"])
    assert SECRET not in out


def test_plain_text_unchanged():
    text = "Step 1. Open the dashboard. Step 2. Click Devices. " * 5
    assert _stream([text[i:i + 7] for i in range(0, len(text), 7)]) == text


def test_patterns():
    assert "[REDACTED]" in redact_secrets("password = hunter22x")
    assert "[REDACTED]" in redact_secrets("Authorization: Bearer abcdefghijklmnopqrstu")
    assert redact_secrets("the password field is required") == "the password field is required"


def test_check_output_blocks_secrets():
    assert not check_output(f"use {SECRET}").passed
    assert check_output("A normal helpful answer about devices.").passed
