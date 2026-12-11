"""Pure tests: no database needed."""

import pytest

from bashey import paystack
from bashey.config import ConfigError, load_settings
from bashey.money import AmountError, format_naira, parse_naira


@pytest.mark.parametrize("raw,kobo", [
    ("1", 100), ("1500", 150_000), ("1,500.50", 150_050), ("0.01", 1), ("₦2,000", 200_000),
    ("10000000", 1_000_000_000),
])
def test_parse_naira(raw, kobo):
    assert parse_naira(raw) == kobo
    assert isinstance(parse_naira(raw), int)


@pytest.mark.parametrize("raw", ["", "0", "0.00", "-5", "1.234", "abc", "1e3", "10000000.01", "NaN"])
def test_parse_naira_rejects(raw):
    with pytest.raises(AmountError):
        parse_naira(raw)


def test_format_naira():
    assert format_naira(150_050) == "₦1,500.50"
    assert format_naira(5) == "₦0.05"
    assert format_naira(-100) == "−₦1.00"


def test_signature_check():
    body = b'{"event":"charge.success"}'
    import hashlib
    import hmac

    good = hmac.new(b"sk_test_x", body, hashlib.sha512).hexdigest()
    assert paystack.signature_valid("sk_test_x", body, good)
    assert not paystack.signature_valid("sk_test_x", body, "0" * 128)
    assert not paystack.signature_valid("sk_test_x", body + b" ", good)
    assert not paystack.signature_valid("sk_test_x", body, None)


def test_missing_config_refuses_to_start(monkeypatch, capsys):
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    monkeypatch.delenv("RELEASE")
    with pytest.raises(ConfigError):
        load_settings()
    assert "GOOGLE_CLIENT_SECRET" in capsys.readouterr().err


def test_brevo_key_needs_sender(monkeypatch):
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test")
    monkeypatch.delenv("BREVO_SENDER_EMAIL", raising=False)
    with pytest.raises(ConfigError):
        load_settings()
